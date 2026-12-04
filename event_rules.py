"""Rule of the day: one silly rule for the whole channel, enforced with reactions."""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from typing import Callable

from event_formats import Event, Format, Incoming, Outcome, Panel, clean_line, season_note, trim_profile

_NOISE = re.compile(r"<(?:@[!&]?|#)\d+>|<a?:\w+:\d+>|https?://\S+")
_EMOJI = re.compile(r"<a?:\w+:\d+>|[\U0001F000-\U0001FAFF☀-➿⬀-⯿]")
_I_WORD = re.compile(r"\bi\b", re.I)
_KEPT_CAP = 20
_BREAK_COST = 2


def _text(content: str) -> str:
    return _NOISE.sub(" ", content).strip()


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    text: str
    emoji: str
    color: int
    # (text without mentions/links/custom emoji, raw content, same author as previous message) -> kept?
    # Returns None when the message can't be judged (e.g. nothing but a link).
    check: Callable[[str, str, bool], bool | None]


def _needs_text(fn: Callable[[str], bool]) -> Callable[[str, str, bool], bool | None]:
    return lambda text, raw, repeat: fn(text) if text else None


def _letters(text: str) -> list[str]:
    return [c for c in text if c.isalpha()]


RULES: tuple[Rule, ...] = (
    Rule("lava", "The floor is lava", "Nobody may post twice in a row.", "🌋", 0xE8590C,
         lambda text, raw, repeat: not repeat),
    Rule("questions", "Everything is a question", "Every message must end with a question mark.", "❓", 0x7048E8,
         _needs_text(lambda t: t.rstrip().endswith("?"))),
    Rule("no_e", "The letter E is cursed", "No message may contain the letter E.", "🚫", 0xC92A2A,
         _needs_text(lambda t: "e" not in t.lower())),
    Rule("tiny", "Brevity", "Five words or fewer.", "🤐", 0x495057,
         _needs_text(lambda t: len(t.split()) <= 5)),
    Rule("emoji", "Feelings only", "Every message must include an emoji.", "😶", 0xF59F00,
         lambda text, raw, repeat: bool(_EMOJI.search(raw)) if raw.strip() else None),
    Rule("whisper", "Library hours", "No capital letters.", "🤫", 0x1971C2,
         _needs_text(lambda t: not any(c.isupper() for c in t))),
    Rule("shout", "Everyone's hearing aids broke", "ALL CAPS ONLY.", "📢", 0xF03E3E,
         _needs_text(lambda t: all(c.isupper() for c in _letters(t)))),
    Rule("no_i", "Nobody is the main character", 'Nobody may say "I".', "🙊", 0x2B8A3E,
         _needs_text(lambda t: not _I_WORD.search(t))),
)
RULES_BY_ID = {r.id: r for r in RULES}

_DECREES = (
    "{host} has decreed:",
    "By order of {host}:",
    "{host} slams a gavel on the table:",
    "{host} has nailed a notice to the door:",
    "{host} clears their throat. Today's law:",
)
_RECENT_RULES_AVOIDED = 5


class RuleOfTheDay(Format):
    name = "rule_of_the_day"
    label = "Rule of the day"

    def keep_panel_visible(self, ev: Event) -> bool:
        return False

    def engagement(self, ev: Event) -> int:
        return len(ev.state.get("players", {}))

    def debug(self, ev: Event) -> str:
        rule = RULES_BY_ID[ev.script["rule"]]
        return (f"{rule.emoji} Rule `{rule.id}`: {rule.text}\n"
                f"{len(ev.state['players'])} player(s), {ev.state['kept']} kept, {ev.state['broke']} broke.")

    def make_script(self, host: str, rng: random.Random, recent_scripts: list[dict], prep: dict | None = None) -> dict:
        recent = {s.get("rule") for s in recent_scripts[:_RECENT_RULES_AVOIDED]}
        choices = [r for r in RULES if r.id not in recent] or list(RULES)
        rule = rng.choice(choices)
        return {"rule": rule.id, "decree": rng.choice(_DECREES).format(host=host)}

    def ai_prompt(self, host: str, profile: str, script: dict, recent_scripts: list[dict]) -> str:
        rule = RULES_BY_ID[script["rule"]]
        return (
            f"{host} is announcing today's rule in a Discord channel. Everyone must follow it all day.\n"
            f"The rule: {rule.text}\n{season_note(script)}\n"
            f"Character profile (for voice only):\n{trim_profile(profile)}\n\n"
            f"Write {host}'s announcement: one or two short sentences, fully in {host}'s voice, "
            "that make the rule clear and fun. The announcement must obey the rule itself. "
            "No name label, no quotes.\n"
            'Reply with only JSON: {"speech": "..."}'
        )

    def apply_ai(self, script: dict, data: dict) -> dict:
        speech = clean_line(data.get("speech"), 280)
        if RULES_BY_ID[script["rule"]].check(_text(speech), speech, False) is False:
            raise ValueError("announcement breaks its own rule")
        return {**script, "speech": speech}

    def initial_state(self, script: dict, now: float) -> dict:
        return {"players": {}, "last_author": None, "kept": 0, "broke": 0}

    def character_context(self, ev: Event, character: str) -> str:
        rule = RULES_BY_ID[ev.script["rule"]]
        who = "You set it" if character == ev.host else f"{ev.host} set it"
        return (
            f"TODAY IN THIS CHANNEL: the rule of the day is \"{rule.text}\" {who}. "
            "Follow it yourself in your reply."
        )

    def on_message(self, ev: Event, msg: Incoming) -> Outcome:
        rule = RULES_BY_ID[ev.script["rule"]]
        state = ev.state
        repeat = state.get("last_author") == msg.author_id
        state["last_author"] = msg.author_id
        kept = rule.check(_text(msg.content), msg.content, repeat)
        if kept is None:
            return Outcome(changed=True)
        player = state["players"].setdefault(str(msg.author_id), {"name": msg.author_name, "kept": 0, "broke": 0})
        player["name"] = msg.author_name
        if kept:
            player["kept"] += 1
            state["kept"] += 1
            return Outcome(changed=True)
        player["broke"] += 1
        state["broke"] += 1
        return Outcome(changed=True, react=rule.emoji)

    def panel(self, ev: Event) -> Panel:
        rule = RULES_BY_ID[ev.script["rule"]]
        players = ev.state["players"].values()
        fields = []
        keepers = sorted((p for p in players if _score(p) > 0), key=_score, reverse=True)[:5]
        if keepers:
            fields.append(("Keeping the law", "\n".join(f"**{p['name']}** · {_score(p)}" for p in keepers)))
        fallen = sorted((p for p in players if p["broke"]), key=lambda p: p["broke"], reverse=True)[:3]
        if fallen:
            fields.append((f"{rule.emoji} Fallen", "\n".join(f"**{p['name']}** · {p['broke']}" for p in fallen)))
        speech = ev.script.get("speech")
        description = (
            f"{ev.script['decree']}\n> **{rule.text}**\n\n"
            + (f"**{ev.host}:** {speech}\n\n" if speech else "")
            + f"Break it and you get a {rule.emoji}."
        )
        return Panel(f"{rule.emoji} Rule of the day: {rule.title}", description, rule.color, tuple(fields))

    def recap(self, ev: Event) -> str:
        rule = RULES_BY_ID[ev.script["rule"]]
        players = list(ev.state["players"].values())
        if not players:
            return f"🌙 **{rule.title}** is over. Nobody played. {ev.host} is unimpressed."
        lines = [
            f"🌙 **{rule.title}** is over. "
            f"{ev.state['kept']} messages kept the rule, {ev.state['broke']} broke it."
        ]
        best = max(players, key=_score)
        if _score(best) > 0:
            lines.append(f"🏆 Most law-abiding: **{best['name']}** ({_score(best)})")
        worst = max(players, key=lambda p: p["broke"])
        if worst["broke"]:
            lines.append(f"{rule.emoji} Most fallen: **{worst['name']}** ({worst['broke']})")
        return "\n".join(lines)


def _score(player: dict) -> int:
    return min(player["kept"], _KEPT_CAP) - _BREAK_COST * player["broke"]
