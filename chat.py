"""Standalone terminal REPL for chatting with configured personalities."""

from __future__ import annotations

import argparse
import sys

from application import Application, create_application
from conversation import ConversationContext, ConversationTurn
from language_model import BudgetExhausted
from personality_registry import format_character_response


def list_characters(application: Application) -> None:
    names = [personality.name for personality in application.personalities.visible]
    print("Available characters: " + ", ".join(names))


def run_repl(application: Application, initial_character: str | None) -> None:
    registry = application.personalities
    if not registry.personalities:
        print("No personalities configured in bot_config.toml.")
        sys.exit(1)

    if initial_character:
        personality = registry.find(initial_character)
        if personality is None:
            print(f"Unknown character: {initial_character!r}")
            list_characters(application)
            sys.exit(1)
    else:
        personality = registry.visible[0] if registry.visible else registry.personalities[0]

    turns: list[ConversationTurn] = []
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
            list_characters(application)
            continue
        if line == "/clear":
            turns.clear()
            print("(conversation cleared)")
            continue
        if line.startswith("/char "):
            name = line[6:].strip()
            new_personality = registry.find(name)
            if new_personality is None:
                print(f"Unknown character: {name!r}")
                list_characters(application)
            else:
                personality = new_personality
                turns.clear()
                print(f"Switched to {personality.name}. History cleared.")
            continue
        if line.startswith("/"):
            print(f"Unknown command: {line!r}. Type /help for commands.")
            continue

        context = ConversationContext(turns=tuple(turns))
        try:
            raw = application.llm.ask(line, personality, context)
        except BudgetExhausted as error:
            print(f"(budget exhausted: {error})")
            continue
        except Exception as error:
            print(f"(error: {error})")
            continue
        print(format_character_response(raw, personality))
        turns.extend(
            (
                ConversationTurn(role="user", content=line),
                ConversationTurn(role="assistant", content=raw),
            )
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Terminal chat with bot characters.")
    parser.add_argument("character", nargs="?", help="Character to start with")
    parser.add_argument(
        "--list",
        action="store_true",
        help="List available characters and exit",
    )
    args = parser.parse_args()
    application = create_application()
    if args.list:
        list_characters(application)
        return
    run_repl(application, args.character)


if __name__ == "__main__":
    main()
