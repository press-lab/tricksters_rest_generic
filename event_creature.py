"""The creature: a channel pet that lives across days, alongside whatever event is running.

Each morning it wants one thing (good mornings, food, a song...). Meet it and it's happy
and grows; fed days add up through egg, hatchling, critter, whelp and dragon. Miss it and
it sulks and the streak resets. All state is a plain dict so it can be stored as JSON.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass

from event_formats import Incoming, Outcome

NAMES = ("Pip", "Mochi", "Biscuit", "Nugget", "Pebble", "Waffles", "Sprout", "Gizmo", "Tofu", "Bean")
STAGES = ((0, "🥚", "Egg"), (1, "🐣", "Hatchling"), (4, "🦎", "Critter"), (9, "🐲", "Whelp"), (16, "🐉", "Dragon"))

_GOOD_MORNING = re.compile(r"\b(good\s*morning|g'?m|mornin[g']?)\b", re.I)
_FOOD = re.compile(
    r"\b(food|snack|treat|cookie|apple|bread|cheese|fish|berr(?:y|ies)|carrot|pizza|soup|cake|banana|noodles?)\b", re.I
)
_PETS = re.compile(r"\b(pets?|pats?|scritch(?:es)?|scratch(?:es)?|boops?|hugs?)\b", re.I)
_NICE = re.compile(r"\b(good|cute|sweet|love|best|adorable|precious|lovely)\b", re.I)
_SONG = re.compile(r"🎵|🎶|🎤|\bla\s*la\b|\bsing(?:s|ing)?\b", re.I)


@dataclass(frozen=True)
class Need:
    id: str
    goal: int
    deadline_hour: int
    distinct: bool
    needs_name: bool
    pattern: re.Pattern | None
    text: str  # {name}, {goal} are filled in

    def describe(self, name: str) -> str:
        when = " before noon" if self.deadline_hour == 12 else ""
        return self.text.format(name=name, goal=self.goal) + when


NEEDS: tuple[Need, ...] = (
    Need("morning", 3, 12, True, False, _GOOD_MORNING, "wants {goal} different people to say good morning"),
    Need("fed", 1, 12, False, True, _FOOD, "is hungry: mention a food with **{name}**'s name"),
    Need("song", 1, 24, False, True, _SONG, "wants a song: sing to **{name}** (🎵 counts)"),
    Need("pets", 3, 24, True, True, _PETS, "wants pets from {goal} people: *pets {name}*"),
    Need("chatty", 25, 24, False, False, None, "is lonely and wants {goal} messages in the channel"),
    Need("compliment", 2, 24, True, True, _NICE, "wants {goal} people to say something nice to **{name}**"),
)
NEEDS_BY_ID = {n.id: n for n in NEEDS}


def hatch(rng: random.Random) -> dict:
    return {"name": rng.choice(NAMES), "fed_days": 0, "streak": 0, "best_streak": 0, "misses": 0,
            "mood": "sleepy", "today": None}


def stage(state: dict) -> tuple[str, str]:
    current = STAGES[0]
    for threshold, emoji, label in STAGES:
        if state["fed_days"] >= threshold:
            current = (threshold, emoji, label)
    return current[1], current[2]


def new_day(state: dict, day: str, rng: random.Random) -> None:
    today = state.get("today")
    if today and today["day"] == day:
        return
    yesterday = today["need"] if today else None
    need = rng.choice([n for n in NEEDS if n.id != yesterday])
    state["today"] = {"day": day, "need": need.id, "progress": 0, "helpers": {}, "done": False, "settled": False}
    if state["mood"] != "sulking":
        state["mood"] = "waiting"


def on_message(state: dict, msg: Incoming, local_hour: int) -> Outcome:
    today = state.get("today")
    if not today or today["done"]:
        return Outcome()
    need = NEEDS_BY_ID[today["need"]]
    if local_hour >= need.deadline_hour:
        return Outcome()
    if need.pattern is not None and not need.pattern.search(msg.content):
        return Outcome()
    if need.needs_name and not re.search(rf"\b{re.escape(state['name'])}\b", msg.content, re.I):
        return Outcome()
    uid = str(msg.author_id)
    if need.distinct and uid in today["helpers"]:
        return Outcome()
    today["helpers"][uid] = msg.author_name
    today["progress"] += 1
    if today["progress"] < need.goal:
        return Outcome(changed=True)
    today["done"] = True
    state["mood"] = "happy"
    emoji, _ = stage(state)
    today["thanked"] = msg.author_name
    return Outcome(changed=True, react=emoji, bump=True)


def end_day(state: dict) -> str | None:
    today = state.get("today")
    if not today or today["settled"]:
        return None
    today["settled"] = True
    name = state["name"]
    if not today["done"]:
        state["streak"] = 0
        state["misses"] += 1
        state["mood"] = "sulking"
        emoji, _ = stage(state)
        return f"{emoji} **{name}** didn't get what they needed today and is sulking. Streak reset."
    before = stage(state)
    state["fed_days"] += 1
    state["streak"] += 1
    state["best_streak"] = max(state["best_streak"], state["streak"])
    state["mood"] = "content"
    after = stage(state)
    if after != before:
        return f"✨ **{name}** evolved into a **{after[1]}** {after[0]}! Streak: {state['streak']} days."
    return f"{after[0]} **{name}** had a good day. Streak: {state['streak']} days."


def panel_field(state: dict) -> tuple[str, str]:
    emoji, label = stage(state)
    today = state.get("today")
    title = f"{emoji} {state['name']} the {label}"
    lines = [f"Mood: {state['mood']} · 🔥 streak {state['streak']}"]
    if today:
        need = NEEDS_BY_ID[today["need"]]
        if today["done"]:
            thanks = f" Thanks, {today['thanked']}!" if today.get("thanked") else ""
            lines.append(f"Today's need is met. 💚{thanks}")
        else:
            lines.append(f"{state['name']} {need.describe(state['name'])}: {today['progress']}/{need.goal}")
    return title, "\n".join(lines)
