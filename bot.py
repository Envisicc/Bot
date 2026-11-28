import asyncio
import io
import os
import random
import re
from urllib.parse import urljoin

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

BASE = "https://realbooru.com/"
MAX_AMOUNT = 200
PAGE_SIZE = 21
MAX_PAGES = 60
CONCURRENCY = 4
RETRIES = 3
EMBED_COLOR = 0x9B59B6
BLOCKED = {
    "loli", "lolicon", "shota", "shotacon", "child", "children", "underage",
    "underaged", "minor", "toddler", "infant", "preteen", "teen", "teens",
    "kid", "kids", "cub", "jailbait", "pedo", "pedophile",
}
VIDEO_TAGS = {"webm", "mp4", "video", "video with sound"}
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,*/*",
}
THUMB_RE = re.compile(
    r'<a id="p(\d+)"[^>]*><img src="[^"]*/thumbnails/[^"]*/[^"]*/thumbnail_(\w+)\.\w+" '
    r'title="([^"]*)"'
)

intents = discord.Intents.default()
intents.message_content = True


class RealbBot(commands.Bot):
    async def setup_hook(self):
        app = web.Application()
        app.router.add_get("/", lambda r: web.Response(text="ok"))
        runner = web.AppRunner(app)
        await runner.setup()
        port = int(os.environ.get("PORT", 10000))
        await web.TCPSite(runner, "0.0.0.0", port).start()


bot = RealbBot(command_prefix="L.", intents=intents)


def is_blocked(text: str) -> bool:
    words = set(re.split(r"[\s,_/]+", text.lower()))
    return bool(words & BLOCKED)


def post_url(post_id: str) -> str:
    return f"{BASE}index.php?page=post&s=view&id={post_id}"


async def get_html(session, params: dict):
    for attempt in range(RETRIES):
        try:
            async with session.get(BASE + "index.php", params=params) as r:
                html = await r.text()
                if r.status == 200:
                    return html
                print(f"realb: {params} status={r.status} attempt={attempt + 1}", flush=True)
        except Exception as e:
            print(f"realb: {params} error {e!r} attempt={attempt + 1}", flush=True)
        await asyncio.sleep(1.5 * (attempt + 1))
    return None


async def resolve_image(session, sem, post_id: str, file_hash: str):
    async with sem:
        html = await get_html(session, {"page": "post", "s": "view", "id": post_id})
    if html is None:
        return None
    pattern = (r'((?:https?:)?/[^"\'\s<>]*?/' + re.escape(file_hash)
               + r'\.(?:jpe?g|png|gif|webp))')
    m = re.search(pattern, html, re.I)
    if not m:
        print(f"realb: post {post_id} no image url found", flush=True)
        return None
    return urljoin(BASE, m.group(1)), post_id


async def fetch_realbooru(tag: str, amount: int):
    stats = {"scanned": 0, "videos": 0, "blocked": 0, "failed": 0,
             "pages": 0, "stop": "reached amount"}
    if is_blocked(tag):
        stats["stop"] = "tag blocked"
        return [], stats
    tag = tag.strip()
    found: dict[str, str] = {}
    seen: set[str] = set()
    sem = asyncio.Semaphore(CONCURRENCY)

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        for page in range(MAX_PAGES):
            if len(found) >= amount:
                break
            html = await get_html(session, {"page": "post", "s": "list", "tags": tag,
                                            "pid": page * PAGE_SIZE})
            if html is None:
                stats["stop"] = f"Realbooru stopped answering at page {page + 1}"
                break
            thumbs = THUMB_RE.findall(html)
            print(f"realb: page={page} thumbs={len(thumbs)} found={len(found)}", flush=True)
            if not thumbs:
                stats["stop"] = "ran out of posts for that tag"
                break
            stats["pages"] += 1

            jobs = []
            for post_id, file_hash, tags in thumbs:
                if post_id in seen:
                    continue
                seen.add(post_id)
                stats["scanned"] += 1
                tag_list = {t.strip().lower() for t in tags.split(",")}
                if is_blocked(tags):
                    stats["blocked"] += 1
                    continue
                if tag_list & VIDEO_TAGS:
                    stats["videos"] += 1
                    continue
                jobs.append(resolve_image(session, sem, post_id, file_hash))

            for res in await asyncio.gather(*jobs):
                if res:
                    found[res[0]] = res[1]
                else:
                    stats["failed"] += 1
            await asyncio.sleep(0.3)
        else:
            stats["stop"] = f"hit the {MAX_PAGES}-page scan limit"

    out = list(found.items())
    random.shuffle(out)
    print(f"realb: returning {min(len(out), amount)} posts, stats={stats}", flush=True)
    return out[:amount], stats


async def download_image(session, url: str, post_id: str):
    for attempt in range(RETRIES):
        try:
            async with session.get(url, headers={"Referer": BASE}) as r:
                if r.status == 200:
                    data = await r.read()
                    name = url.rsplit("/", 1)[-1].split("?")[0]
                    return name, data, post_id
                print(f"realb: download {url} status={r.status}", flush=True)
        except Exception as e:
            print(f"realb: download {url} error {e!r}", flush=True)
        await asyncio.sleep(1.5 * (attempt + 1))
    return None


async def send_images(ctx: commands.Context, posts: list[tuple[str, str]], tag: str) -> int:
    sem = asyncio.Semaphore(CONCURRENCY)

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        async def job(url, post_id):
            async with sem:
                return await download_image(session, url, post_id)
        results = [x for x in await asyncio.gather(*(job(u, p) for u, p in posts)) if x]

    total = len(results)
    files, embeds, size = [], [], 0

    async def flush():
        nonlocal files, embeds, size
        if files:
            await ctx.send(embeds=embeds, files=files)
            await asyncio.sleep(1.5)
        files, embeds, size = [], [], 0

    for idx, (name, data, post_id) in enumerate(results, start=1):
        if len(data) > 8_000_000:
            continue
        if files and (len(files) >= 10 or size + len(data) > 9_000_000):
            await flush()
        files.append(discord.File(io.BytesIO(data), filename=name))
        embed = discord.Embed(title=f"Post #{post_id}", url=post_url(post_id), color=EMBED_COLOR)
        embed.set_image(url=f"attachment://{name}")
        embed.set_footer(text=f"{tag} • {idx}/{total}")
        embeds.append(embed)
        size += len(data)
    await flush()
    return total


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}", flush=True)


@bot.command(name="ping")
async def ping(ctx):
    await ctx.send("pong")


@bot.command(name="rawhtml")
@commands.is_owner()
async def rawhtml(ctx, *, url: str):
    if not url.startswith(BASE):
        return await ctx.send("Only realbooru.com URLs.")
    async with aiohttp.ClientSession(headers=HEADERS) as session:
        async with session.get(url) as r:
            text = await r.text()
    await ctx.send(f"Status {r.status}, {len(text)} chars",
                   file=discord.File(io.BytesIO(text.encode()), "page.html"))


@bot.command(name="realb")
async def realb(ctx: commands.Context, tag: str, amount: int = 1):
    if not (isinstance(ctx.channel, discord.TextChannel) and ctx.channel.is_nsfw()):
        return await ctx.send("This command only works in NSFW channels.")

    amount = max(1, min(amount, MAX_AMOUNT))
    async with ctx.typing():
        try:
            posts, stats = await fetch_realbooru(tag, amount)
            if not posts:
                return await ctx.send(f"No results ({stats['stop']}).")
            sent = await send_images(ctx, posts, tag)
        except Exception as e:
            print(f"realb error: {e!r}", flush=True)
            return await ctx.send("Couldn't reach Realbooru. Try again later.")

    if not sent:
        return await ctx.send("Found posts but couldn't download the images.")
    if sent < amount:
        await ctx.send(
            f"Sent {sent} of {amount}. Stopped because: {stats['stop']}. "
            f"Scanned {stats['scanned']} posts over {stats['pages']} pages "
            f"(videos skipped: {stats['videos']}, blocked: {stats['blocked']}, "
            f"failed: {stats['failed']})."
        )


@realb.error
async def realb_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("Usage: `L.realb <tag> <amount>`. Use underscores for multi-word tags.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send("Amount must be a number (max 200).")
    else:
        raise error


bot.run(os.environ["DISCORD_TOKEN"])
