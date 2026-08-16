"""One-off: scrape human Discord messages after a lore cutoff.

Set LORE_CUTOFF_UTC to force the starting timestamp, for example:
LORE_CUTOFF_UTC="2026-06-23 22:44:14 UTC"
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import sys
import time

import discord
from dotenv import load_dotenv


sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

BASE_DIR = Path(__file__).resolve().parent
SCRAPES_DIR = BASE_DIR / "lore_scrapes"
LAST_RUN_FILE = SCRAPES_DIR / "last_run.txt"
CHANNELS = [1512162994765824073, 1513315475403178105]

def parse_cutoff(value: str) -> datetime:
    value = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            dt = datetime.strptime(value, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    raise ValueError(f"Unsupported cutoff format: {value!r}")


def load_cutoff() -> datetime:
    forced = os.getenv("LORE_CUTOFF_UTC")
    if forced:
        return parse_cutoff(forced)

    if LAST_RUN_FILE.exists():
        line = LAST_RUN_FILE.read_text(encoding="utf-8").split("(cutoff:")[0].strip()
        return parse_cutoff(line)

    return datetime.now(timezone.utc) - timedelta(hours=48)


CUTOFF: datetime

client: discord.Client


async def on_ready():
    print(f"Logged in as {client.user}; cutoff {CUTOFF.isoformat()}")
    SCRAPES_DIR.mkdir(exist_ok=True)

    for channel_id in CHANNELS:
        channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
        lines: list[str] = []
        async for msg in channel.history(limit=None, after=CUTOFF, oldest_first=True):
            if msg.author.bot:
                continue
            content = " ".join(msg.content.split())
            if not content:
                continue
            timestamp = msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            lines.append(
                f"[{timestamp}] [message_id:{msg.id}] {msg.author.display_name} "
                f"(user_id:{msg.author.id}): {content}"
            )

        out = SCRAPES_DIR / f"lore_since_last_{int(time.time())}_{channel_id}.txt"
        out.write_text("\n".join(lines), encoding="utf-8")
        print(f"  {channel_id}: {len(lines)} human message(s) -> {out.name}")

    await client.close()


def main() -> None:
    global client, CUTOFF
    load_dotenv(BASE_DIR / ".env")
    CUTOFF = load_cutoff()
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    client.event(on_ready)
    client.run(os.environ["DISCORD_TOKEN"])


if __name__ == "__main__":
    main()
