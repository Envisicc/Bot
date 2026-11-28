import asyncio
import html as htmllib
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
MAX_VIDEOS = 50
PAGE_SIZE = 21
MAX_PAGES = 60
CONCURRENCY = 4
RETRIES = 3
EMBED_COLOR = 0x9B59B6
DEFAULT_FILE_LIMIT = 10_000_000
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
IMAGE_EXTS = r"(?:jpe?g|png|gif|webp)"
VIDEO_EXTS = r"(?:mp4|webm|mov|m4v)"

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


def file_limit(ctx: commands.Context) -> int:
    limit = ctx.guild.filesize_limit if ctx.guild else DEFAULT_FILE_LIMIT
    return max(limit - 200_000, 1_000_000)


async def get_html(session, params: dict):
    for attempt in range(RETRIES):
        try:
            async with session.get(BASE + "index.php", params=params) as r:
                text = await r.text()
                if r.status == 200:
                    return text
                print(f"realb: {params} status={r.status} attempt={attempt + 1}", flush=True)
        except Exception as e:
            print(f"realb: {params} error {e!r} attempt={attempt + 1}", flush=True)
        await asyncio.sleep(1.5 * (attempt + 1))
    return None


async def resolve_media(session, sem, post_id: str, file_hash: str, kind: str):
    async with sem:
        page = await get_html(session, {"page": "post", "s": "view", "id": post_id})
    if page is None:
        return None
    exts = VIDEO_EXTS if kind == "video" else IMAGE_EXTS
    m = re.search(r'((?:https?:)?/[^"\'\s<>]*?/' + re.escape(file_hash) + r"\." + exts + ")",
                  page, re.I)
    url = m.group(1) if m else None
    if not url and kind == "video":
        m = (re.search(r'<source[^>]+src="([^"]+\.' + VIDEO_EXTS + r'[^"]*)"', page, re.I)
             or re.search(r'<video[^>]+src="([^"]+)"', page, re.I))
        url = m.group(1) if m else None
    if not url:
        print(f"realb: post {post_id} no {kind} url found", flush=True)
        return None
    return urljoin(BASE, htmllib.unescape(url)), post_id


async def fetch_realbooru(tag: str, want: int, kind: str):
    stats = {"scanned": 0, "skipped_type": 0, "blocked": 0, "failed": 0,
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
            if len(found) >= want:
                break
            listing = await get_html(session, {"page": "post", "s": "list", "tags": tag,
                                               "pid": page * PAGE_SIZE})
            if listing is None:
                stats["stop"] = f"Realbooru stopped answering at page {page + 1}"
                break
            thumbs = THUMB_RE.findall(listing)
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
                is_video = bool(tag_list & VIDEO_TAGS)
                if is_video != (kind == "video"):
                    stats["skipped_type"] += 1
                    continue
                jobs.append(resolve_media(session, sem, post_id, file_hash, kind))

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
    print(f"realb: {kind} candidates={len(out)} stats={stats}", flush=True)
    return out[:want], stats


async def download_file(session, url: str, limit: int):
    for attempt in range(RETRIES):
        try:
            async with session.get(url, headers={"Referer": BASE}) as r:
                if r.status != 200:
                    print(f"realb: download {url} status={r.status}", flush=True)
                else:
                    length = int(r.headers.get("Content-Length") or 0)
                    if length > limit:
                        return "big", None
                    data = await r.read()
                    if len(data) > limit:
                        return "big", None
                    return "ok", data
        except Exception as e:
            print(f"realb: download {url} error {e!r}", flush=True)
        await asyncio.sleep(1.5 * (attempt + 1))
    return "fail", None


async def send_images(ctx: commands.Context, posts: list[tuple[str, str]], tag: str) -> int:
    sem = asyncio.Semaphore(CONCURRENCY)
    limit = file_limit(ctx)

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        async def job(url, post_id):
            async with sem:
                status, data = await download_file(session, url, 8_000_000)
            if status != "ok":
                return None
            return url.rsplit("/", 1)[-1].split("?")[0], data, post_id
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
        if files and (len(files) >= 10 or size + len(data) > limit):
            await flush()
        files.append(discord.File(io.BytesIO(data), filename=name))
        embed = discord.Embed(title=f"Post #{post_id}", url=post_url(post_id), color=EMBED_COLOR)
        embed.set_image(url=f"attachment://{name}")
        embed.set_footer(text=f"{tag} • {idx}/{total}")
        embeds.append(embed)
        size += len(data)
    await flush()
    return total


async def send_videos(ctx: commands.Context, posts: list[tuple[str, str]],
                      tag: str, amount: int):
    limit = file_limit(ctx)
    sent, too_big, failed = 0, 0, 0

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        for url, post_id in posts:
            if sent >= amount:
                break
            status, data = await download_file(session, url, limit)
            if status == "big":
                too_big += 1
                continue
            if status == "fail":
                failed += 1
                continue
            name = url.rsplit("/", 1)[-1].split("?")[0]
            sent += 1
            await ctx.send(
                content=f"Post #{post_id} • {tag} • {sent}/{amount}\n<{post_url(post_id)}>",
                file=discord.File(io.BytesIO(data), filename=name),
            )
            await asyncio.sleep(1.5)
    return sent, too_big, failed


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


def nsfw_only(ctx: commands.Context) -> bool:
    return isinstance(ctx.channel, discord.TextChannel) and ctx.channel.is_nsfw()


@bot.command(name="realb")
async def realb(ctx: commands.Context, tag: str, amount: int = 1):
    if not nsfw_only(ctx):
        return await ctx.send("This command only works in NSFW channels.")

    amount = max(1, min(amount, MAX_AMOUNT))
    async with ctx.typing():
        try:
            posts, stats = await fetch_realbooru(tag, amount, "image")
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
            f"(videos skipped: {stats['skipped_type']}, blocked: {stats['blocked']}, "
            f"failed: {stats['failed']})."
        )


@bot.command(name="realbv")
async def realbv(ctx: commands.Context, tag: str, amount: int = 1):
    if not nsfw_only(ctx):
        return await ctx.send("This command only works in NSFW channels.")

    amount = max(1, min(amount, MAX_VIDEOS))
    async with ctx.typing():
        try:
            posts, stats = await fetch_realbooru(tag, amount * 2, "video")
            if not posts:
                return await ctx.send(f"No video results ({stats['stop']}).")
            sent, too_big, failed = await send_videos(ctx, posts, tag, amount)
        except Exception as e:
            print(f"realbv error: {e!r}", flush=True)
            return await ctx.send("Couldn't reach Realbooru. Try again later.")

    if not sent:
        return await ctx.send(
            f"Found videos but couldn't send any (too big for this server: {too_big}, "
            f"download failed: {failed})."
        )
    if sent < amount:
        await ctx.send(
            f"Sent {sent} of {amount}. Skipped {too_big} videos over this server's upload "
            f"limit and {failed} failed downloads. Stopped because: {stats['stop']}."
        )


@realb.error
@realbv.error
async def realb_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("Usage: `L.realb <tag> <amount>` or `L.realbv <tag> <amount>`. "
                       "Use underscores for multi-word tags.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send("Amount must be a number.")
    else:
        raise error


bot.run(os.environ["DISCORD_TOKEN"])
