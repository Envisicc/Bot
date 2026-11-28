import asyncio
import json
import os
import random

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

MAX_AMOUNT = 200
PAGE_SIZE = 100
MAX_PAGES = 5
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp")
BLOCKED = ("loli", "shota", "child", "underage", "minor", "toddler",
           "infant", "preteen", "teen", "kid", "cub")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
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
    words = set(text.lower().replace(",", " ").split())
    return any(b in words for b in BLOCKED)


async def fetch_realbooru(tag: str, amount: int) -> list[str]:
    if is_blocked(tag):
        print(f"realb: tag blocked: {tag!r}")
        return []
    query = f"{tag.strip()} -loli -shota -child -underage"
    urls: dict[str, None] = {}

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        for pid in range(MAX_PAGES):
            if len(urls) >= amount:
                break
            params = {
                "page": "dapi", "s": "post", "q": "index", "json": 1,
                "limit": PAGE_SIZE, "pid": pid, "tags": query,
            }
            async with session.get("https://realbooru.com/index.php", params=params) as r:
                text = await r.text()
                print(f"realb: pid={pid} status={r.status} "
                      f"type={r.headers.get('Content-Type')} len={len(text)} "
                      f"head={text[:200]!r}")
            if not text.strip():
                break
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                break
            posts = data if isinstance(data, list) else data.get("post", [])
            if not posts:
                break
            for p in posts:
                image = p.get("image", "")
                if not image.lower().endswith(IMAGE_EXTS):
                    continue
                if is_blocked(p.get("tags", "")):
                    continue
                urls[f"https://realbooru.com/images/{p['directory']}/{image}"] = None

    out = list(urls)
    random.shuffle(out)
    print(f"realb: returning {len(out[:amount])} urls")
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
