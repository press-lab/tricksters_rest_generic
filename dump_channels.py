"""Standalone script: dump Discord channel messages to lore_scrapes/."""
import asyncio
import time
from pathlib import Path

import discord
from dotenv import load_dotenv
import os

load_dotenv(Path(__file__).resolve().parent / ".env")

CHANNELS = [
    1512162994765824073,
    1512294453921058846,
]
LIMIT = 2000
OUT_DIR = Path(__file__).resolve().parent / "lore_scrapes"

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)


@client.event
async def on_ready():
    print(f"Logged in as {client.user}")
    OUT_DIR.mkdir(exist_ok=True)
    for channel_id in CHANNELS:
        channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
        lines = []
        async for msg in channel.history(limit=LIMIT, oldest_first=False):
            ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
            label = f"[BOT] {msg.author.display_name}" if msg.author.bot else msg.author.display_name
            lines.append(f"[{ts}] {label}: {msg.content}")
        lines.reverse()
        out = OUT_DIR / f"dump_{int(time.time())}_{channel_id}.txt"
        out.write_text("\n".join(lines), encoding="utf-8")
        print(f"  {channel_id}: {len(lines)} messages -> {out.name}")
    await client.close()


client.run(os.environ["DISCORD_TOKEN"])
