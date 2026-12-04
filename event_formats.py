"""Daily event formats: the game logic for each kind of day, with no Discord calls.

A format turns a day into three things: a script (picked once when the event starts),
a state (changed as people play), and what to show (the panel, the status line, the recap).
The script starts as a code-made fallback; when the AI is available it fills in the
flavor through ai_prompt/apply_ai. The rules themselves always stay in code.
The engine in event_engine.py handles Discord, scheduling and storage.
"""
from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Event:
    id: int
    channel_id: int
    day: str
    format_name: str
    host: str
    script: dict
    state: dict
    sticky_message_id: int | None = None


@dataclass(frozen=True)
class Incoming:
    author_id: int
    author_name: str
    content: str
    at: float = 0.0


@dataclass(frozen=True)
class Outcome:
    changed: bool = False
    react: str | None = None
    # Host speaks this line in character.
    say: str | None = None
    # Plain bot message with no character label (stage directions, clues).
    announce: str | None = None
    # Host replies in character via the AI; this is the instruction.
    improvise: str | None = None
    # Send say/improvise as a reply to the triggering message.
    reply: bool = False
    # Move the panel to the bottom of the channel now (something urgent is on it).
    bump: bool = False


@dataclass(frozen=True)
class Panel:
    title: str
    description: str
    color: int
    fields: tuple[tuple[str, str], ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class Button:
    action: str
    label: str
    emoji: str | None = None
    style: str = "secondary"  # primary, secondary, success, danger


@dataclass(frozen=True)
class Press:
    user_id: int
    user_name: str
    action: str
    at: float


@dataclass(frozen=True)
class ButtonResult:
    outcome: Outcome = Outcome()
    # Private reply to the presser; when the panel didn't change this is the only response.
    private: str | None = None


@dataclass(frozen=True)
class ReactionIn:
    user_id: int
    user_name: str
    message_id: int
    emoji: str


class Format:
    name: str = ""
    label: str = ""
    # Engine fetches yesterday's messages into prep["history"] before make_script.
    needs_history: bool = False

    def available(self, prep: dict) -> bool:
        return True

    def make_script(self, host: str, rng: random.Random, recent_scripts: list[dict], prep: dict | None = None) -> dict:
        raise NotImplementedError

    def buttons(self, ev: Event) -> tuple[Button, ...]:
        return ()

    def on_button(self, ev: Event, press: Press, rng: random.Random) -> ButtonResult:
        return ButtonResult(private="That doesn't do anything right now.")

    def on_reaction(self, ev: Event, reaction: ReactionIn) -> Outcome:
        return Outcome()

    def engagement(self, ev: Event) -> int:
        """How many people took part; feeds how often this format gets picked."""
        return 0

    def debug(self, ev: Event) -> str:
        """The hidden answers, for admins testing the event."""
        return "Nothing hidden in this format."

    def watched_message(self, ev: Event) -> int | None:
        """A message the event depends on; the engine checks it still exists."""
        return None

    def keep_panel_visible(self, ev: Event) -> bool:
        """Whether to repost the panel when buried or missing."""
        return True

    def on_message_missing(self, ev: Event) -> Outcome:
        """The watched message was deleted."""
        return Outcome()

    def ai_prompt(self, host: str, profile: str, script: dict, recent_scripts: list[dict]) -> str | None:
        return None

    def apply_ai(self, script: dict, data: dict) -> dict:
        """Merge validated AI output into the script. Raise ValueError to keep the fallback."""
        return script

    def initial_state(self, script: dict, now: float) -> dict:
        return {}

    def opening(self, ev: Event) -> str | None:
        return None

    def on_message(self, ev: Event, msg: Incoming) -> Outcome:
        return Outcome()

    def on_tick(self, ev: Event, now: datetime) -> Outcome:
        return Outcome()

    def character_context(self, ev: Event, character: str) -> str | None:
        return None

    def panel(self, ev: Event) -> Panel:
        raise NotImplementedError

    def recap(self, ev: Event) -> str:
        raise NotImplementedError


_JSON_BLOCK = re.compile(r"\{.*\}", re.S)


def parse_json_object(text: str) -> dict:
    match = _JSON_BLOCK.search(text or "")
    if not match:
        raise ValueError("no JSON object in AI reply")
    data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise ValueError("AI reply is not a JSON object")
    return data


def clean_line(value, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError("expected text")
    value = " ".join(value.split())
    if not value or len(value) > max_len:
        raise ValueError(f"text empty or longer than {max_len}")
    return value


def clean_list(value, item_len: int, min_items: int, max_items: int) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("expected a list")
    items = []
    for item in value:
        try:
            items.append(clean_line(item, item_len))
        except ValueError:
            continue
    if len(items) < min_items:
        raise ValueError(f"need at least {min_items} items")
    return items[:max_items]


def clue_list(clues: list[str], shown: int, empty: str) -> str:
    """Revealed clues for a panel, newest marked, so a new clue is visible without a chat message."""
    lines = [f"{i}. {c}{' 🆕' if i == shown else ''}" for i, c in enumerate(clues[:shown], 1)]
    return "\n".join(lines) or empty


def due_count(started: float, now: datetime, interval_seconds: float, total: int) -> int:
    return max(0, min(total, int((now.timestamp() - started) // interval_seconds)))


def speech_prompt(host: str, profile: str, situation: str) -> str:
    return (
        f"{situation}\n\n"
        f"Character profile (for voice only):\n{trim_profile(profile)}\n\n"
        f"Write what {host} says: one or two short sentences, fully in {host}'s voice. "
        "No name label, no quotes.\n"
        'Reply with only JSON: {"speech": "..."}'
    )


WINTER_NOTE = (
    "It's December and the whole server is being festive, so keep everything winter-themed: snow, cold "
    "weather, cozy things, holiday food, decorations, gifts, and winter customs from around the world. "
    "Keep it playful and family-friendly, with no politics or religion."
)


def season_note(script: dict) -> str:
    """A line for AI prompts when the event's guest is a December visitor; nothing otherwise."""
    return f"{WINTER_NOTE}\n" if script.get("season") == "december" else ""


def trim_profile(profile: str, limit: int = 6000) -> str:
    profile = profile.strip()
    return profile if len(profile) <= limit else profile[:limit].rsplit("\n", 1)[0] + "\n…"
