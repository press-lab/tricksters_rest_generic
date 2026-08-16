"""Trigger an immediate chaos post through Discord's REST API."""

from __future__ import annotations

import asyncio
import sys

import httpx

from application import create_application
from conversation import ConversationContext, ConversationTurn
from personality_registry import format_character_response


CHANNEL_ID = int(sys.argv[1]) if len(sys.argv) > 1 else 1512162994765824073


async def main() -> None:
    application = create_application()
    token = application.settings.discord_token
    headers = {"Authorization": f"Bot {token}"}
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages?limit=10",
            headers=headers,
        )
        response.raise_for_status()
        messages = response.json()

    context_lines = []
    for message in reversed(messages):
        author = (
            message["author"].get("global_name")
            or message["author"]["username"]
        )
        context_lines.append(f"{author}: {message['content']}")
    personality = application.personalities.resolve(None)
    context = ConversationContext(
        turns=(
            ConversationTurn(
                role="user",
                content="Recent messages:\n" + "\n".join(context_lines),
            ),
        )
    )
    raw = await asyncio.to_thread(
        application.llm.ask,
        "Say something suitable for the configured chaos chamber.",
        personality,
        context,
    )
    visible = format_character_response(raw, personality)
    print(f"Chaos response: {visible}")

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages",
            headers=headers,
            json={"content": visible},
        )
        response.raise_for_status()
    print("Sent.")


if __name__ == "__main__":
    asyncio.run(main())
