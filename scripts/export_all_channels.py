"""Export full history of every channel/thread the bot can read to JSONL.

Usage (from repo root):  .venv311\\Scripts\\python scripts\\export_all_channels.py
Token: DISCORD_TOKEN from .env, else the Windows environment variable.
Output: lore_scrapes/full_export_<unix_ts>/ (gitignored). Token is never printed.
"""
import asyncio
import json
import os
import re
import time
from pathlib import Path

import discord
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
TOKEN = os.environ.get("DISCORD_TOKEN")
GUILD_ID = os.environ.get("DISCORD_GUILD_ID")
OUT = ROOT / "lore_scrapes" / f"full_export_{int(time.time())}"

intents = discord.Intents.default()
intents.message_content = True
intents.members = False
client = discord.Client(intents=intents)


def slug(s):
    return re.sub(r"[^\w\-]+", "_", s, flags=re.UNICODE).strip("_")[:60] or "x"


def msg_row(m):
    return {
        "id": str(m.id),
        "ts": m.created_at.isoformat(),
        "author": m.author.display_name,
        "author_name": str(m.author),
        "author_id": str(m.author.id),
        "bot": m.author.bot,
        "content": m.content,
        "reply_to": str(m.reference.message_id) if m.reference and m.reference.message_id else None,
        "attachments": [{"name": a.filename, "url": a.url, "type": a.content_type} for a in m.attachments],
        "embeds": [{"title": e.title, "desc": e.description, "image": e.image.url if e.image else None} for e in m.embeds],
        "stickers": [s.name for s in m.stickers],
        "reactions": [{"emoji": str(r.emoji), "count": r.count} for r in m.reactions],
        "pinned": m.pinned,
        "edited": m.edited_at.isoformat() if m.edited_at else None,
    }


async def dump(target, label, manifest):
    path = OUT / f"{slug(label)}_{target.id}.jsonl"
    n = 0
    first = last = None
    try:
        with path.open("w", encoding="utf-8") as f:
            async for m in target.history(limit=None, oldest_first=True):
                f.write(json.dumps(msg_row(m), ensure_ascii=False) + "\n")
                n += 1
                first = first or m.created_at.isoformat()
                last = m.created_at.isoformat()
        status = "ok"
    except discord.Forbidden:
        status = "forbidden"
    except Exception as e:  # keep going on odd channels
        status = f"error: {type(e).__name__}: {e}"
    if n == 0 and path.exists():
        path.unlink()
    manifest.append({"label": label, "id": str(target.id), "messages": n, "first": first, "last": last, "status": status})
    print(f"  {label}: {n} msgs ({status})", flush=True)


@client.event
async def on_ready():
    OUT.mkdir(parents=True, exist_ok=True)
    print(f"Logged in as {client.user}; writing to {OUT}", flush=True)
    guilds = [g for g in client.guilds if not GUILD_ID or str(g.id) == str(GUILD_ID)] or client.guilds
    manifest = []
    for g in guilds:
        print(f"Guild: {g.name}", flush=True)
        me = g.me
        meta = {"guild": g.name, "guild_id": str(g.id), "channels": []}
        for ch in sorted(g.channels, key=lambda c: (c.category.position if c.category else -1, c.position)):
            meta["channels"].append({"id": str(ch.id), "name": ch.name, "type": str(ch.type),
                                     "category": ch.category.name if ch.category else None,
                                     "topic": getattr(ch, "topic", None)})
            perms = ch.permissions_for(me)
            if not (perms.view_channel and perms.read_message_history):
                continue
            if isinstance(ch, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel)):
                await dump(ch, f"{g.name}/{ch.name}", manifest)
            if isinstance(ch, (discord.TextChannel, discord.ForumChannel)):
                threads = list(ch.threads)
                try:
                    async for t in ch.archived_threads(limit=None):
                        threads.append(t)
                except Exception:
                    pass
                seen = set()
                for t in threads:
                    if t.id in seen:
                        continue
                    seen.add(t.id)
                    await dump(t, f"{g.name}/{ch.name}/thread-{t.name}", manifest)
        (OUT / f"guild_{g.id}_channels.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    total = sum(x["messages"] for x in manifest)
    print(f"Done: {total} messages across {sum(1 for x in manifest if x['messages'])} channels -> {OUT}", flush=True)
    await client.close()


if not TOKEN:
    raise SystemExit("DISCORD_TOKEN not found in .env or environment")
client.run(TOKEN, log_handler=None)
