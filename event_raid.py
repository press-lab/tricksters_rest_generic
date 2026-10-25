"""Raid boss: a monster with an HP bar that the whole channel fights together.

How a fight plays:
  * Swings: everyone has 3, refilling one every 10 minutes, so nobody can spam.
  * Rolls: each swing can miss, hit or crit.
  * Counterattacks: every few swings the boss winds up a named attack. Players press
    Defend before the countdown ends; enough defenders block it (and stagger the boss),
    otherwise the most recent attackers are knocked out for a while.
  * Revive: anyone can spend a swing to bring back a knocked-out player.
  * Enrage: at half HP it gets angrier: counterattacks come sooner and hit harder.
  * Weakness: saying it in chat is a big crit, once per person; clues appear on the panel.
  * If nobody fights for an hour it heals a little. It escapes at midnight if alive.

Chat stays quiet: only the opening line, the enrage line and the victory go to chat.
Everything else (log, clues, countdowns) lives on the panel, which jumps to the bottom
when a counterattack starts.
"""
from __future__ import annotations

import random
import re
from datetime import datetime

from event_formats import (
    Button, ButtonResult, Event, Format, Incoming, Outcome, Panel, Press,
    clean_line, clean_list, due_count, trim_profile,
)

MAX_HP = 600
HIT_MIN, HIT_MAX = 10, 20
MISS_CHANCE, ENRAGED_MISS_CHANCE = 0.15, 0.22
CRIT_CHANCE = 0.15
MAX_SWINGS = 3
SWING_REFILL_SECONDS = 10 * 60
WINDUP_EVERY, ENRAGED_WINDUP_EVERY = 6, 4
WINDUP_SECONDS = 90
KO_SECONDS, ENRAGED_KO_SECONDS, QUIET_KO_SECONDS = 20 * 60, 30 * 60, 10 * 60
RECENT_SECONDS = 15 * 60
STAGGER_DAMAGE = 30
WEAKNESS_DAMAGE = 60
CLUE_INTERVAL_SECONDS = 3 * 3600
REGEN_AFTER_SECONDS = 3600
REGEN_AMOUNT = MAX_HP // 20
LOG_LINES = 5
BAR_LENGTH = 16
CRIT = "💥"
COLOR, ENRAGED_COLOR = 0xC92A2A, 0x862E9C
_NOISE = re.compile(r"<(?:@[!&]?|#)\d+>|<a?:\w+:\d+>|https?://\S+")
_WORD_OK = re.compile(r"^[a-z][a-z'\- ]{2,24}$")
_EMOJI = re.compile(r"^[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍]{1,8}$")

FALLBACK_BOSSES: tuple[dict, ...] = (
    {"boss": "The Soggy Golem", "emoji": "🗿", "description": "A mountain of wet clay that squelches when it walks.",
     "weakness": "sunshine", "weakness_words": ["sun", "sunshine", "sunny", "sunlight", "heatwave"],
     "clues": ["It keeps glancing nervously at the window.", "It hisses and steams near anything warm."],
     "taunts": ["SQUELCH.", "The golem drips menacingly.", "It flings a handful of mud at the chat."],
     "attacks": ["MUD SLAM", "SQUELCH WAVE", "CLAY HUG"]},
    {"boss": "Lord Fluffington", "emoji": "🐑", "description": "An enormous, smug sheep with a crown.",
     "weakness": "scissors", "weakness_words": ["scissors", "shears", "haircut", "shave", "clippers"],
     "clues": ["It refuses to go near the barber's.", "It clutches its wool whenever someone mentions a trim."],
     "taunts": ["BAAAAH.", "Lord Fluffington adjusts his crown.", "The wool grows thicker."],
     "attacks": ["ROYAL HEADBUTT", "WOOL AVALANCHE", "SMUG STARE"]},
    {"boss": "The Byte Wraith", "emoji": "👾", "description": "A flickering ghost made of corrupted pixels.",
     "weakness": "turning it off and on again", "weakness_words": ["reboot", "restart", "unplug", "reset"],
     "clues": ["It's terrified of the power button.", "Every time someone says 'have you tried...' it flickers."],
     "taunts": ["ERROR 404: MERCY NOT FOUND.", "The wraith buffers ominously.", "It deletes a random emoji."],
     "attacks": ["BLUE SCREEN", "LAG SPIKE", "POP-UP STORM"]},
    {"boss": "Grandmother Kraken", "emoji": "🐙", "description": "A gigantic octopus knitting eight scarves at once.",
     "weakness": "a phone call", "weakness_words": ["phone", "phonecall", "postcard", "grandkids"],
     "clues": ["It keeps checking a seashell like it's waiting for news.", "It looks lonely between attacks."],
     "taunts": ["She knits faster.", "Grandmother Kraken asks if you're eating enough.", "A tentacle pats your head."],
     "attacks": ["EIGHT-ARM HUG", "SCARF LASSO", "GUILT TRIP"]},
    {"boss": "The Toaster Tyrant", "emoji": "🍞", "description": "A chrome toaster on tank treads, glowing red.",
     "weakness": "water", "weakness_words": ["water", "bath", "splash", "bucket", "swim", "pool"],
     "clues": ["It avoids the sink at all costs.", "It sparks and panics when someone mentions the bathtub."],
     "taunts": ["POP.", "The tyrant ejects two flaming slices.", "It smells faintly of burnt crust."],
     "attacks": ["CRUMB BARRAGE", "FLAMING BAGEL", "SPRING-LOADED SLAM"]},
)
FALLBACK_LINES = {
    "speech": "Brace yourselves. Something big is coming through, and it's in a mood.",
    "enrage": "Oh no. Now it's angry.",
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


def _ts(seconds: float) -> str:
    return f"<t:{int(seconds)}:R>"


class RaidBoss(Format):
    name = "raid_boss"
    label = "Raid boss"
    host_role = "warn everyone that a ridiculous monster is attacking and rally them to fight it"

    # --- script -----------------------------------------------------------

    def make_script(self, host: str, rng: random.Random, recent_scripts: list[dict], prep: dict | None = None) -> dict:
        recent = {s.get("boss") for s in recent_scripts[:5]}
        boss = rng.choice([b for b in FALLBACK_BOSSES if b["boss"] not in recent] or list(FALLBACK_BOSSES))
        return {**FALLBACK_LINES, **boss}

    def ai_prompt(self, host: str, profile: str, script: dict, recent_scripts: list[dict]) -> str:
        recent = [s["boss"] for s in recent_scripts[:5] if s.get("boss")]
        avoid = f"Don't reuse these recent bosses: {', '.join(recent)}.\n" if recent else ""
        return (
            f"You're writing today's raid boss for a Discord channel game. {host} is the narrator who warns "
            "everyone it's coming. Players press Attack to drain its HP, press Defend to block its "
            "counterattacks, and get a critical hit by saying its secret weakness in chat.\n\n"
            f"{host}'s profile (for {host}'s voice only):\n{trim_profile(profile)}\n\n"
            "Make the boss funny and specific, not generic fantasy. Its weakness should be something people "
            f"could plausibly say in casual chat.\n{avoid}"
            "Reply with only a JSON object with these keys:\n"
            '"boss": its name, under 40 characters.\n'
            '"emoji": one emoji for it.\n'
            '"description": one sentence describing it.\n'
            '"weakness": what it is weak to, 1-4 words.\n'
            '"weakness_words": 5-10 lowercase single words that count as saying the weakness. Avoid common words.\n'
            '"clues": 4 hints about the weakness, vague to obvious, never using the weakness, any weakness word, or any word containing one.\n'
            '"taunts": 3 short things the boss does or says during the fight.\n'
            '"attacks": 3 names of its counterattacks, ALL CAPS, under 25 characters each.\n'
            f'"speech": what {host} says warning everyone, 1-2 sentences in {host}\'s voice.\n'
            f'"enrage": what {host} says when it gets angry at half health, 1 sentence.\n'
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
            "attacks": [a.upper() for a in clean_list(data.get("attacks"), 25, 2, 3)],
            "speech": clean_line(data.get("speech"), 300),
            "enrage": clean_line(data.get("enrage"), 200),
            "victory": clean_line(data.get("victory"), 300),
            "escape": clean_line(data.get("escape"), 300),
        }

    def initial_state(self, script: dict, now: float) -> dict:
        return {
            "started": now, "hp": MAX_HP, "players": {}, "crits": [], "clues_shown": 0,
            "last_damage_at": now, "last_regen_at": now, "defeated_by": None, "enraged": False,
            "since_windup": 0, "windups": 0, "windup": None, "log": [], "last_seen": now,
        }

    def engagement(self, ev: Event) -> int:
        return len(ev.state.get("players", {}))

    def opening(self, ev: Event) -> str:
        return ev.script["speech"]

    # --- helpers ----------------------------------------------------------

    def _player(self, state: dict, uid: str, name: str, now: float) -> dict:
        p = state["players"].setdefault(uid, {
            "name": name, "dmg": 0, "swings": MAX_SWINGS, "refill_at": now, "ko_until": 0,
            "last_attack": 0, "hits": 0, "misses": 0, "crits": 0, "blocks": 0, "revives": 0, "kos": 0,
        })
        p["name"] = name
        if p["swings"] >= MAX_SWINGS:
            p["refill_at"] = now
        else:
            gained = int((now - p["refill_at"]) // SWING_REFILL_SECONDS)
            if gained:
                p["swings"] = min(MAX_SWINGS, p["swings"] + gained)
                p["refill_at"] = now if p["swings"] >= MAX_SWINGS else p["refill_at"] + gained * SWING_REFILL_SECONDS
        return p

    def _log(self, state: dict, line: str) -> None:
        state["log"] = (state["log"] + [line])[-LOG_LINES:]

    def _recent_attackers(self, state: dict, now: float) -> list[str]:
        recent = [(p["last_attack"], uid) for uid, p in state["players"].items()
                  if now - p["last_attack"] <= RECENT_SECONDS and p["ko_until"] <= now]
        return [uid for _, uid in sorted(recent, reverse=True)]

    def _damage(self, ev: Event, uid: str, amount: int, now: float) -> Outcome | None:
        """Apply damage; returns the chat outcome for enrage or defeat, if this caused one."""
        state, script = ev.state, ev.script
        state["players"][uid]["dmg"] += amount
        state["hp"] = max(0, state["hp"] - amount)
        state["last_damage_at"] = now
        if state["hp"] == 0:
            name = state["players"][uid]["name"]
            state["defeated_by"] = name
            state["windup"] = None
            mvp = max(state["players"].values(), key=lambda d: d["dmg"])
            self._log(state, f"🏆 **{name}** landed the final blow!")
            return Outcome(changed=True, say=(
                f"{script['victory']} *({name} landed the final blow. MVP: {mvp['name']}, {mvp['dmg']} damage.)*"
            ))
        if not state["enraged"] and state["hp"] <= MAX_HP // 2:
            state["enraged"] = True
            self._log(state, f"😡 {script['boss']} is **ENRAGED**!")
            return Outcome(changed=True, bump=True, say=f"{script['enrage']} *({script['boss']} is enraged!)*")
        return None

    def _start_windup(self, ev: Event, now: float) -> Outcome | None:
        state, script = ev.state, ev.script
        targets = self._recent_attackers(state, now)[:3]
        if not targets:
            return None
        attack = script["attacks"][state["windups"] % len(script["attacks"])]
        state["windups"] += 1
        state["since_windup"] = 0
        state["windup"] = {
            "attack": attack, "ends_at": now + WINDUP_SECONDS, "needed": 1 if len(targets) <= 2 else 2,
            "defenders": [], "targets": targets, "solo": len(targets) <= 1,
        }
        self._log(state, f"⚠️ {script['boss']} winds up **{attack}**!")
        return Outcome(changed=True, bump=True)

    def _resolve_windup(self, ev: Event, now: float) -> bool:
        state, script = ev.state, ev.script
        windup = state["windup"]
        if not windup:
            return False
        blocked = len(windup["defenders"]) >= windup["needed"]
        if not blocked and now < windup["ends_at"]:
            return False
        state["windup"] = None
        if blocked:
            names = ", ".join(state["players"][u]["name"] for u in windup["defenders"])
            state["hp"] = max(1, state["hp"] - STAGGER_DAMAGE)
            self._log(state, f"🛡️ **{windup['attack']}** blocked by {names}! It staggers (-{STAGGER_DAMAGE}).")
            return True
        length = QUIET_KO_SECONDS if windup["solo"] else (ENRAGED_KO_SECONDS if state["enraged"] else KO_SECONDS)
        hit = []
        for uid in windup["targets"]:
            p = state["players"][uid]
            if p["ko_until"] <= now:
                p["ko_until"] = now + length
                p["kos"] += 1
                hit.append(p["name"])
        if hit:
            self._log(state, f"💫 **{windup['attack']}** knocked out {', '.join(hit)}!")
        else:
            self._log(state, f"💨 **{windup['attack']}** hit nobody.")
        return True

    # --- play -------------------------------------------------------------

    def buttons(self, ev: Event) -> tuple[Button, ...]:
        state = ev.state
        if state["hp"] <= 0:
            return ()
        buttons = [Button("attack", "Attack", "⚔️", "danger")]
        if state["windup"]:
            buttons.append(Button("defend", "Defend", "🛡️", "primary"))
        if any(p["ko_until"] > state.get("last_seen", 0) for p in state["players"].values()):
            buttons.append(Button("revive", "Revive", "✨", "success"))
        return tuple(buttons)

    def on_button(self, ev: Event, press: Press, rng: random.Random) -> ButtonResult:
        state = ev.state
        now = press.at
        state["last_seen"] = now
        resolved = self._resolve_windup(ev, now)
        if state["hp"] <= 0:
            return ButtonResult(Outcome(changed=resolved), private="It's already down.")
        uid = str(press.user_id)
        p = self._player(state, uid, press.user_name, now)
        if p["ko_until"] > now:
            return ButtonResult(Outcome(changed=True), private=(
                f"💫 You're knocked out until {_ts(p['ko_until'])}. Ask someone to press ✨ Revive."
            ))
        if press.action == "attack":
            return self._attack(ev, uid, p, now, rng)
        if press.action == "defend":
            return self._defend(ev, uid, now)
        if press.action == "revive":
            return self._revive(ev, p, now)
        return ButtonResult(Outcome(changed=True), private="That doesn't do anything.")

    def _attack(self, ev: Event, uid: str, p: dict, now: float, rng: random.Random) -> ButtonResult:
        state = ev.state
        if p["swings"] <= 0:
            return ButtonResult(Outcome(changed=True), private=(
                f"😮‍💨 Out of swings. Your next one is ready {_ts(p['refill_at'] + SWING_REFILL_SECONDS)}."
            ))
        p["swings"] -= 1
        p["last_attack"] = now
        state["since_windup"] += 1
        roll = rng.random()
        miss = ENRAGED_MISS_CHANCE if state["enraged"] else MISS_CHANCE
        left = f"({p['swings']} swing{'s' if p['swings'] != 1 else ''} left)"
        special = None
        if roll < miss:
            p["misses"] += 1
            self._log(state, f"💨 {p['name']} missed. {left}")
        else:
            amount = rng.randint(HIT_MIN, HIT_MAX)
            if roll < miss + CRIT_CHANCE:
                amount *= 2
                p["crits"] += 1
                self._log(state, f"{CRIT} {p['name']} crit for **{amount}**! {left}")
            else:
                p["hits"] += 1
                self._log(state, f"⚔️ {p['name']} hit for {amount}. {left}")
            special = self._damage(ev, uid, amount, now)
        if special is None and not state["windup"]:
            every = ENRAGED_WINDUP_EVERY if state["enraged"] else WINDUP_EVERY
            if state["since_windup"] >= every:
                special = self._start_windup(ev, now)
        return ButtonResult(special or Outcome(changed=True))

    def _defend(self, ev: Event, uid: str, now: float) -> ButtonResult:
        state = ev.state
        windup = state["windup"]
        if not windup:
            return ButtonResult(Outcome(changed=True), private="Nothing to block right now.")
        if uid in windup["defenders"]:
            return ButtonResult(Outcome(changed=True), private="You're already braced. 🛡️")
        windup["defenders"].append(uid)
        state["players"][uid]["blocks"] += 1
        if not self._resolve_windup(ev, now):
            self._log(state, f"🛡️ {state['players'][uid]['name']} braced ({len(windup['defenders'])}/{windup['needed']}).")
        return ButtonResult(Outcome(changed=True))

    def _revive(self, ev: Event, p: dict, now: float) -> ButtonResult:
        state = ev.state
        downed = sorted((q["ko_until"], q["name"], uid) for uid, q in state["players"].items() if q["ko_until"] > now)
        if not downed:
            return ButtonResult(Outcome(changed=True), private="Nobody's knocked out.")
        if p["swings"] <= 0:
            return ButtonResult(Outcome(changed=True), private="Reviving costs a swing, and you're out.")
        p["swings"] -= 1
        p["revives"] += 1
        _, name, target = downed[-1]
        state["players"][target]["ko_until"] = 0
        self._log(state, f"✨ {p['name']} revived {name}.")
        return ButtonResult(Outcome(changed=True))

    def on_message(self, ev: Event, msg: Incoming) -> Outcome:
        state, script = ev.state, ev.script
        uid = str(msg.author_id)
        if state["hp"] <= 0 or uid in state["crits"]:
            return Outcome()
        if not weakness_pattern(script["weakness_words"]).search(_NOISE.sub(" ", msg.content)):
            return Outcome()
        state["crits"].append(uid)
        self._player(state, uid, msg.author_name, msg.at)
        self._log(state, f"{CRIT} {msg.author_name} hit its **weakness** for {WEAKNESS_DAMAGE}!")
        special = self._damage(ev, uid, WEAKNESS_DAMAGE, msg.at)
        return Outcome(changed=True, react=CRIT, say=special.say if special else None, bump=bool(special and special.bump))

    def on_tick(self, ev: Event, now: datetime) -> Outcome:
        state, script = ev.state, ev.script
        if state["hp"] <= 0:
            return Outcome()
        ts = now.timestamp()
        woke = any(state.get("last_seen", 0) < p["ko_until"] <= ts for p in state["players"].values())
        state["last_seen"] = ts
        changed = self._resolve_windup(ev, ts) or woke
        if (ts - state["last_damage_at"] >= REGEN_AFTER_SECONDS
                and ts - state["last_regen_at"] >= REGEN_AFTER_SECONDS and state["hp"] < MAX_HP):
            state["hp"] = min(MAX_HP, state["hp"] + REGEN_AMOUNT)
            state["last_regen_at"] = ts
            self._log(state, f"💚 Nobody's fighting. {script['boss']} heals {REGEN_AMOUNT}.")
            changed = True
        if state["clues_shown"] < due_count(state["started"], now, CLUE_INTERVAL_SECONDS, len(script["clues"])):
            state["clues_shown"] += 1
            taunt = script["taunts"][(state["clues_shown"] - 1) % len(script["taunts"])]
            self._log(state, f"{script['emoji']} *{taunt}*")
            changed = True
        return Outcome(changed=changed)

    # --- display ----------------------------------------------------------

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
            top = (f"*{script['description']}*\n\n`{hp_bar(state['hp'], MAX_HP)}` **{state['hp']}/{MAX_HP} HP**"
                   + (" 😡 **ENRAGED**" if state["enraged"] else ""))
            windup = state["windup"]
            if windup:
                targets = ", ".join(state["players"][u]["name"] for u in windup["targets"])
                top += (f"\n\n⚠️ **{script['boss']} is winding up {windup['attack']}!** It lands "
                        f"{_ts(windup['ends_at'])}. Press 🛡️ **Defend** ({len(windup['defenders'])}/"
                        f"{windup['needed']}) or it knocks out: {targets}")
            top += (f"\n\n⚔️ {MAX_SWINGS} swings each, +1 every 10 min. Swings can miss or crit. Block its "
                    f"counterattacks with 🛡️, revive knocked-out friends with ✨. Its weakness, said in chat, "
                    f"is a {CRIT} big hit.")
        fields = []
        if state["log"]:
            fields.append(("📜 Battle log", "\n".join(state["log"])))
        top_dmg = sorted(state["players"].values(), key=lambda d: d["dmg"], reverse=True)[:5]
        if top_dmg and top_dmg[0]["dmg"]:
            fields.append(("⚔️ Top damage", "\n".join(f"**{d['name']}** · {d['dmg']}" for d in top_dmg if d["dmg"])))
        downed = [p for p in state["players"].values() if p["ko_until"] > state.get("last_seen", 0)]
        if downed and state["hp"] > 0:
            fields.append(("💫 Knocked out", "\n".join(f"**{p['name']}** until {_ts(p['ko_until'])}" for p in downed)))
        shown = script["clues"][: state["clues_shown"]]
        fields.append(("🔍 Weakness clues",
                       "\n".join(f"{i}. {c}" for i, c in enumerate(shown, 1)) or "None yet. One every three hours."))
        color = ENRAGED_COLOR if state["enraged"] and state["hp"] > 0 else COLOR
        return Panel(f"{script['emoji']} Raid boss: {script['boss']}", top, color, tuple(fields))

    def debug(self, ev: Event) -> str:
        script, state = ev.script, ev.state
        windup = state["windup"]
        return (
            f"💥 Weakness: **{script['weakness']}**\nWords that count: {', '.join(script['weakness_words'])}\n"
            f"HP {state['hp']}/{MAX_HP}{' (enraged)' if state['enraged'] else ''}, {len(state['players'])} fighter(s), "
            f"{len(state['crits'])} weakness hit(s), {state['since_windup']} swing(s) since last counterattack, "
            f"wind-up: {windup['attack'] if windup else 'none'}, {state['clues_shown']}/{len(script['clues'])} clues."
        )

    def recap(self, ev: Event) -> str:
        state, script = ev.state, ev.script
        players = list(state["players"].values())
        extras = []
        if players:
            blocker = max(players, key=lambda p: p["blocks"])
            if blocker["blocks"]:
                extras.append(f"🛡️ Best blocker: **{blocker['name']}** ({blocker['blocks']})")
            medic = max(players, key=lambda p: p["revives"])
            if medic["revives"]:
                extras.append(f"✨ Best medic: **{medic['name']}** ({medic['revives']})")
        tail = ("\n" + "\n".join(extras)) if extras else ""
        if state["hp"] <= 0:
            mvp = max(players, key=lambda d: d["dmg"])
            return (f"🌙 **{script['boss']}** was defeated. Final blow: **{state['defeated_by']}**. "
                    f"MVP: **{mvp['name']}** ({mvp['dmg']} damage). {len(players)} fighters.{tail}")
        return (f"🌙 **{script['boss']}** escaped with {state['hp']} HP left. \"{script['escape']}\" "
                f"Its weakness was **{script['weakness']}**.{tail}")
