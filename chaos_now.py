"""Trigger an immediate chaos chamber post to a specific channel via Discord REST API."""
import asyncio
import os
import sys
import httpx
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["DISCORD_TOKEN"]

CHANNEL_ID = int(sys.argv[1]) if len(sys.argv) > 1 else 1512162994765824073

async def main():
    headers = {"Authorization": f"Bot {TOKEN}"}
    # Fetch recent messages for context
    async with httpx.AsyncClient() as client:
        r = await client.get(
            f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages?limit=10",
            headers=headers,
        )
        r.raise_for_status()
        messages = r.json()

    context_lines = []
    for m in reversed(messages):
        author = m["author"].get("global_name") or m["author"]["username"]
        context_lines.append(f"{author}: {m['content']}")
    context = "\n".join(context_lines)

    # Build chaos prompt inline
    import tomllib
    with open("bot_config.toml", "rb") as f:
        cfg = tomllib.load(f)

    chaos_prompt = cfg["chaos_chamber"]["prompt"]
    system_prompt = cfg["personality"]["system_prompt"]

    from llm import ask_llm
    prompt = f"Recent messages:\n{context}\n\n{chaos_prompt}"

    # Use a simple string context (system prompt injected via ask_llm settings)
    response = ask_llm(prompt)
    print(f"Chaos response: {response}")

    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages",
            headers=headers,
            json={"content": response},
        )
        r.raise_for_status()
        print("Sent.")

asyncio.run(main())
