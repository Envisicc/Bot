import asyncio
import io
import os
import random
import re
import traceback
from urllib.parse import urljoin, urlencode, urlparse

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
ALBUM_PREVIEW_AMOUNT = 20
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
RULE34_API_KEY = os.environ.get("RULE34_API_KEY", "")
RULE34_USER_ID = os.environ.get("RULE34_USER_ID", "")

BALBUMS_BASE = "https://balbums.st/"
BALBUMS_PER_PAGE = 100
BALBUMS_MAX_PAGES = 60

MEDIA_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|mp4|webm|mov|m4v)(?:\?|$)", re.I
)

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
    if any(s in low for s in BALB_BLOCKED_SUBSTR):
        return True
    words = set(re.split(r"[^a-z0-9]+", low))
    return bool(words & BALB_BLOCKED_WORD)


def file_limit_guild(guild) -> int:
    limit = guild.filesize_limit if guild else DEFAULT_FILE_LIMIT
    return max(limit - 200_000, 1_000_000)


def file_limit(ctx: commands.Context) -> int:
    return file_limit_guild(ctx.guild)


MAX_TAGS = 40


def parse_tags_and_amount(args: tuple[str, ...]):
    if not args:
        return [], 1, False
    tokens = list(args)
    amount = 1
    if tokens[-1].lstrip("-").isdigit():
        amount = int(tokens.pop())
    truncated = len(tokens) > MAX_TAGS
    tokens = tokens[:MAX_TAGS]
    return tokens, amount, truncated


async def get_html(session, url: str, params: dict, extra_headers: dict = None):
    headers = dict(HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    for attempt in range(RETRIES):
        try:
            async with session.get(url, params=params, headers=headers) as r:
                text = await r.text()
                if r.status == 200:
                    return text
                print(f"realb: {url} {params} status={r.status} attempt={attempt + 1}", flush=True)
        except Exception as e:
            print(f"realb: {url} {params} error {e!r} attempt={attempt + 1}", flush=True)
        await asyncio.sleep(1.5 * (attempt + 1))
    return None


# ---------------- Realbooru ----------------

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
    return out[:want], stats


# ---------------- Rule34.xxx ----------------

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
                break
            if isinstance(data, list):
                posts = data
            elif isinstance(data, dict):
                posts = data.get("post") or []
            else:
                stats["stop"] = f"Rule34 said: {data}"
                break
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
    return out[:want], stats


# ---------------- balbums.st index scraper ----------------

def parse_balbums_cards(page_html: str) -> list[dict]:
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
                break

            cards = parse_balbums_cards(page_html)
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
    return found[:want], stats


# ---------------- Bunkr album resolver ----------------

def parse_bunkr_album_page(page_html: str, album_url: str):
    import html as htmllib
    page_html = page_html.replace("\\/", "/")
    title_m = (
        re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', page_html, re.I)
        or re.search(r"<title[^>]*>(.*?)</title>", page_html, re.I | re.S)
    )
    title = ""
    if title_m:
        title = htmllib.unescape(title_m.group(1))
        title = re.sub(r"<[^>]+>", "", title)
        title = re.sub(r"\s+", " ", title).strip()
        title = re.sub(r"\s*[-|]\s*Bunkr.*$", "", title, flags=re.I).strip()

    files = []
    seen = set()

    for m in re.finditer(r'href="([^"]*?/f/[^"]+)"', page_html, re.I):
        href = htmllib.unescape(m.group(1))
        full = urljoin(album_url, href)
        if full not in seen:
            seen.add(full)
            files.append(full)

    if not files:
        next_data = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page_html, re.S)
        if next_data:
            for m in re.finditer(r'"(/f/[^"]+)"', next_data.group(1)):
                href = htmllib.unescape(m.group(1))
                full = urljoin(album_url, href)
                if full not in seen:
                    seen.add(full)
                    files.append(full)

    return title, files


async def resolve_bunkr_file(session, sem, file_url: str, album_url: str):
    import html as htmllib
    import json
    if MEDIA_EXT_RE.search(file_url) and "/f/" not in file_url:
        return file_url, file_url

    file_id = file_url.rstrip('/').split('/')[-1]
    base_url = "/".join(album_url.split("/")[:3])
    
    # Try Bunkr File API first
    api_url = f"{base_url}/api/v1/files/{file_id}"
    api_text = await get_html(session, api_url, {}, {"Referer": album_url})
    if api_text:
        try:
            data = json.loads(api_text)
            direct = data.get("cdnUrl") or data.get("url") or data.get("direct_url")
            if direct:
                return htmllib.unescape(direct), file_url
        except Exception:
            pass

    # Fallback to page scrape
    page = await get_html(session, file_url, {}, {"Referer": album_url})
    if page is None:
        return None

    page = page.replace("\\/", "/")
    
    next_data = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.S)
    if next_data:
        m = re.search(r'"(https?://[^"]+?\.(?:jpe?g|png|gif|webp|mp4|webm|mov|m4v)(?:\?[^"]*)?)"', next_data.group(1), re.I)
        if m:
            return htmllib.unescape(m.group(1)), file_url

    candidates = []
    for pat in (
        r'<video[^>]+src="([^"]+)"',
        r'<source[^>]+src="([^"]+)"',
        r'<img[^>]+src="([^"]+)"',
        r'href="([^"]+)"[^>]*?download',
        r'(https?://[^"\'\s<>]+?\.(?:jpe?g|png|gif|webp|mp4|webm|mov|m4v)(?:\?[^"\'\s<>]*)?)',
    ):
        for m in re.finditer(pat, page, re.I):
            url = htmllib.unescape(m.group(1))
            url = urljoin(file_url, url)
            if "bunkr" in url and "/f/" in url:
                continue
            if MEDIA_EXT_RE.search(url):
                candidates.append(url)

    for c in candidates:
        low = c.lower()
        if "/thumb" in low or "thumbnail" in low:
            continue
        return c, file_url
    if candidates:
        return candidates[0], file_url
    return None


def media_kind(url: str) -> str:
    return "video" if url.lower().split("?")[0].endswith(VIDEO_EXTS) else "image"


def media_name(url: str, fallback: str) -> str:
    name = url.rsplit("/", 1)[-1].split("?")[0]
    if not name or "." not in name:
        name = fallback
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80]
    return name or "file"


async def fetch_album_items(album_url: str, amount: int):
    try:
        album_id = album_url.rstrip('/').split('/')[-1]
        base_url = "/".join(album_url.split("/")[:3])
        api_url = f"{base_url}/api/v1/albums/{album_id}"
        
        async with aiohttp.ClientSession(headers=HEADERS) as session:
            api_text = await get_html(session, api_url, {}, {"Referer": album_url})
            title = ""
            files = []
            
            if api_text:
                try:
                    import json
                    data = json.loads(api_text)
                    title = data.get("name", "")
                    for f in data.get("files", []):
                        slug = f.get("slug") or f.get("id")
                        if slug:
                            files.append(f"{base_url}/f/{slug}")
                except Exception as e:
                    print(f"Album API parse error: {e}", flush=True)

            if not files:
                page = await get_html(session, album_url, {})
                if page is None:
                    return None, [], {}, "network or challenge"
                title, files = parse_bunkr_album_page(page, album_url)

            if is_balb_blocked(title):
                return None, [], {}, "blocked by age filter"
            if not files:
                return None, [], {}, "no files found in album"
                
            files = [f for f in files if not is_balb_blocked(f)]
            files = files[: amount * 2]

            items = []
            for f in files:
                if len(items) >= amount:
                    break
                r = await resolve_bunkr_file(session, None, f, album_url)
                if not r:
                    continue
                direct, page_url = r
                name = media_name(direct, page_url.rsplit("/", 1)[-1])
                if is_balb_blocked(name):
                    continue
                items.append((direct, page_url, media_kind(direct), name))
                await asyncio.sleep(1.5) # Slow down to prevent Cloudflare ban
            
            cookies = {c.key: c.value for c in session.cookie_jar}
            
        return title, items, cookies, None
    except Exception as e:
        print(f"fetch_album_items error: {e!r}", flush=True)
        traceback.print_exc()
        return None, [], {}, "unexpected error"


# ---------------- shared download / send ----------------

async def download_file(session, url: str, limit: int, referer: str, cookies=None):
    parsed = urlparse(referer)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    
    headers = {
        "User-Agent": HEADERS["User-Agent"],
        "Referer": referer,
        "Origin": origin,
        "Accept": "*/*",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site"
    }
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        
    for attempt in range(RETRIES):
        try:
            async with session.get(url, headers=headers) as r:
                if r.status != 200:
                    print(f"download {url} status={r.status}", flush=True)
                    if r.status in (403, 404):
                        break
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


async def send_album_media(channel, guild, items, album_title, album_url, cookies=None):
    limit = file_limit_guild(guild)

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        results = []
        for item in items:
            direct, page_url, kind, name = item
            status, data = await download_file(session, direct, limit, page_url, cookies)
            if status == "ok":
                results.append((direct, page_url, kind, name, data))
            await asyncio.sleep(1.5) # Rate limit protection

    total = len(results)
    if not total:
        return 0

    files, embeds, size = [], [], 0
    sent = 0

    async def flush():
        nonlocal files, embeds, size
        if files:
            await channel.send(embeds=embeds, files=files)
            await asyncio.sleep(1.5)
        files, embeds, size = [], [], 0

    for idx, (direct, page_url, kind, name, data) in enumerate(results, start=1):
        safe = f"{idx}_{name}"
        if kind == "video":
            await flush()
            await channel.send(
                content=f"{album_title} • {idx}/{total}\n<{page_url}>",
                file=discord.File(io.BytesIO(data), filename=safe),
            )
            sent += 1
            await asyncio.sleep(1.5)
        else:
            if files and (len(files) >= 10 or size + len(data) > limit):
                await flush()
            files.append(discord.File(io.BytesIO(data), filename=safe))
            embed = discord.Embed(
                title=album_title or "Bunkr album",
                url=page_url,
                color=EMBED_COLOR,
            )
            embed.set_image(url=f"attachment://{safe}")
            embed.set_footer(text=f"Album • {idx}/{total}")
            embeds.append(embed)
            size += len(data)
            sent += 1

    await flush()
    return sent


# ---------------- Interactive album viewer ----------------

class BalbumsViewer(discord.ui.View):
    def __init__(self, cards, query, kind_label, author_id):
        super().__init__(timeout=600)
        self.cards = cards
        self.query = query
        self.kind_label = kind_label
        self.author_id = author_id
        self.idx = 0
        if len(cards) <= 1:
            self.prev.disabled = True
            self.next.disabled = True

    def current_embed(self):
        c = self.cards[self.idx]
        embed = discord.Embed(
            title=c["title"] or f"Album {c['id']}",
            url=c["url"],
            color=EMBED_COLOR,
        )
        if c.get("thumb"):
            embed.set_image(url=c["thumb"])
        embed.set_footer(
            text=(f"{self.query} • {c['files']} files • "
                  f"{self.idx + 1}/{len(self.cards)} • {self.kind_label} • "
                  f"👁 = view album")
        )
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who ran the command can use these buttons.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Prev", style=discord.ButtonStyle.secondary, emoji="◀")
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.idx = (self.idx - 1) % len(self.cards)
        await interaction.response.edit_message(embed=self.current_embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, emoji="▶")
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.idx = (self.idx + 1) % len(self.cards)
        await interaction.response.edit_message(embed=self.current_embed(), view=self)

    @discord.ui.button(label="View Album", style=discord.ButtonStyle.primary, emoji="👁")
    async def view(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(thinking=True)
        card = self.cards[self.idx]
        
        title, items, cookies, err = await fetch_album_items(card["url"], ALBUM_PREVIEW_AMOUNT)
        
        if err or not items:
            return await interaction.followup.send(
                f"❌ Couldn't open **{card['title'] or card['id']}** ({err or 'empty'}).",
                ephemeral=True,
            )
            
        sent = await send_album_media(
            interaction.channel, interaction.guild, items,
            title or card["title"] or "Bunkr album", card["url"], cookies
        )
        
        if sent == 0:
            return await interaction.followup.send(
                f"❌ Found **{len(items)}** file(s) in **{title or card['title']}**, but Bunkr's CDN blocked the download.",
                ephemeral=True,
            )
            
        await interaction.followup.send(
            f"✅ Sent **{sent}** item(s) from **{title or card['title']}**.",
            ephemeral=True,
        )

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(view=None)
        self.stop()


# ---------------- command runners ----------------

async def run_image_command(ctx, tag, amount, fetch_fn, post_url_fn, referer, label):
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


async def run_video_command(ctx, tag, amount, fetch_fn, post_url_fn, referer, label):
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


async def run_balbums_command(ctx, query, amount, kind):
    amount = max(1, min(amount, MAX_AMOUNT))
    label = "balbv" if kind == "video" else "balb"
    async with ctx.typing():
        try:
            cards, stats = await fetch_balbums(query, amount, kind)
        except Exception as e:
            print(f"{label} error: {e!r}", flush=True)
            traceback.print_exc()
            return await ctx.send("Couldn't reach balbums.st. Try again later.")

    if not cards:
        return await ctx.send(f"No results ({stats['stop']}).")

    view = BalbumsViewer(cards, query, label, ctx.author.id)
    await ctx.send(embed=view.current_embed(), view=view)
    if len(cards) < amount:
        await ctx.send(
            f"Only {len(cards)} of {amount} album(s) available — {stats['stop']}."
        )


# ---------------- commands ----------------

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
async def realb(ctx, tag: str, amount: int = 1):
    await run_image_command(ctx, tag, amount, fetch_realbooru, realbooru_post_url,
                            REALBOORU_BASE, "realb")


@bot.command(name="realbv")
async def realbv(ctx, tag: str, amount: int = 1):
    await run_video_command(ctx, tag, amount, fetch_realbooru, realbooru_post_url,
                            REALBOORU_BASE, "realbv")


@bot.command(name="34")
async def rule34(ctx, *args: str):
    tags, amount, truncated = parse_tags_and_amount(args)
    if not tags:
        return await ctx.send(
            f"Usage: `L.34 <tag1> <tag2> ... <tagN> [amount]` (up to {MAX_TAGS} tags)."
        )
    if truncated:
        await ctx.send(f"Max {MAX_TAGS} tags — using the first {MAX_TAGS}.")
    await run_image_command(ctx, " ".join(tags), amount, fetch_rule34, rule34_post_url,
                            RULE34_BASE, "34")


@bot.command(name="34v")
async def rule34v(ctx, *args: str):
    tags, amount, truncated = parse_tags_and_amount(args)
    if not tags:
        return await ctx.send(
            f"Usage: `L.34v <tag1> <tag2> ... <tagN> [amount]` (up to {MAX_TAGS} tags)."
        )
    if truncated:
        await ctx.send(f"Max {MAX_TAGS} tags — using the first {MAX_TAGS}.")
    await run_video_command(ctx, " ".join(tags), amount, fetch_rule34, rule34_post_url,
                            RULE34_BASE, "34v")


@bot.command(name="balb")
async def balb(ctx, *args: str):
    tags, amount, truncated = parse_tags_and_amount(args)
    if not tags:
        return await ctx.send(
            f"Usage: `L.balb <query> [amount]` (up to {MAX_TAGS} tokens). "
            "Opens an interactive album viewer — use ◀ ▶ to browse, "
            "👁 to view the album inline."
        )
    if truncated:
        await ctx.send(f"Max {MAX_TAGS} tokens — using the first {MAX_TAGS}.")
    await run_balbums_command(ctx, " ".join(tags), amount, "album")


@bot.command(name="balbv")
async def balbv(ctx, *args: str):
    tags, amount, truncated = parse_tags_and_amount(args)
    if not tags:
        return await ctx.send(
            f"Usage: `L.balbv <query> [amount]` (up to {MAX_TAGS} tokens). "
            "Opens an interactive album viewer — use ◀ ▶ to browse, "
            "👁 to view the album inline."
        )
    if truncated:
        await ctx.send(f"Max {MAX_TAGS} tokens — using the first {MAX_TAGS}.")
    await run_balbums_command(ctx, " ".join(tags), amount, "video")


@realb.error
@realbv.error
async def realb_error(ctx, error: commands.CommandError):
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("Usage: `L.realb <tag> <amount>` or `L.realbv <tag> <amount>`. "
                       "Use underscores for multi-word tags.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send("Amount must be a number.")
    else:
        raise error


bot.run(os.environ["DISCORD_TOKEN"])
