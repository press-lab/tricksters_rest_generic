import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
import discord
from dotenv import load_dotenv
import os

sys.stdout.reconfigure(encoding="utf-8")

CHANNEL_IDS = [
    1512294453921058846,
    1512162994765824073,
    1512161185460519074,
    1511724471352819775,
    1513315475403178105,
]
CUTOFF = datetime.now(timezone.utc) - timedelta(hours=24)
OUT_DIR = Path(__file__).resolve().parent / "lore_scrapes"

client: discord.Client


async def on_ready():
    print(f"Logged in as {client.user}")
    OUT_DIR.mkdir(exist_ok=True)
    for channel_id in CHANNEL_IDS:
        try:
            channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
            lines = []
            async for msg in channel.history(limit=2000, oldest_first=False, after=CUTOFF):
                ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
                label = f"[BOT] {msg.author.display_name}" if msg.author.bot else msg.author.display_name
                lines.append(f"[{ts}] {label}: {msg.content}")
            lines.reverse()
            name = getattr(channel, "name", str(channel_id))
            out = OUT_DIR / f"24h_{int(time.time())}_{name}_{channel_id}.txt"
            out.write_text("\n".join(lines), encoding="utf-8")
            print(f"  {name} ({channel_id}): {len(lines)} messages -> {out.name}")
        except Exception as e:
            print(f"  {channel_id}: FAILED — {e}")
    await client.close()


def main() -> None:
    global client
    load_dotenv(Path(__file__).resolve().parent / ".env")
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    client.event(on_ready)
    client.run(os.environ["DISCORD_TOKEN"])


if __name__ == "__main__":
    main()
