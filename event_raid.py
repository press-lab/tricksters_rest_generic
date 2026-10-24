"""Raid boss: a monster with an HP bar that the whole channel fights.

Everyone presses Attack (with a short cooldown). Saying the boss's weakness in chat is a
critical hit, once per person; clues about it come out every three hours. If nobody
fights for an hour, it heals. It escapes at midnight if it's still standing.
"""
from __future__ import annotations

import random
import re
from datetime import datetime

from event_formats import (
    Button, ButtonResult, Event, Format, Incoming, Outcome, Panel, Press,
    clean_line, clean_list, due_count, trim_profile,
)

MAX_HP = 500
HIT_MIN, HIT_MAX = 8, 20
ATTACK_COOLDOWN_SECONDS = 30
WEAKNESS_DAMAGE = 60
CLUE_INTERVAL_SECONDS = 3 * 3600
REGEN_AFTER_SECONDS = 3600
REGEN_AMOUNT = MAX_HP // 20
BAR_LENGTH = 16
CRIT = "💥"
COLOR = 0xC92A2A
_NOISE = re.compile(r"<(?:@[!&]?|#)\d+>|<a?:\w+:\d+>|https?://\S+")
_WORD_OK = re.compile(r"^[a-z][a-z'\- ]{2,24}$")
_EMOJI = re.compile(r"^[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍]{1,8}$")

FALLBACK_BOSSES: tuple[dict, ...] = (
    {"boss": "The Soggy Golem", "emoji": "🗿", "description": "A mountain of wet clay that squelches when it walks.",
     "weakness": "sunshine", "weakness_words": ["sun", "sunshine", "sunny", "sunlight", "heat", "dry"],
     "clues": ["It keeps glancing nervously at the window.", "It hisses and steams near anything warm."],
     "taunts": ["SQUELCH.", "The golem drips menacingly.", "It flings a handful of mud at the chat."]},
    {"boss": "Lord Fluffington", "emoji": "🐑", "description": "An enormous, smug sheep with a crown.",
     "weakness": "scissors", "weakness_words": ["scissors", "shears", "haircut", "trim", "shave", "clippers"],
     "clues": ["It refuses to go near the barber's.", "It clutches its wool whenever someone mentions a haircut."],
     "taunts": ["BAAAAH.", "Lord Fluffington adjusts his crown.", "The wool grows thicker."]},
    {"boss": "The Byte Wraith", "emoji": "👾", "description": "A flickering ghost made of corrupted pixels.",
     "weakness": "turning it off and on again", "weakness_words": ["reboot", "restart", "unplug", "reset", "update"],
     "clues": ["It's terrified of the power button.", "Every time someone says 'have you tried...' it flickers."],
     "taunts": ["ERROR 404: MERCY NOT FOUND.", "The wraith buffers ominously.", "It deletes a random emoji."]},
    {"boss": "Grandmother Kraken", "emoji": "🐙", "description": "A gigantic octopus knitting eight scarves at once.",
     "weakness": "a phone call", "weakness_words": ["phone", "phonecall", "postcard", "letter", "grandkids", "visit"],
     "clues": ["It keeps checking a seashell like it's waiting for news.", "It looks lonely between attacks."],
     "taunts": ["She knits faster.", "Grandmother Kraken asks if you're eating enough.", "A tentacle pats your head."]},
    {"boss": "The Toaster Tyrant", "emoji": "🍞", "description": "A chrome toaster on tank treads, glowing red.",
     "weakness": "water", "weakness_words": ["water", "bath", "splash", "rain", "pool", "bucket", "swim"],
     "clues": ["It avoids the sink at all costs.", "It sparks and panics when someone mentions the bathtub."],
     "taunts": ["POP.", "The tyrant ejects two flaming slices.", "It smells faintly of burnt crust."]},
)
FALLBACK_LINES = {
    "speech": "Brace yourselves. Something big is coming through, and it's in a mood.",
    "victory": "It's down! The channel is safe. For now.",
    "escape": "It slinks off into the night, wounded but alive.",
}


def weakness_pattern(words: list[str], loose: bool = False) -> re.Pattern:
    """loose=True also catches longer words built on a weakness word, for checking clues."""
    alternatives = sorted({re.escape(w.lower()) for w in words}, key=len, reverse=True)
    suffix = r"\w*" if loose else r"(?:s|es|d|ed|ing)?\b"
    return re.compile(r"\b(?:" + "|".join(alternatives) + r")" + suffix, re.I)


def hp_bar(hp: int, max_hp: int) -> str:
    filled = round(BAR_LENGTH * max(hp, 0) / max_hp)
    return "▰" * filled + "▱" * (BAR_LENGTH - filled)


class RaidBoss(Format):
    name = "raid_boss"
    label = "Raid boss"

    def make_script(self, host: str, rng: random.Random, recent_scripts: list[dict], prep: dict | None = None) -> dict:
        recent = {s.get("boss") for s in recent_scripts[:5]}
        boss = rng.choice([b for b in FALLBACK_BOSSES if b["boss"] not in recent] or list(FALLBACK_BOSSES))
        return {**FALLBACK_LINES, **boss}

    def ai_prompt(self, host: str, profile: str, script: dict, recent_scripts: list[dict]) -> str:
        recent = [s["boss"] for s in recent_scripts[:5] if s.get("boss")]
        avoid = f"Don't reuse these recent bosses: {', '.join(recent)}.\n" if recent else ""
        return (
            f"You're writing today's raid boss for a Discord channel game. {host} is the narrator who warns "
            "everyone it's coming. Players press Attack to drain its HP, and get a critical hit by saying its "
            "secret weakness in chat.\n\n"
            f"{host}'s profile (for {host}'s voice only):\n{trim_profile(profile)}\n\n"
            "Make the boss funny and specific, not generic fantasy. Its weakness should be something people "
            f"could plausibly say in casual chat.\n{avoid}"
            "Reply with only a JSON object with these keys:\n"
            '"boss": its name, under 40 characters.\n'
            '"emoji": one emoji for it.\n'
            '"description": one sentence describing it.\n'
            '"weakness": what it is weak to, 1-4 words.\n'
            '"weakness_words": 5-10 lowercase single words that count as saying the weakness. Avoid common words.\n'
            '"clues": 3 hints about the weakness, vague to obvious, never using the weakness or any weakness word.\n'
            '"taunts": 3 short things the boss does or says during the day.\n'
            f'"speech": what {host} says warning everyone, 1-2 sentences in {host}\'s voice.\n'
            f'"victory": what {host} says when it\'s defeated, 1 sentence.\n'
            f'"escape": what {host} says if it survives until midnight, 1 sentence.'
        )

    def apply_ai(self, script: dict, data: dict) -> dict:
        words = [w.lower() for w in clean_list(data.get("weakness_words"), 24, 3, 12) if _WORD_OK.match(w.lower())]
        if len(words) < 3:
            raise ValueError("not enough usable weakness words")
        pattern = weakness_pattern(words, loose=True)
        clues = [c for c in clean_list(data.get("clues"), 200, 2, 5) if not pattern.search(c)]
        if len(clues) < 2:
            raise ValueError("clues give away the weakness")
        emoji = data.get("emoji")
        return {
            "boss": clean_line(data.get("boss"), 40),
            "emoji": emoji.strip() if isinstance(emoji, str) and _EMOJI.match(emoji.strip()) else script["emoji"],
            "description": clean_line(data.get("description"), 200),
            "weakness": clean_line(data.get("weakness"), 40),
            "weakness_words": words,
            "clues": clues[:2],
            "taunts": clean_list(data.get("taunts"), 150, 2, 3),
            "speech": clean_line(data.get("speech"), 300),
            "victory": clean_line(data.get("victory"), 300),
            "escape": clean_line(data.get("escape"), 300),
        }

    def initial_state(self, script: dict, now: float) -> dict:
        return {"started": now, "hp": MAX_HP, "damage": {}, "last_hit": {}, "crits": [], "clues_shown": 0,
                "last_damage_at": now, "last_regen_at": now, "defeated_by": None}

    def engagement(self, ev: Event) -> int:
        return len(ev.state.get("damage", {}))

    def opening(self, ev: Event) -> str:
        return ev.script["speech"]

    def buttons(self, ev: Event) -> tuple[Button, ...]:
        if ev.state["hp"] <= 0:
            return ()
        return (Button("attack", "Attack", "⚔️", "danger"),)

    def _hit(self, ev: Event, uid: str, name: str, amount: int, at: float) -> Outcome | None:
        state, script = ev.state, ev.script
        entry = state["damage"].setdefault(uid, {"name": name, "dmg": 0})
        entry["name"] = name
        entry["dmg"] += amount
        state["hp"] = max(0, state["hp"] - amount)
        state["last_damage_at"] = at
        if state["hp"] == 0:
            state["defeated_by"] = name
            mvp = max(state["damage"].values(), key=lambda d: d["dmg"])
            return Outcome(changed=True, say=(
                f"{script['victory']} *({name} landed the final blow. MVP: {mvp['name']}, {mvp['dmg']} damage.)*"
            ))
        return None

    def on_button(self, ev: Event, press: Press, rng: random.Random) -> ButtonResult:
        state = ev.state
        if press.action != "attack" or state["hp"] <= 0:
            return ButtonResult(private="It's already down.")
        uid = str(press.user_id)
        wait = ATTACK_COOLDOWN_SECONDS - (press.at - state["last_hit"].get(uid, 0))
        if wait > 0:
            return ButtonResult(private=f"Catch your breath. You can swing again in {int(wait) + 1}s.")
        state["last_hit"][uid] = press.at
        amount = rng.randint(HIT_MIN, HIT_MAX)
        finished = self._hit(ev, uid, press.user_name, amount, press.at)
        return ButtonResult(finished or Outcome(changed=True), private=f"⚔️ You hit for **{amount}**!")

    def on_message(self, ev: Event, msg: Incoming) -> Outcome:
        state, script = ev.state, ev.script
        uid = str(msg.author_id)
        if state["hp"] <= 0 or uid in state["crits"]:
            return Outcome()
        if not weakness_pattern(script["weakness_words"]).search(_NOISE.sub(" ", msg.content)):
            return Outcome()
        first = not state["crits"]
        state["crits"].append(uid)
        finished = self._hit(ev, uid, msg.author_name, WEAKNESS_DAMAGE, msg.at)
        if finished:
            return Outcome(changed=True, react=CRIT, say=finished.say)
        if first:
            return Outcome(changed=True, react=CRIT, announce=(
                f"{CRIT} **{msg.author_name}** found {script['boss']}'s weakness! Critical hit for {WEAKNESS_DAMAGE}. "
                "Everyone gets one."
            ))
        return Outcome(changed=True, react=CRIT)

    def on_tick(self, ev: Event, now: datetime) -> Outcome:
        state, script = ev.state, ev.script
        if state["hp"] <= 0:
            return Outcome()
        ts = now.timestamp()
        changed = False
        if (ts - state["last_damage_at"] >= REGEN_AFTER_SECONDS
                and ts - state["last_regen_at"] >= REGEN_AFTER_SECONDS and state["hp"] < MAX_HP):
            state["hp"] = min(MAX_HP, state["hp"] + REGEN_AMOUNT)
            state["last_regen_at"] = ts
            changed = True
        clues = script["clues"]
        if state["clues_shown"] < due_count(state["started"], now, CLUE_INTERVAL_SECONDS, len(clues)):
            state["clues_shown"] += 1
            taunt = script["taunts"][(state["clues_shown"] - 1) % len(script["taunts"])]
            return Outcome(changed=True, announce=(
                f"{script['emoji']} *{taunt}*\n🔍 **Weakness clue {state['clues_shown']}/{len(clues)}:** "
                f"{clues[state['clues_shown'] - 1]}"
            ))
        return Outcome(changed=changed)

    def character_context(self, ev: Event, character: str) -> str:
        script, state = ev.script, ev.state
        status = "has been defeated" if state["hp"] <= 0 else f"is attacking ({state['hp']}/{MAX_HP} HP left)"
        return (f"TODAY IN THIS CHANNEL: a raid boss, {script['boss']} ({script['description']}), {status}. "
                "Don't reveal its weakness.")

    def panel(self, ev: Event) -> Panel:
        state, script = ev.state, ev.script
        if state["hp"] <= 0:
            top = f"🏆 **Defeated!** Final blow by **{state['defeated_by']}**."
        else:
            top = (f"*{script['description']}*\n\n`{hp_bar(state['hp'], MAX_HP)}` **{state['hp']}/{MAX_HP} HP**\n"
                   f"Press **Attack** to fight. It has a weakness: say it in chat for a {CRIT} critical hit.")
        fields = []
        shown = script["clues"][: state["clues_shown"]]
        fields.append(("🔍 Weakness clues",
                       "\n".join(f"{i}. {c}" for i, c in enumerate(shown, 1)) or "None yet. One every three hours."))
        top_dmg = sorted(state["damage"].values(), key=lambda d: d["dmg"], reverse=True)[:5]
        if top_dmg:
            fields.append(("⚔️ Top damage", "\n".join(f"**{d['name']}** · {d['dmg']}" for d in top_dmg)))
        return Panel(f"{script['emoji']} Raid boss: {script['boss']}", top, COLOR, tuple(fields))

    def status_line(self, ev: Event) -> str:
        if ev.state["hp"] <= 0:
            return f"🏆 {ev.script['boss']} has been defeated"
        return f"{ev.script['emoji']} {ev.script['boss']}: {ev.state['hp']}/{MAX_HP} HP"

    def nickname(self, ev: Event) -> str:
        return f"⚔️ {ev.host}"

    def recap(self, ev: Event) -> str:
        state, script = ev.state, ev.script
        if state["hp"] <= 0:
            mvp = max(state["damage"].values(), key=lambda d: d["dmg"])
            return (f"🌙 **{script['boss']}** was defeated. Final blow: **{state['defeated_by']}**. "
                    f"MVP: **{mvp['name']}** ({mvp['dmg']} damage). {len(state['damage'])} fighters.")
        return (f"🌙 **{script['boss']}** escaped with {state['hp']} HP left. \"{script['escape']}\" "
                f"Its weakness was **{script['weakness']}**.")
