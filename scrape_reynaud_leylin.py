"""Export the Reynaud/Leylin conversation from Discord's general channel.

The script locates the Story Mode AI anchor message, discovers Leylin's user ID
from the messages that follow it, and writes only Reynaud and Leylin's messages
from the anchor onward.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys

import discord
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
GENERAL_CHANNEL_ID = 1512162994765824073
REYNAUD_USER_ID = 334192594953437186
DEFAULT_ANCHOR = (
    "There's this platform called Story Mode AI that I may or may not be involved with."
)
DEFAULT_OUTPUT = BASE_DIR / "reynaud_leylin_general.txt"
LOCAL_TZ = timezone(timedelta(hours=-7), name="MST")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export the Reynaud/Leylin conversation from #general-chat."
    )
    parser.add_argument("--channel-id", type=int, default=GENERAL_CHANNEL_ID)
    parser.add_argument("--reynaud-id", type=int, default=REYNAUD_USER_ID)
    parser.add_argument(
        "--leylin-id",
        type=int,
        help="Optional explicit Leylin Discord user ID.",
    )
    parser.add_argument(
        "--anchor",
        default=DEFAULT_ANCHOR,
        help="Unique text contained in the first Reynaud message to export.",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=7,
        help="How far back to search for the anchor (default: 7).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Transcript path (default: {DEFAULT_OUTPUT.name}).",
    )
    return parser.parse_args()


def normalized(value: str) -> str:
    return " ".join(value.casefold().replace("’", "'").split())


def author_names(author: discord.abc.User) -> set[str]:
    names = {
        getattr(author, "name", ""),
        getattr(author, "display_name", ""),
        getattr(author, "global_name", "") or "",
    }
    return {normalized(name) for name in names if name}


def render_content(message: discord.Message) -> str:
    parts: list[str] = []
    content = message.clean_content.strip()
    if content:
        parts.append(content)
    parts.extend(attachment.url for attachment in message.attachments)
    if not parts:
        parts.append("[No text; embed, sticker, or reaction-only message]")
    return "\n".join(parts)


def render_transcript(
    channel: discord.abc.GuildChannel,
    messages: list[discord.Message],
    reynaud_id: int,
    leylin_id: int,
) -> str:
    first = messages[0].created_at.astimezone(LOCAL_TZ)
    last = messages[-1].created_at.astimezone(LOCAL_TZ)
    participant_labels = {
        reynaud_id: "Reynaud",
        leylin_id: next(
            (
                message.author.display_name
                for message in messages
                if message.author.id == leylin_id
            ),
            "Leylin",
        ),
    }

    lines = [
        f"Discord transcript — #{getattr(channel, 'name', channel.id)}",
        (
            f"Range: {first.strftime('%Y-%m-%d %I:%M:%S %p %Z')} to "
            f"{last.strftime('%Y-%m-%d %I:%M:%S %p %Z')}"
        ),
        (
            "Participants: "
            f"{participant_labels[reynaud_id]} and "
            f"{participant_labels[leylin_id]}"
        ),
        "",
    ]

    previous_date = None
    for message in messages:
        local_time = message.created_at.astimezone(LOCAL_TZ)
        current_date = local_time.date()
        if current_date != previous_date:
            if previous_date is not None:
                lines.append("")
            lines.append(f"--- {local_time.strftime('%A, %B %d, %Y')} ---")
            previous_date = current_date

        content_lines = render_content(message).splitlines()
        prefix = (
            f"[{local_time.strftime('%I:%M:%S %p').lstrip('0')}] "
            f"{participant_labels[message.author.id]}: "
        )
        lines.append(prefix + content_lines[0])
        indent = " " * len(prefix)
        lines.extend(indent + line for line in content_lines[1:])

    return "\n".join(lines) + "\n"


async def scrape(args: argparse.Namespace) -> tuple[Path, int, int, str]:
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN is not set in .env or the environment.")

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    result: tuple[Path, int, int, str] | None = None
    failure: BaseException | None = None

    @client.event
    async def on_ready() -> None:
        nonlocal failure, result
        try:
            channel = client.get_channel(args.channel_id)
            if channel is None:
                channel = await client.fetch_channel(args.channel_id)
            if not hasattr(channel, "history"):
                raise RuntimeError(f"Channel {args.channel_id} has no message history.")

            cutoff = datetime.now(timezone.utc) - timedelta(days=args.lookback_days)
            history = [
                message
                async for message in channel.history(
                    limit=None,
                    after=cutoff,
                    oldest_first=True,
                )
            ]

            anchor_text = normalized(args.anchor)
            anchor_index = next(
                (
                    index
                    for index, message in enumerate(history)
                    if message.author.id == args.reynaud_id
                    and anchor_text in normalized(message.content)
                ),
                None,
            )
            if anchor_index is None:
                raise RuntimeError(
                    f"Anchor not found in the last {args.lookback_days} day(s): "
                    f"{args.anchor!r}"
                )

            from_anchor = history[anchor_index:]
            leylin_id = args.leylin_id
            if leylin_id is None:
                candidates = {
                    message.author.id: message.author.display_name
                    for message in from_anchor
                    if message.author.id != args.reynaud_id
                    and "leylin" in author_names(message.author)
                }
                if len(candidates) != 1:
                    rendered = ", ".join(
                        f"{name} ({user_id})" for user_id, name in candidates.items()
                    )
                    raise RuntimeError(
                        "Could not uniquely resolve Leylin after the anchor. "
                        f"Candidates: {rendered or 'none'}. Use --leylin-id."
                    )
                leylin_id = next(iter(candidates))

            conversation = [
                message
                for message in from_anchor
                if message.author.id in {args.reynaud_id, leylin_id}
            ]
            if not conversation:
                raise RuntimeError("No Reynaud/Leylin messages found after the anchor.")

            output = args.output.expanduser().resolve()
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                render_transcript(
                    channel,
                    conversation,
                    args.reynaud_id,
                    leylin_id,
                ),
                encoding="utf-8",
            )
            result = (
                output,
                len(conversation),
                leylin_id,
                conversation[-1].author.display_name,
            )
        except BaseException as exc:
            failure = exc
        finally:
            await client.close()

    await client.start(token)
    if failure is not None:
        raise failure
    if result is None:
        raise RuntimeError("Discord closed before the transcript was written.")
    return result


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(BASE_DIR / ".env")
    args = parse_args()
    try:
        output, count, leylin_id, last_author = asyncio.run(scrape(args))
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"Wrote {count} messages to {output}")
    print(f"Resolved Leylin user ID: {leylin_id}")
    print(f"Last included message author: {last_author}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
