"""Standalone terminal REPL for chatting with bot personalities — no Discord needed.

Usage:
    python chat.py [character]          # start with optional character name
    python chat.py --list               # list available characters

Inside the REPL:
    /char <name>    switch character
    /chars          list characters
    /clear          reset conversation history
    /quit or /exit  quit
"""

import argparse
import sys

from config import settings
from bot import (
    find_personality_by_name,
    parse_personality_from_prompt,
    prepare_for_discord,
)
from llm import ask_llm, BudgetExhausted


class SimpleContext:
    """Minimal ChannelContext-compatible object for terminal use."""
    def __init__(self):
        self.static = ""
        self.lore = ""
        self.turns: list[dict] = []
        self.verified_speaker = None

    def add_user(self, text: str) -> None:
        if self.turns and self.turns[-1]["role"] == "user":
            self.turns[-1]["content"] += "\n" + text
        else:
            self.turns.append({"role": "user", "content": text})

    def add_assistant(self, text: str) -> None:
        if self.turns and self.turns[-1]["role"] == "assistant":
            self.turns[-1]["content"] += "\n" + text
        else:
            self.turns.append({"role": "assistant", "content": text})

    def clear(self) -> None:
        self.turns.clear()


def list_characters() -> None:
    names = [p.name for p in settings.personalities if not p.hidden]
    print("Available characters: " + ", ".join(names))


def run_repl(initial_character: str | None) -> None:
    if not settings.personalities:
        print("No personalities configured in bot_config.toml.")
        sys.exit(1)

    if initial_character:
        personality = find_personality_by_name(initial_character)
        if personality is None:
            print(f"Unknown character: {initial_character!r}")
            list_characters()
            sys.exit(1)
    else:
        personality = next((p for p in settings.personalities if not p.hidden), settings.personalities[0])

    ctx = SimpleContext()
    print(f"Chatting with {personality.name}. Type /help for commands.")

    while True:
        try:
            line = input(f"[{personality.name}] > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not line:
            continue

        if line in {"/quit", "/exit", "/q"}:
            break

        if line in {"/help", "/?"}:
            print(
                "  /char <name>   switch character\n"
                "  /chars         list characters\n"
                "  /clear         reset conversation history\n"
                "  /quit          exit"
            )
            continue

        if line == "/chars":
            list_characters()
            continue

        if line == "/clear":
            ctx.clear()
            print(f"(conversation cleared)")
            continue

        if line.startswith("/char "):
            name = line[6:].strip()
            new_p = find_personality_by_name(name)
            if new_p is None:
                print(f"Unknown character: {name!r}")
                list_characters()
            else:
                personality = new_p
                ctx.clear()
                print(f"Switched to {personality.name}. History cleared.")
            continue

        if line.startswith("/"):
            print(f"Unknown command: {line!r}. Type /help for commands.")
            continue

        ctx.add_user(line)
        try:
            raw = ask_llm(line, personality, ctx)
        except BudgetExhausted as exc:
            print(f"(budget exhausted: {exc})")
            ctx.turns.pop()
            continue
        except Exception as exc:
            print(f"(error: {exc})")
            ctx.turns.pop()
            continue

        formatted = prepare_for_discord(raw, personality)
        print(formatted)
        ctx.add_assistant(raw)


def main() -> None:
    parser = argparse.ArgumentParser(description="Terminal chat with bot characters.")
    parser.add_argument("character", nargs="?", help="Character to start with")
    parser.add_argument("--list", action="store_true", help="List available characters and exit")
    args = parser.parse_args()

    if args.list:
        list_characters()
        return

    run_repl(args.character)


if __name__ == "__main__":
    main()
