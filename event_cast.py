"""One-day guests: every event gets a character who hosts once and never comes back.

A guest is one of three kinds:
  * original: invented for the day. To stop the AI drifting to the same tropes, each one is
    given a random personality mix to build on: Big Five trait levels (temperament), an
    Enneagram type (what they want and fear) and a Jungian archetype (their role).
  * fictional: a popular character from books, film, TV, games or comics.
  * real: a well-known public figure, played as an affectionate impression.
Politics and religion are off-limits for every kind. When the AI can't produce a usable guest,
a built-in generator mixes a made-up name, an archetype, a quirk and a personality mix.
Nobody is ever reused: not a name, and not the same famous person under another name.
"""
from __future__ import annotations

import random
import re
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

from event_formats import clean_line

ROSTER_PATH = Path(__file__).resolve().parent / "guests" / "roster.toml"
ROSTER_DIR = ROSTER_PATH.parent / "personalities"
KINDS = ("original", "fictional", "real")
DEFAULT_KIND_WEIGHTS = {"original": 60, "fictional": 25, "real": 15}

_NAME = re.compile(r"^[A-Z][A-Za-z'\-]{2,13}$")
_EMOJI = re.compile(r"^[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍]{1,8}$")

# Big Five trait -> (low, middle, high) descriptions.
BIG_FIVE = {
    "openness": ("down-to-earth and set in their ways", "open to new things within reason",
                 "wildly imaginative and easily fascinated"),
    "conscientiousness": ("disorganised and spontaneous", "reasonably reliable",
                          "meticulous, punctual and rule-following"),
    "extraversion": ("quiet and reserved", "sociable in small doses", "loud, outgoing and attention-seeking"),
    "agreeableness": ("blunt, prickly and competitive", "friendly but frank", "endlessly kind and eager to please"),
    "neuroticism": ("unflappably calm", "occasionally rattled", "anxious and easily flustered"),
}
# Enneagram type -> (name, core want, core fear).
ENNEAGRAM = (
    ("Reformer", "wants everything done properly", "fears being wrong or sloppy"),
    ("Helper", "wants to be needed", "fears being unwanted"),
    ("Achiever", "wants to be admired and to win", "fears being a failure"),
    ("Individualist", "wants to be unique and understood", "fears being ordinary"),
    ("Investigator", "wants to understand everything", "fears being clueless or useless"),
    ("Loyalist", "wants safety and someone to trust", "fears being abandoned"),
    ("Enthusiast", "wants fun and new experiences", "fears missing out or being bored"),
    ("Challenger", "wants to be in control", "fears being weak or controlled"),
    ("Peacemaker", "wants harmony and calm", "fears conflict"),
)
JUNG_ARCHETYPES = (
    "Jester", "Sage", "Explorer", "Rebel", "Caregiver", "Creator",
    "Ruler", "Magician", "Lover", "Hero", "Innocent", "Everyperson",
)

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
_NO_POLITICS = ("Never talk about politics or religion. If someone brings them up, change the subject "
                "playfully and in character.")
_ONE_DAY = ("You're a one-day guest in this Discord channel. You arrived this morning, leave at midnight, "
            "and won't be back. Keep replies short and playful.")


def personality_mix(rng: random.Random) -> dict:
    enneagram = rng.choice(ENNEAGRAM)
    return {
        "big_five": {trait: rng.randrange(3) for trait in BIG_FIVE},
        "enneagram": enneagram[0],
        "archetype": rng.choice(JUNG_ARCHETYPES),
    }


def describe_mix(mix: dict) -> str:
    traits = "; ".join(BIG_FIVE[t][level] for t, level in mix["big_five"].items())
    _, want, fear = next(e for e in ENNEAGRAM if e[0] == mix["enneagram"])
    return (f"Temperament: {traits}. Core motivation: {want}, and {fear} (Enneagram {mix['enneagram']}). "
            f"Story role: the {mix['archetype']}.")


def pick_kind(rng: random.Random, weights: dict[str, float] | None = None) -> str:
    weights = weights or DEFAULT_KIND_WEIGHTS
    kinds = [k for k in KINDS if weights.get(k, 0) > 0] or ["original"]
    return rng.choices(kinds, weights=[weights.get(k, 0) or 1 for k in kinds])[0]


def build_profile(c: dict) -> str:
    kind = c.get("kind", "original")
    if kind == "fictional":
        lines = [f"You are {c['full_name']} from {c['source_work']}, visiting a Discord channel as "
                 f"\"{c['name']}\". Stay true to the character: their voice, history and quirks.",
                 c["concept"]]
    elif kind == "real":
        lines = [f"You are doing an affectionate, good-natured impression of {c['full_name']} "
                 f"({c['known_for']}), visiting a Discord channel as \"{c['name']}\". Keep it fun and kind. "
                 "Don't make claims about their private life or put hurtful words in their mouth.",
                 c["concept"]]
    else:
        lines = [f"You are {c['name']}, {c['title']}. {c['concept']}"]
    lines += [f"Personality: {c['personality']}", f"How you talk: {c['voice']}"]
    if c.get("mix"):
        lines.append(describe_mix(c["mix"]))
    if c.get("catchphrase"):
        lines.append(f"Catchphrase (use rarely): {c['catchphrase']}")
    lines.append(_ONE_DAY)
    lines.append(_NO_POLITICS)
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
        "personality": f"{name} {quirk}. Curious about everyone here, and a little odd.",
        "voice": "Short, lively sentences with a clear personality.",
        "catchphrase": "",
        "kind": "original",
        "mix": personality_mix(rng),
        "source": "backup",
    }
    character["profile"] = build_profile(character)
    return character


_KEYS = (
    '"emoji": one emoji for them.\n'
    '"personality": 2-4 sentences on what they want, fear and fuss over today.\n'
    '"voice": 1-2 sentences on how they talk.\n'
    '"catchphrase": a short catchphrase.'
)


def cast_prompt(role: str, used_names: list[str], kind: str = "original", mix: dict | None = None) -> str:
    avoid = (f"Don't use any of these (people, characters or names already used): "
             f"{', '.join(used_names[-120:])}.\n") if used_names else ""
    job = f"Today their job is: {role}\n"
    if kind == "fictional":
        return (
            "Pick a popular, well-known fictional character who will visit a Discord server for one day. "
            "They can come from books, films, TV, cartoons, anime, games or comics. Choose someone people "
            "would love to chat with, and who'd be funny hosting today's game.\n"
            f"{job}"
            "Avoid characters whose whole story is about politics or religion.\n"
            f"{avoid}"
            "Reply with only a JSON object with these keys:\n"
            '"full_name": the character\'s full name.\n'
            '"source_work": where they\'re from, e.g. "the Sherlock Holmes stories".\n'
            '"name": the one word people would call them (first name, surname or nickname), 3-14 letters, no spaces.\n'
            '"title": 2-5 words describing them, like "the Consulting Detective".\n'
            '"concept": one sentence on how they ended up visiting a Discord channel today.\n'
            f"{_KEYS}"
        )
    if kind == "real":
        return (
            "Pick a well-known real public figure, living or historical, who will visit a Discord server for "
            "one day as an affectionate impression. Think entertainers, musicians, athletes, chefs, scientists, "
            "inventors, explorers, artists or internet personalities: someone fun to chat with.\n"
            f"{job}"
            "Never pick politicians, political commentators, activists, royalty known for politics, or religious "
            "figures. Avoid anyone mainly known for controversy.\n"
            f"{avoid}"
            "Reply with only a JSON object with these keys:\n"
            '"full_name": their full name.\n'
            '"known_for": what they\'re famous for, a few words.\n'
            '"name": the one word people would call them (first name, surname or nickname), 3-14 letters, no spaces.\n'
            '"title": 2-5 words describing them, like "the Painter of Happy Trees".\n'
            '"concept": one sentence on how they ended up visiting a Discord channel today.\n'
            f"{_KEYS}"
        )
    brief = f"Build their personality on this: {describe_mix(mix)}\n" if mix else ""
    return (
        "Invent a brand-new, one-of-a-kind character who will visit a Discord server for one day only "
        "and then never return.\n"
        f"{job}"
        f"{brief}"
        "Make them specific, funny and memorable, not generic. Don't base them on an existing character.\n"
        f"{avoid}"
        "Reply with only a JSON object with these keys:\n"
        '"name": a made-up first name, one word, 3-14 letters, no spaces.\n'
        '"title": 2-5 words, like "the Lamplighter" or "Night-Shift Moon Inspector".\n'
        '"concept": one sentence on who they are.\n'
        f"{_KEYS}"
    )


def apply_cast(data: dict, used: set[str], kind: str = "original", mix: dict | None = None) -> dict:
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
        "kind": kind,
        "source": "ai",
    }
    if kind in ("fictional", "real"):
        full_name = clean_line(data.get("full_name"), 60)
        if _taken(full_name, used):
            raise ValueError(f"{full_name!r} has already visited")
        character["full_name"] = full_name
        if kind == "fictional":
            character["source_work"] = clean_line(data.get("source_work"), 80)
        else:
            character["known_for"] = clean_line(data.get("known_for"), 80)
    elif mix:
        character["mix"] = mix
    character["profile"] = build_profile(character)
    return character


def load_roster(path: Path = ROSTER_PATH) -> list[dict]:
    """The preloaded guests from guests/roster.toml, in file order. Empty if there's no file."""
    if not path.exists():
        return []
    with path.open("rb") as f:
        return list(tomllib.load(f).get("guest", []))


def roster_file(entry: dict, directory: Path = ROSTER_DIR) -> Path:
    return directory / f"{entry['name'].lower()}.txt"


def roster_guest(entry: dict, directory: Path = ROSTER_DIR) -> dict | None:
    """A roster entry as a guest, with its personality file as the profile. None if the file is missing."""
    path = roster_file(entry, directory)
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return None
    kind = entry.get("kind", "fictional")
    full_name = entry.get("full_name")
    guest = {
        "name": entry["name"],
        "title": entry.get("title", ""),
        "emoji": entry.get("emoji", ""),
        "concept": entry.get("concept") or f"{full_name or entry['name']} from {entry.get('source', '')}",
        "kind": kind,
        "source": "roster",
        "profile": f"{text}\n\n{_ONE_DAY}\n{_NO_POLITICS}",
    }
    if full_name:
        guest["full_name"] = full_name
    if entry.get("source"):
        guest["source_work"] = entry["source"]
    return guest


def pick_roster_guest(
    roster: list[dict],
    used: set[str],
    recent_sources: set[str],
    rng: random.Random,
    directory: Path = ROSTER_DIR,
) -> dict | None:
    """A random unused roster guest, preferring ones from a story that hasn't come up recently."""
    unused = [e for e in roster
              if e["name"].lower() not in used and str(e.get("full_name", "")).lower() not in used]
    fresh = [e for e in unused if e.get("source") not in recent_sources]
    for pool in (fresh, unused):
        pool = pool[:]
        rng.shuffle(pool)
        for entry in pool:
            guest = roster_guest(entry, directory)
            if guest:
                return guest
    return None


def used_names(guests: list[dict]) -> set[str]:
    """Every name and full name past guests went by, lowercased."""
    names = set()
    for guest in guests:
        for key in ("name", "full_name"):
            if guest.get(key):
                names.add(str(guest[key]).lower())
    return names
