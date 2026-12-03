import asyncio
import io
import os
import random
import re
import traceback
from urllib.parse import urljoin, urlencode

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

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
VIDEO_EXTS = (".webm", ".mp4", ".mov", ".m4v")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,*/*",
}

REALBOORU_BASE = "https://realbooru.com/"
THUMB_RE = re.compile(
    r'<a id="p(\d+)"[^>]*><img src="[^"]*/thumbnails/[^"]*/[^"]*/thumbnail_(\w+)\.\w+" '
    r'title="([^"]*)"'
)

RULE34_BASE = "https://rule34.xxx/"
RULE34_API = "https://api.rule34.xxx/index.php"
# Rule34 now requires an API key + user ID on every request (get them from
# rule34.xxx -> My Account -> Options -> API Access Credentials). Without
# these it returns HTTP 200 with the literal text "Missing authentication"
# instead of JSON, which is why this must be sent on every call below.
RULE34_API_KEY = os.environ.get("RULE34_API_KEY", "")
RULE34_USER_ID = os.environ.get("RULE34_USER_ID", "")

# balbums.st is a server-rendered index of Bunkr albums (no DAPI, no media).
# The gallery page is just `/?search=...&mode=...&per=...&sort=...&page=...`
# with album cards laid out as <a href="https://bunkr.cr/a/<id>"> blocks.
# /topvideos is the video-tagged variant of the same page.
BALBUMS_BASE = "https://balbums.st/"
BALBUMS_PER_PAGE = 100
BALBUMS_MAX_PAGES = 60

# Balbums titles are user-set and the index is open. Two filter layers:
#
#   1. SUBSTR - unambiguous CSAM/kiddie terms. Never legitimately appear
#      inside an adult performer's handle, so substring matching is safe.
#   2. WORD   - ambiguous terms that DO appear inside real names
#      ("urbabydollxo" contains "baby", "lilyrose" contains "lil").
#      These only fire on exact whole-token match after splitting on
#      non-alphanumerics. So "urbabydollxo" -> one token "urbabydollxo" ->
#      no match. "baby doll" -> ["baby", "doll"] -> match.
BALB_BLOCKED_SUBSTR = (
    "loli", "lolicon", "shota", "shotacon",
    "preteen", "pre-teen",
    "underage", "underaged",
    "jailbait",
    "pedo", "pedophil",
    "toddler", "infant",
    "childporn", "child_porn",
)
BALB_BLOCKED_WORD = BLOCKED | {
    "little", "lil", "youth", "school", "tween",
    "baby", "babygirl", "babyboy",
    "littlegirl", "littleboy", "lilgirl", "lilboy",
    "schoolgirl", "schoolboy",
    "newborn", "young",
}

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


def is_balb_blocked(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    # Layer 1: unambiguous terms as substring.
    if any(s in low for s in BALB_BLOCKED_SUBSTR):
        return True
    # Layer 2: ambiguous terms only as whole tokens. Split on anything
    # non-alphanumeric so "urbabydollxo" stays one token (no match) while
    # "baby doll" / "baby_doll" / "baby-doll" all become ["baby","doll"].
    words = set(re.split(r"[^a-z0-9]+", low))
    return bool(words & BALB_BLOCKED_WORD)


def file_limit(ctx: commands.Context) -> int:
    limit = ctx.guild.filesize_limit if ctx.guild else DEFAULT_FILE_LIMIT
    return max(limit - 200_000, 1_000_000)


def nsfw_only(ctx: commands.Context) -> bool:
    return isinstance(ctx.channel, discord.TextChannel) and ctx.channel.is_nsfw()


MAX_TAGS = 40


def parse_tags_and_amount(args: tuple[str, ...]):
    """L.34 tag1 tag2 ... tagN [amount] -- the trailing token is the amount
    only if it's a bare integer, otherwise every token is a tag and amount
    defaults to 1. Returns (tags, amount, truncated)."""
    if not args:
        return [], 1, False
    tokens = list(args)
    amount = 1
    if tokens[-1].lstrip("-").isdigit():
        amount = int(tokens.pop())
    truncated = len(tokens) > MAX_TAGS
    tokens = tokens[:MAX_TAGS]
    return tokens, amount, truncated


async def get_html(session, url: str, params: dict):
    for attempt in range(RETRIES):
        try:
            async with session.get(url, params=params) as r:
                text = await r.text()
                if r.status == 200:
                    return text
                print(f"realb: {url} {params} status={r.status} attempt={attempt + 1}", flush=True)
        except Exception as e:
            print(f"realb: {url} {params} error {e!r} attempt={attempt + 1}", flush=True)
        await asyncio.sleep(1.5 * (attempt + 1))
    return None


# ---------------- Realbooru (scraper, since its DAPI is disabled) ----------------

def realbooru_post_url(post_id: str) -> str:
    return f"{REALBOORU_BASE}index.php?page=post&s=view&id={post_id}"


async def resolve_realbooru_media(session, sem, post_id: str, file_hash: str, kind: str):
    async with sem:
        page = await get_html(session, REALBOORU_BASE + "index.php",
                              {"page": "post", "s": "view", "id": post_id})
    if page is None:
        return None
    exts = r"(?:mp4|webm|mov|m4v)" if kind == "video" else r"(?:jpe?g|png|gif|webp)"
    m = re.search(r'((?:https?:)?/[^"\'\s<>]*?/' + re.escape(file_hash) + r"\." + exts + ")",
                  page, re.I)
    url = m.group(1) if m else None
    if not url and kind == "video":
        mm = (re.search(r'<source[^>]+src="([^"]+\.(?:mp4|webm|mov|m4v)[^"]*)"', page, re.I)
              or re.search(r'<video[^>]+src="([^"]+)"', page, re.I))
        url = mm.group(1) if mm else None
    if not url:
        print(f"realb: post {post_id} no {kind} url found", flush=True)
        return None
    import html as htmllib
    return urljoin(REALBOORU_BASE, htmllib.unescape(url)), post_id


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
            listing = await get_html(session, REALBOORU_BASE + "index.php",
                                     {"page": "post", "s": "list", "tags": tag,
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
                jobs.append(resolve_realbooru_media(session, sem, post_id, file_hash, kind))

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


# ---------------- Rule34.xxx (live Gelbooru-style DAPI) ----------------

def rule34_post_url(post_id: str) -> str:
    return f"{RULE34_BASE}index.php?page=post&s=view&id={post_id}"


async def fetch_rule34(tag: str, want: int, kind: str):
    import json as jsonlib

    stats = {"scanned": 0, "skipped_type": 0, "blocked": 0, "failed": 0,
             "pages": 0, "stop": "reached amount"}
    if is_blocked(tag):
        stats["stop"] = "tag blocked"
        return [], stats
    if not RULE34_API_KEY or not RULE34_USER_ID:
        stats["stop"] = "RULE34_API_KEY / RULE34_USER_ID not set in environment"
        return [], stats
    tag = tag.strip()
    found: dict[str, str] = {}
    seen: set[str] = set()
    api_page_size = 100

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        for page in range(MAX_PAGES):
            if len(found) >= want:
                break
            params = {
                "page": "dapi", "s": "post", "q": "index", "json": 1,
                "limit": api_page_size, "pid": page, "tags": tag,
                "api_key": RULE34_API_KEY, "user_id": RULE34_USER_ID,
            }
            text = await get_html(session, RULE34_API, params)
            if text is None:
                stats["stop"] = f"Rule34 stopped answering at page {page + 1}"
                break
            try:
                data = jsonlib.loads(text) if text.strip() else []
            except jsonlib.JSONDecodeError:
                stats["stop"] = "Rule34 returned something unexpected"
                print(f"rule34: bad json page={page} head={text[:150]!r}", flush=True)
                break
            if isinstance(data, list):
                posts = data
            elif isinstance(data, dict):
                posts = data.get("post") or []
            else:
                # The API sometimes answers with a bare JSON string (an error
                # or status message) instead of a list/object, e.g. for a
                # malformed or unsupported tag query.
                stats["stop"] = f"Rule34 said: {data}"
                print(f"rule34: non-list/dict response page={page} data={data!r}", flush=True)
                break
            print(f"rule34: page={page} posts={len(posts)} found={len(found)}", flush=True)
            if not posts:
                stats["stop"] = "ran out of posts for that tag"
                break
            stats["pages"] += 1

            for p in posts:
                post_id = str(p.get("id", ""))
                if not post_id or post_id in seen:
                    continue
                seen.add(post_id)
                stats["scanned"] += 1
                tags_str = p.get("tags", "") or ""
                if is_blocked(tags_str):
                    stats["blocked"] += 1
                    continue
                url = p.get("file_url") or ""
                if not url:
                    stats["failed"] += 1
                    continue
                is_video = url.lower().endswith(VIDEO_EXTS)
                if is_video != (kind == "video"):
                    stats["skipped_type"] += 1
                    continue
                found[url] = post_id
                if len(found) >= want:
                    break
            await asyncio.sleep(0.2)
        else:
            stats["stop"] = f"hit the {MAX_PAGES}-page scan limit"

    out = list(found.items())
    random.shuffle(out)
    print(f"rule34: {kind} candidates={len(out)} stats={stats}", flush=True)
    return out[:want], stats


# ---------------- balbums.st (server-rendered Bunkr album index) ----------------

def balbums_album_url(album_id: str) -> str:
    return f"https://bunkr.cr/a/{album_id}"


def parse_balbums_cards(page_html: str) -> list[dict]:
    """Pull album cards out of a balbums.st search/listing page.

    Each card looks like:
        <a href="https://bunkr.cr/a/<id>" ...>
            ...
            <img src="<thumb>" alt="<title>" ...>
            ...
            <h3 ...><title></h3>
            ...
            <span ...>N files</span>
            ...
        </a>
    """
    import html as htmllib

    cards = []
    for block in page_html.split('<a href="https://bunkr.')[1:]:
        head, sep, rest = block.partition('"')
        if not sep or "/a/" not in head:
            continue
        url = "https://bunkr." + head
        album_id = head.rsplit("/", 1)[-1]
        end = rest.find("</a>")
        body = rest[:end] if end >= 0 else rest

        img_m = re.search(r'<img[^>]+src="([^"]+)"', body)
        thumb = htmllib.unescape(img_m.group(1)) if img_m else None

        h3_m = re.search(r"<h3[^>]*>(.*?)</h3>", body, re.S)
        if h3_m:
            title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", h3_m.group(1))).strip()
        else:
            alt_m = re.search(r'<img[^>]+alt="([^"]*)"', body)
            title = htmllib.unescape(alt_m.group(1)) if alt_m else ""

        fc_m = re.search(r">(\d+)\s+files?<", body)
        files = int(fc_m.group(1)) if fc_m else 0

        cards.append({"url": url, "id": album_id, "thumb": thumb,
                      "title": title, "files": files})
    return cards


def balbums_search_url(query: str, page: int, path: str = "/") -> str:
    qs = urlencode({
        "search": query, "mode": "broad", "sort": "latest",
        "per": BALBUMS_PER_PAGE, "page": page,
    })
    return f"{BALBUMS_BASE.rstrip('/')}{path}?{qs}"


async def fetch_balbums(query: str, want: int, kind: str):
    stats = {"scanned": 0, "skipped": 0, "blocked": 0,
             "pages": 0, "stop": "reached amount"}
    if is_balb_blocked(query):
        stats["stop"] = "query blocked by age filter"
        return [], stats
    query = query.strip()

    path = "/topvideos" if kind == "video" else "/"
    found: list[dict] = []
    seen: set[str] = set()

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        for page in range(1, BALBUMS_MAX_PAGES + 1):
            if len(found) >= want:
                break
            url = balbums_search_url(query, page, path)
            page_html = await get_html(session, url, {})
            if page_html is None:
                stats["stop"] = f"balbums stopped answering at page {page}"
                break
            if "bunkr" not in page_html.lower():
                stats["stop"] = "unexpected page (possibly a Cloudflare challenge)"
                print(f"balbums: non-index response page={page} head={page_html[:200]!r}",
                      flush=True)
                break

            cards = parse_balbums_cards(page_html)
            print(f"balbums: page={page} cards={len(cards)} found={len(found)}", flush=True)
            if not cards:
                stats["stop"] = "ran out of results"
                break
            stats["pages"] += 1

            new_this_page = 0
            for c in cards:
                if c["id"] in seen:
                    continue
                seen.add(c["id"])
                stats["scanned"] += 1
                if is_balb_blocked(c["title"]):
                    stats["blocked"] += 1
                    continue
                if not c["thumb"]:
                    stats["skipped"] += 1
                    continue
                found.append(c)
                new_this_page += 1
                if len(found) >= want:
                    break

            if new_this_page == 0 and page > 1:
                stats["stop"] = "pagination exhausted (no new album ids)"
                break
            await asyncio.sleep(0.4)
        else:
            stats["stop"] = f"hit the {BALBUMS_MAX_PAGES}-page scan limit"

    random.shuffle(found)
    print(f"balbums: {kind} candidates={len(found)} stats={stats}", flush=True)
    return found[:want], stats


# ---------------- shared download / send pipeline ----------------

async def download_file(session, url: str, limit: int, referer: str):
    for attempt in range(RETRIES):
        try:
            async with session.get(url, headers={"Referer": referer}) as r:
                if r.status != 200:
                    print(f"download {url} status={r.status}", flush=True)
                else:
                    length = int(r.headers.get("Content-Length") or 0)
                    if length > limit:
                        return "big", None
                    data = await r.read()
                    if len(data) > limit:
                        return "big", None
                    return "ok", data
        except Exception as e:
            print(f"download {url} error {e!r}", flush=True)
        await asyncio.sleep(1.5 * (attempt + 1))
    return "fail", None


async def send_images(ctx: commands.Context, posts: list[tuple[str, str]], tag: str,
                      post_url_fn, referer: str) -> int:
    sem = asyncio.Semaphore(CONCURRENCY)
    limit = file_limit(ctx)

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        async def job(url, post_id):
            async with sem:
                status, data = await download_file(session, url, limit, referer)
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
        # Realbooru (and boorus generally) can have multiple post IDs pointing
        # at the same uploaded file. Two attachments with the same filename in
        # one Discord message get the whole send rejected, so the post ID is
        # folded into the filename to guarantee uniqueness regardless of hash.
        safe_name = f"{post_id}_{name}"
        files.append(discord.File(io.BytesIO(data), filename=safe_name))
        embed = discord.Embed(title=f"Post #{post_id}", url=post_url_fn(post_id), color=EMBED_COLOR)
        embed.set_image(url=f"attachment://{safe_name}")
        embed.set_footer(text=f"{tag} • {idx}/{total}")
        embeds.append(embed)
        size += len(data)
    await flush()
    return total


async def send_videos(ctx: commands.Context, posts: list[tuple[str, str]], tag: str,
                      amount: int, post_url_fn, referer: str):
    limit = file_limit(ctx)
    sent, too_big, failed = 0, 0, 0

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        for url, post_id in posts:
            if sent >= amount:
                break
            status, data = await download_file(session, url, limit, referer)
            if status == "big":
                too_big += 1
                continue
            if status == "fail":
                failed += 1
                continue
            name = url.rsplit("/", 1)[-1].split("?")[0]
            sent += 1
            await ctx.send(
                content=f"Post #{post_id} • {tag} • {sent}/{amount}\n<{post_url_fn(post_id)}>",
                file=discord.File(io.BytesIO(data), filename=name),
            )
            await asyncio.sleep(1.5)
    return sent, too_big, failed


async def send_balbums_cards(ctx: commands.Context, cards: list[dict], query: str,
                             kind_label: str) -> int:
    """balbums.st has no media - it's an album index. Each result is posted as
    an embed linking to the Bunkr album with the album's own thumbnail."""
    total = len(cards)
    sent = 0
    for idx, c in enumerate(cards, start=1):
        embed = discord.Embed(
            title=c["title"] or f"Album {c['id']}",
            url=c["url"],
            color=EMBED_COLOR,
        )
        if c.get("thumb"):
            embed.set_image(url=c["thumb"])
        embed.set_footer(
            text=f"{query} • {c['files']} files • {idx}/{total} • {kind_label}"
        )
        await ctx.send(embed=embed)
        sent += 1
        await asyncio.sleep(1.2)
    return sent


async def run_image_command(ctx: commands.Context, tag: str, amount: int,
                            fetch_fn, post_url_fn, referer: str, label: str):
    amount = max(1, min(amount, MAX_AMOUNT))
    async with ctx.typing():
        try:
            posts, stats = await fetch_fn(tag, amount, "image")
            if not posts:
                return await ctx.send(f"No results ({stats['stop']}).")
            sent = await send_images(ctx, posts, tag, post_url_fn, referer)
        except Exception as e:
            print(f"{label} error: {e!r}", flush=True)
            traceback.print_exc()
            return await ctx.send("Couldn't reach the source. Try again later.")

    if not sent:
        return await ctx.send("Found posts but couldn't download the images.")
    if sent < amount:
        await ctx.send(
            f"Sent {sent} of {amount}. Stopped because: {stats['stop']}. "
            f"Scanned {stats['scanned']} posts over {stats['pages']} pages "
            f"(videos skipped: {stats['skipped_type']}, blocked: {stats['blocked']}, "
            f"failed: {stats['failed']})."
        )


async def run_video_command(ctx: commands.Context, tag: str, amount: int,
                            fetch_fn, post_url_fn, referer: str, label: str):
    amount = max(1, min(amount, MAX_VIDEOS))
    async with ctx.typing():
        try:
            posts, stats = await fetch_fn(tag, amount * 2, "video")
            if not posts:
                return await ctx.send(f"No video results ({stats['stop']}).")
            sent, too_big, failed = await send_videos(ctx, posts, tag, amount, post_url_fn, referer)
        except Exception as e:
            print(f"{label} error: {e!r}", flush=True)
            traceback.print_exc()
            return await ctx.send("Couldn't reach the source. Try again later.")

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


async def run_balbums_command(ctx: commands.Context, query: str, amount: int, kind: str):
    amount = max(1, min(amount, MAX_AMOUNT))
    label = "balbv" if kind == "video" else "balb"
    async with ctx.typing():
        try:
            cards, stats = await fetch_balbums(query, amount, kind)
            if not cards:
                return await ctx.send(f"No results ({stats['stop']}).")
            sent = await send_balbums_cards(ctx, cards, query, label)
        except Exception as e:
            print(f"{label} error: {e!r}", flush=True)
            traceback.print_exc()
            return await ctx.send("Couldn't reach balbums.st. Try again later.")

    if sent < amount:
        await ctx.send(
            f"Sent {sent} of {amount}. Stopped: {stats['stop']}. "
            f"Scanned {stats['scanned']} over {stats['pages']} pages "
            f"(blocked: {stats['blocked']}, skipped: {stats['skipped']})."
        )


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}", flush=True)


@bot.command(name="ping")
async def ping(ctx):
    await ctx.send("pong")


@bot.command(name="rawhtml")
@commands.is_owner()
async def rawhtml(ctx, *, url: str):
    if not (url.startswith(REALBOORU_BASE) or url.startswith(RULE34_BASE)
            or url.startswith(BALBUMS_BASE)):
        return await ctx.send("Only realbooru.com, rule34.xxx, or balbums.st URLs.")
    async with aiohttp.ClientSession(headers=HEADERS) as session:
        async with session.get(url) as r:
            text = await r.text()
    await ctx.send(f"Status {r.status}, {len(text)} chars",
                   file=discord.File(io.BytesIO(text.encode()), "page.html"))


@bot.command(name="realb")
async def realb(ctx: commands.Context, tag: str, amount: int = 1):
    await run_image_command(ctx, tag, amount, fetch_realbooru, realbooru_post_url,
                            REALBOORU_BASE, "realb")


@bot.command(name="realbv")
async def realbv(ctx: commands.Context, tag: str, amount: int = 1):
    await run_video_command(ctx, tag, amount, fetch_realbooru, realbooru_post_url,
                            REALBOORU_BASE, "realbv")


@bot.command(name="34")
async def rule34(ctx: commands.Context, *args: str):
    tags, amount, truncated = parse_tags_and_amount(args)
    if not tags:
        return await ctx.send(
            f"Usage: `L.34 <tag1> <tag2> ... <tagN> [amount]` (up to {MAX_TAGS} tags). "
            "Use underscores for multi-word tags."
        )
    if truncated:
        await ctx.send(f"Max {MAX_TAGS} tags — using the first {MAX_TAGS}.")
    await run_image_command(ctx, " ".join(tags), amount, fetch_rule34, rule34_post_url,
                            RULE34_BASE, "34")


@bot.command(name="34v")
async def rule34v(ctx: commands.Context, *args: str):
    tags, amount, truncated = parse_tags_and_amount(args)
    if not tags:
        return await ctx.send(
            f"Usage: `L.34v <tag1> <tag2> ... <tagN> [amount]` (up to {MAX_TAGS} tags). "
            "Use underscores for multi-word tags."
        )
    if truncated:
        await ctx.send(f"Max {MAX_TAGS} tags — using the first {MAX_TAGS}.")
    await run_video_command(ctx, " ".join(tags), amount, fetch_rule34, rule34_post_url,
                            RULE34_BASE, "34v")


@bot.command(name="balb")
async def balb(ctx: commands.Context, *args: str):
    tags, amount, truncated = parse_tags_and_amount(args)
    if not tags:
        return await ctx.send(
            f"Usage: `L.balb <query> [amount]` (up to {MAX_TAGS} tokens). "
            "Returns album cards from balbums.st."
        )
    if truncated:
        await ctx.send(f"Max {MAX_TAGS} tokens — using the first {MAX_TAGS}.")
    await run_balbums_command(ctx, " ".join(tags), amount, "album")


@bot.command(name="balbv")
async def balbv(ctx: commands.Context, *args: str):
    tags, amount, truncated = parse_tags_and_amount(args)
    if not tags:
        return await ctx.send(
            f"Usage: `L.balbv <query> [amount]` (up to {MAX_TAGS} tokens). "
            "Returns top-video album cards from balbums.st."
        )
    if truncated:
        await ctx.send(f"Max {MAX_TAGS} tokens — using the first {MAX_TAGS}.")
    await run_balbums_command(ctx, " ".join(tags), amount, "video")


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
