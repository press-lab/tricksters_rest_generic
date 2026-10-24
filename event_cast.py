"""One-day guests: every event gets a brand-new character, used once and never again.

The AI invents the character to suit the day's format. When it can't (budget, outage, bad
output), a built-in generator mixes a made-up name with an archetype and a quirk. Names
that have ever hosted before, or that belong to a regular character, are never reused.
"""
from __future__ import annotations

import random
import re

from event_formats import clean_line

_NAME = re.compile(r"^[A-Z][a-z]{2,13}$")
_EMOJI = re.compile(r"^[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍]{1,8}$")

_STARTS = ("Bram", "Quill", "Fen", "Mor", "Tess", "Wex", "Lum", "Zan", "Cor", "Hal", "Ori", "Vell", "Pim",
           "Dax", "Nell", "Ruk", "Sil", "Tov", "Yar", "Juno", "Kip", "Ost", "Bix", "Mab")
_ENDS = ("wick", "ble", "dra", "ion", "by", "ette", "o", "ax", "in", "ra", "dle", "mer", "ith", "us", "ly", "ock")
_ARCHETYPES = (
    ("a retired lighthouse keeper who misses the sea", "🏮"),
    ("a traveling soup merchant with a very large pot", "🍲"),
    ("a nervous apprentice wizard on their first solo job", "🪄"),
    ("a pirate who is deeply afraid of water", "🏴‍☠️"),
    ("a ghost who is bad at haunting", "👻"),
    ("a royal food taster on holiday", "👑"),
    ("a time traveler who lost their watch", "⏳"),
    ("a librarian who shushes everything, including the wind", "📚"),
    ("a frog who was knighted by accident", "🐸"),
    ("a disgraced fortune teller trying to win back trust", "🔮"),
    ("a mail carrier for the moon", "🌙"),
    ("a retired villain who now runs a bakery", "🥐"),
    ("a scarecrow on their first day off", "🌾"),
    ("a dragon who only hoards spoons", "🥄"),
    ("a detective who solves mysteries nobody asked about", "🕵️"),
    ("a robot learning what feelings are", "🤖"),
)
_QUIRKS = (
    "asks a question at the end of nearly every sentence",
    "is extremely, almost alarmingly polite",
    "exaggerates absolutely everything",
    "refers to themselves in the third person",
    "collects buttons and mentions it too often",
    "is suspicious of anyone who seems too happy",
    "gives everyone a nickname",
    "speaks like a sports commentator",
    "is convinced it's a different day of the week",
    "narrates their own actions in a dramatic whisper",
    "is extremely competitive about small things",
    "quotes a grandmother nobody has met",
)


def build_profile(c: dict) -> str:
    lines = [f"You are {c['name']}, {c['title']}. {c['concept']}", f"Personality: {c['personality']}",
             f"How you talk: {c['voice']}"]
    if c.get("catchphrase"):
        lines.append(f"Catchphrase (use rarely): {c['catchphrase']}")
    lines.append("You're a one-day guest in this Discord channel. You arrived this morning, leave at midnight, "
                 "and won't be back. Keep replies short and playful.")
    return "\n".join(lines)


def _taken(name: str, used: set[str]) -> bool:
    return name.lower() in used


def fallback_character(rng: random.Random, used: set[str]) -> dict:
    for _ in range(200):
        name = rng.choice(_STARTS) + rng.choice(_ENDS)
        if _NAME.match(name) and not _taken(name, used):
            break
    else:
        name = f"{rng.choice(_STARTS)}{rng.choice(_ENDS)}{rng.randint(2, 99)}".capitalize()
    concept, emoji = rng.choice(_ARCHETYPES)
    quirk = rng.choice(_QUIRKS)
    character = {
        "name": name,
        "title": "the Wanderer",
        "emoji": emoji,
        "concept": f"{name} is {concept}.",
        "personality": f"{name} {quirk}. Friendly, curious about everyone here, and a little odd.",
        "voice": "Short, lively sentences with a clear personality.",
        "catchphrase": "",
        "source": "backup",
    }
    character["profile"] = build_profile(character)
    return character


def cast_prompt(role: str, used_names: list[str]) -> str:
    avoid = f"Don't use any of these names: {', '.join(used_names[-60:])}.\n" if used_names else ""
    return (
        "Invent a brand-new, one-of-a-kind character who will visit a Discord server for one day only "
        "and then never return.\n"
        f"Today their job is: {role}\n"
        "Make them specific, funny and memorable. Don't use an existing famous character or a real person.\n"
        f"{avoid}"
        "Reply with only a JSON object with these keys:\n"
        '"name": a made-up first name, one word, 3-14 letters, no spaces.\n'
        '"title": 2-5 words, like "the Lamplighter" or "Keeper of Lost Socks".\n'
        '"emoji": one emoji for them.\n'
        '"concept": one sentence on who they are.\n'
        '"personality": 2-4 sentences on what they want, fear and fuss over.\n'
        '"voice": 1-2 sentences on how they talk.\n'
        '"catchphrase": a short catchphrase.'
    )


def apply_cast(data: dict, used: set[str]) -> dict:
    name = clean_line(data.get("name"), 14)
    if not _NAME.match(name):
        raise ValueError(f"bad name {name!r}")
    if _taken(name, used):
        raise ValueError(f"name {name!r} was already used")
    emoji = data.get("emoji")
    if not (isinstance(emoji, str) and _EMOJI.match(emoji.strip())):
        raise ValueError("emoji is not an emoji")
    character = {
        "name": name,
        "title": clean_line(data.get("title"), 50),
        "emoji": emoji.strip(),
        "concept": clean_line(data.get("concept"), 250),
        "personality": clean_line(data.get("personality"), 600),
        "voice": clean_line(data.get("voice"), 300),
        "catchphrase": clean_line(data.get("catchphrase"), 100) if data.get("catchphrase") else "",
        "source": "ai",
    }
    character["profile"] = build_profile(character)
    return character
