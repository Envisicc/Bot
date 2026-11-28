import asyncio
import json
import os
import random
import re

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

MAX_AMOUNT = 200
MAX_PAGES = 5
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp")
BLOCKED = ("loli", "shota", "child", "underage", "minor", "toddler",
           "infant", "preteen", "teen", "kid", "cub")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,*/*",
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
    words = set(text.lower().replace(",", " ").replace("_", " ").split())
    return any(b in words for b in BLOCKED)


async def fetch_realbooru(tag: str, amount: int) -> list[str]:
    if is_blocked(tag):
        print(f"realb: tag blocked: {tag!r}")
        return []
    query = f"{tag.strip()} -loli -shota -child -underage"
    posts: dict[str, None] = {}

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        # Each list page holds ~42 posts, pid is an offset in posts.
        for page in range(MAX_PAGES * 3):
            if len(posts) >= amount * 2:
                break
            params = {"page": "post", "s": "list", "tags": query, "pid": page * 42}
            async with session.get("https://realbooru.com/index.php", params=params) as r:
                html = await r.text()
                print(f"realb: page={page} status={r.status} len={len(html)} "
                      f"head={html[:150]!r}")
            ids = re.findall(r"index\.php\?page=post&(?:amp;)?s=view&(?:amp;)?id=(\d+)", html)
            if not ids:
                break
            for i in ids:
                posts[i] = None

        urls: dict[str, None] = {}
        for post_id in list(posts)[: amount * 2]:
            if len(urls) >= amount:
                break
            async with session.get("https://realbooru.com/index.php",
                                   params={"page": "post", "s": "view", "id": post_id}) as r:
                html = await r.text()
            tags_found = " ".join(re.findall(r'class="tag-type-[^"]*"[^>]*>.*?>([^<]+)</a>', html))
            if is_blocked(tags_found):
                continue
            m = re.search(r'<meta property="og:image" content="([^"]+)"', html) \
                or re.search(r'<img[^>]+id="image"[^>]+src="([^"]+)"', html)
            if not m:
                continue
            url = m.group(1)
            if not url.lower().endswith(IMAGE_EXTS):
                continue
            urls[url] = None
            await asyncio.sleep(0.2)

    out = list(urls)
    random.shuffle(out)
    print(f"realb: returning {len(out)} urls from {len(posts)} posts")
    return out[:amount]


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")


@bot.command(name="realb")
async def realb(ctx: commands.Context, tag: str, amount: int = 1):
    if not (isinstance(ctx.channel, discord.TextChannel) and ctx.channel.is_nsfw()):
        return await ctx.send("This command only works in NSFW channels.")

    amount = max(1, min(amount, MAX_AMOUNT))
    async with ctx.typing():
        try:
            urls = await fetch_realbooru(tag, amount)
        except Exception as e:
            print(f"realb fetch error: {e!r}")
            return await ctx.send("Couldn't reach Realbooru. Try again later.")

    if not urls:
        return await ctx.send("No results.")

    for i in range(0, len(urls), 10):
        embeds = [discord.Embed().set_image(url=u) for u in urls[i:i + 10]]
        await ctx.send(embeds=embeds)
        await asyncio.sleep(1.5)


@realb.error
async def realb_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("Usage: `L.realb <tag> <amount>`. Use underscores for multi-word tags.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send("Amount must be a number (max 200).")
    else:
        raise error


bot.run(os.environ["DISCORD_TOKEN"])
