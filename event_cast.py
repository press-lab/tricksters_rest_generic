"""Daily guests: who hosts each event.

Guests come from guests/roster.toml, each with a personality file in guests/personalities/.
They rotate in a fixed order: the roster shuffled once with a fixed seed, then arranged so
the same story doesn't come up again within the next few guests. Each event takes the guest
after the last roster guest to host in that channel, wrapping around after the last one.
If no roster guest can be loaded, a built-in generator makes a simple stand-in.
"""
from __future__ import annotations

import random
import re
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

ROSTER_PATH = Path(__file__).resolve().parent / "guests" / "roster.toml"
ROSTER_DIR = ROSTER_PATH.parent / "personalities"
ROTATION_SEED = "trickster-guests"
SOURCE_SPACING = 8  # no two guests from the same story within this many in a row

_NAME = re.compile(r"^[A-Z][A-Za-z'\-]{2,13}$")
_NO_POLITICS = ("Never talk about politics or religion. If someone brings them up, change the subject "
                "playfully and in character.")
_ONE_DAY = ("You're a one-day guest in this Discord channel: you arrived today and leave at midnight. "
            "Speak only in the voice described above, with its rhythm, words and habits, and respect its "
            "Never list. Don't drift into generic friendliness or borrow other characters' catchphrases. "
            "The example lines show your voice; never repeat them word for word.\n"
            "You don't know today's hidden answers (where a key is, a secret, a weakness, a solution). "
            "Never invent a location, clue or answer. If someone wants a hint, point them to the clues on "
            "the panel, in your own voice.")
_HARD_CAP = re.compile(r"Hard cap:\s*(\d+)\s*words", re.I)
DEFAULT_MAX_WORDS = 60

_STARTS = ("Bram", "Quill", "Fen", "Mor", "Tess", "Wex", "Lum", "Zan", "Cor", "Hal", "Ori", "Vell", "Pim",
           "Dax", "Nell", "Ruk", "Sil", "Tov", "Yar", "Juno", "Kip", "Ost", "Bix", "Mab")
_ENDS = ("wick", "ble", "dra", "ion", "by", "ette", "o", "ax", "in", "ra", "dle", "mer", "ith", "us", "ly", "ock")
_ARCHETYPES = (
    ("a retired lighthouse keeper who misses the sea", "🏮"),
    ("a traveling soup merchant with a very large pot", "🍲"),
    ("a nervous apprentice wizard on their first solo job", "🪄"),
    ("a ghost who is bad at haunting", "👻"),
    ("a time traveler who lost their watch", "⏳"),
    ("a frog who was knighted by accident", "🐸"),
    ("a mail carrier for the moon", "🌙"),
    ("a retired villain who now runs a bakery", "🥐"),
)
_QUIRKS = (
    "asks a question at the end of nearly every sentence",
    "is extremely, almost alarmingly polite",
    "exaggerates absolutely everything",
    "gives everyone a nickname",
    "speaks like a sports commentator",
    "narrates their own actions in a dramatic whisper",
)


def load_roster(path: Path = ROSTER_PATH) -> list[dict]:
    """The guests from guests/roster.toml, in file order. Empty if there's no file."""
    if not path.exists():
        return []
    with path.open("rb") as f:
        return list(tomllib.load(f).get("guest", []))


def roster_file(entry: dict, directory: Path = ROSTER_DIR) -> Path:
    """A guest's personality file: <name lowercased>.txt unless the entry names another (`file`)."""
    return directory / entry.get("file", f"{entry['name'].lower()}.txt")


def roster_guest(entry: dict, directory: Path = ROSTER_DIR) -> dict | None:
    """A roster entry as a guest, with its personality file as the profile. None if the file is missing."""
    path = roster_file(entry, directory)
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return None
    full_name = entry.get("full_name")
    cap = _HARD_CAP.search(text)
    guest = {
        "name": entry["name"],
        "title": entry.get("title", ""),
        "emoji": entry.get("emoji", ""),
        "concept": entry.get("concept") or f"{full_name or entry['name']} from {entry.get('source', '')}",
        "kind": entry.get("kind", "fictional"),
        "source": "roster",
        "max_words": int(cap.group(1)) if cap else DEFAULT_MAX_WORDS,
        "profile": f"{text}\n\n{_ONE_DAY}\n{_NO_POLITICS}",
    }
    if full_name:
        guest["full_name"] = full_name
    if entry.get("source"):
        guest["source_work"] = entry["source"]
    if entry.get("day"):
        guest["season"] = "december"
        guest["day"] = int(entry["day"])
    return guest


DECEMBER_PATH = ROSTER_PATH.with_name("december.toml")


def load_december(path: Path = DECEMBER_PATH) -> list[dict]:
    """The 31 December visitors in calendar order (each entry has a `day`). Empty if there's no file."""
    return sorted(load_roster(path), key=lambda entry: int(entry["day"]))


def december_guest(query: str, entries: list[dict] | None = None, directory: Path = ROSTER_DIR) -> dict | None:
    """A December visitor by day number ("25") or name ("Santa"). None if there's no match or no file."""
    entries = load_december() if entries is None else entries
    text = str(query).strip().lower()
    if text.isdigit():
        entry = next((e for e in entries if int(e["day"]) == int(text)), None)
    else:
        entry = next((e for e in entries if e["name"].lower() == text), None)
    return roster_guest(entry, directory) if entry else None


def rotation(roster: list[dict]) -> list[dict]:
    """The fixed order guests take turns in: a seeded shuffle, spaced so stories don't cluster."""
    pool = roster[:]
    random.Random(ROTATION_SEED).shuffle(pool)
    order: list[dict] = []
    while pool:
        recent = {g.get("source") for g in order[-SOURCE_SPACING:] if g.get("source")}
        pick = next((g for g in pool if g.get("source") not in recent), pool[0])
        order.append(pick)
        pool.remove(pick)
    return order


def rotation_position(order: list[dict], recent_hosts: list[str]) -> int:
    """Index in the rotation of the next guest: the one after the newest roster guest in recent_hosts."""
    names = [g["name"].lower() for g in order]
    for host in recent_hosts:
        if host.lower() in names:
            return (names.index(host.lower()) + 1) % len(order)
    return 0


def next_guest(roster: list[dict], recent_hosts: list[str], directory: Path = ROSTER_DIR) -> dict | None:
    """The next roster guest in rotation (recent_hosts is newest first). Skips guests with no file."""
    order = rotation(roster)
    if not order:
        return None
    start = rotation_position(order, recent_hosts)
    for i in range(len(order)):
        guest = roster_guest(order[(start + i) % len(order)], directory)
        if guest:
            return guest
    return None


def fallback_character(rng: random.Random, used: set[str]) -> dict:
    """A simple made-up guest, only used if no roster guest can be loaded."""
    for _ in range(200):
        name = rng.choice(_STARTS) + rng.choice(_ENDS)
        if _NAME.match(name) and name.lower() not in used:
            break
    else:
        name = f"{rng.choice(_STARTS)}{rng.choice(_ENDS)}{rng.randint(2, 99)}".capitalize()
    concept, emoji = rng.choice(_ARCHETYPES)
    quirk = rng.choice(_QUIRKS)
    guest = {
        "name": name,
        "title": "the Wanderer",
        "emoji": emoji,
        "concept": f"{name} is {concept}.",
        "kind": "original",
        "source": "backup",
    }
    guest["profile"] = "\n".join((
        f"You are {name}, the Wanderer. {guest['concept']}",
        f"Personality: {name} {quirk}. Curious about everyone here, and a little odd.",
        "How you talk: short, lively sentences with a clear personality.",
        _ONE_DAY,
        _NO_POLITICS,
    ))
    return guest


def used_names(guests: list[dict]) -> set[str]:
    """Every name and full name past guests went by, lowercased."""
    names = set()
    for guest in guests:
        for key in ("name", "full_name"):
            if guest.get(key):
                names.add(str(guest[key]).lower())
    return names
