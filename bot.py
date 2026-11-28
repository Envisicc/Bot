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
MAX_PAGES = 40
CONCURRENCY = 8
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


async def resolve_image(session, sem, post_id: str, file_hash: str):
    async with sem:
        try:
            async with session.get(BASE + "index.php",
                                   params={"page": "post", "s": "view", "id": post_id}) as r:
                html = await r.text()
        except Exception as e:
            print(f"realb: post {post_id} fetch error {e!r}", flush=True)
            return None
    pattern = (r'((?:https?:)?/[^"\'\s<>]*?/' + re.escape(file_hash)
               + r'\.(?:jpe?g|png|gif|webp))')
    m = re.search(pattern, html, re.I)
    if not m:
        print(f"realb: post {post_id} no image url found", flush=True)
        return None
    return urljoin(BASE, m.group(1)), post_id


async def fetch_realbooru(tag: str, amount: int) -> list[tuple[str, str]]:
    if is_blocked(tag):
        print(f"realb: tag blocked: {tag!r}", flush=True)
        return []
    tag = tag.strip()
    found: dict[str, str] = {}
    seen: set[str] = set()
    stats = {"videos": 0, "blocked": 0, "noimg": 0}
    sem = asyncio.Semaphore(CONCURRENCY)

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        for page in range(MAX_PAGES):
            if len(found) >= amount:
                break
            params = {"page": "post", "s": "list", "tags": tag, "pid": page * PAGE_SIZE}
            async with session.get(BASE + "index.php", params=params) as r:
                html = await r.text()
                print(f"realb: page={page} status={r.status} len={len(html)}", flush=True)
            thumbs = THUMB_RE.findall(html)
            if not thumbs:
                print(f"realb: no thumbs on page {page}, head={html[:150]!r}", flush=True)
                break

            jobs = []
            for post_id, file_hash, tags in thumbs:
                if post_id in seen:
                    continue
                seen.add(post_id)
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
                    stats["noimg"] += 1

    out = list(found.items())
    random.shuffle(out)
    print(f"realb: returning {min(len(out), amount)} posts, skipped {stats}", flush=True)
    return out[:amount]


async def download_image(session, url: str, post_id: str):
    try:
        async with session.get(url, headers={"Referer": BASE}) as r:
            if r.status != 200:
                print(f"realb: download {url} status={r.status}", flush=True)
                return None
            data = await r.read()
    except Exception as e:
        print(f"realb: download {url} error {e!r}", flush=True)
        return None
    name = url.rsplit("/", 1)[-1].split("?")[0]
    return name, data, post_id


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
            posts = await fetch_realbooru(tag, amount)
            if not posts:
                return await ctx.send("No results.")
            print(f"realb: first url {posts[0][0]}", flush=True)
            sent = await send_images(ctx, posts, tag)
        except Exception as e:
            print(f"realb error: {e!r}", flush=True)
            return await ctx.send("Couldn't reach Realbooru. Try again later.")

    if not sent:
        await ctx.send("Found posts but couldn't download the images.")


@realb.error
async def realb_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("Usage: `L.realb <tag> <amount>`. Use underscores for multi-word tags.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send("Amount must be a number (max 200).")
    else:
        raise error


bot.run(os.environ["DISCORD_TOKEN"])
