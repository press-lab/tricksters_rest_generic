"""Hidden key: overnight the host hid a key on one of yesterday's messages.

Players guess by reacting 🔑 on the message they think it is (3 guesses each). Wrong
guesses get a ❌ from the bot, which crosses that message off for everyone. Clues are
facts about the message, so they're always true; they come out every two hours.

If the key's message is deleted, the host moves the key to another of yesterday's messages
(new clues, fresh guesses). Only when no messages are left is the hunt called off.
The current key lives in the state, since the script can't change once the day starts.
"""
from __future__ import annotations

import random
import re
from datetime import datetime

from event_formats import (
    Event, Format, Outcome, Panel, ReactionIn, clean_line, clue_list, due_count, season_note, speech_prompt,
)

KEY = "🔑"
WRONG = "❌"
GUESSES_EACH = 3
MIN_CANDIDATES = 10
CLUE_INTERVAL_SECONDS = 2 * 3600
EXCERPT_LENGTH = 120
STORED_LENGTH = 200
COLOR = 0xF2C94C
_WORD = re.compile(r"[A-Za-z]{4,}")
_NOISE = re.compile(r"<(?:@[!&]?|#)\d+>|<a?:\w+:\d+>|https?://\S+")


def _part_of_day(hour: int) -> str:
    if hour < 6:
        return "the middle of the night (midnight to 6am)"
    if hour < 12:
        return "the morning (6am to noon)"
    if hour < 17:
        return "the afternoon (noon to 5pm)"
    return "the evening (5pm to midnight)"


def build_clues(message: dict) -> list[str]:
    text = _NOISE.sub(" ", message["content"])
    words = text.split()
    long_words = sorted(set(_WORD.findall(text)), key=lambda w: (-len(w), w.lower()))
    clues = [
        f"It was posted in {_part_of_day(message['hour'])}.",
        f"It's {len(words)} word{'s' if len(words) != 1 else ''} long.",
        f"The author's name starts with **{message['author'][:1].upper()}**.",
    ]
    if long_words:
        clues.append(f"It contains the word **{long_words[0]}**.")
    clues.append(f"It was written by **{message['author']}**.")
    return clues


def _key_for(message: dict) -> dict:
    return {"key": message["id"], "author": message["author"], "excerpt": message["content"][:EXCERPT_LENGTH],
            "clues": build_clues(message)}


class HiddenKey(Format):
    name = "hidden_key"
    label = "Hidden key"
    needs_history = True

    def available(self, prep: dict) -> bool:
        return len(prep.get("history", [])) >= MIN_CANDIDATES

    def make_script(self, host: str, rng: random.Random, recent_scripts: list[dict], prep: dict | None = None) -> dict:
        history = (prep or {}).get("history", [])
        if len(history) < MIN_CANDIDATES:
            raise ValueError("not enough messages from yesterday")
        recent_keys = {s.get("key") for s in recent_scripts}
        key = rng.choice([m for m in history if m["id"] not in recent_keys] or history)
        pool = [{"id": m["id"], "author": m["author"], "content": m["content"][:STORED_LENGTH], "hour": m["hour"]}
                for m in history]
        return {
            **_key_for(key),
            "candidates": [m["id"] for m in history],
            "pool": pool,
            "jump": f"{prep['jump_base']}{history[0]['id']}" if prep.get("jump_base") else "",
            "speech": "I hid a key last night. It's on one of yesterday's messages. Good luck.",
        }

    def ai_prompt(self, host: str, profile: str, script: dict, recent_scripts: list[dict]) -> str:
        return speech_prompt(host, profile, (
            f"In a Discord channel game, {host} secretly hid a key overnight on one of yesterday's messages. "
            f"{host} is announcing it this morning and daring people to find it. "
            "Don't hint at which message or who wrote it. " + season_note(script).strip()
        ))

    def apply_ai(self, script: dict, data: dict) -> dict:
        return {**script, "speech": clean_line(data.get("speech"), 300)}

    def initial_state(self, script: dict, now: float) -> dict:
        return {"started": now, "clues_shown": 0, "guesses": {}, "eliminated": [], "found_by": None,
                "current": _key_for_script(script), "deleted": [], "moves": 0, "key_deleted": False}

    def engagement(self, ev: Event) -> int:
        return len(ev.state.get("guesses", {}))

    def current(self, ev: Event) -> dict:
        return ev.state.get("current") or _key_for_script(ev.script)

    # --- the key's message disappearing ---------------------------------

    def watched_message(self, ev: Event) -> int | None:
        return self.current(ev)["key"] if self.keep_panel_visible(ev) else None

    def keep_panel_visible(self, ev: Event) -> bool:
        return not (ev.state.get("found_by") or ev.state.get("key_deleted"))

    def on_message_missing(self, ev: Event) -> Outcome:
        """The key's message was deleted: move the key to another of yesterday's messages."""
        state = ev.state
        gone = self.current(ev)["key"]
        state.setdefault("deleted", []).append(gone)
        excluded = set(state["deleted"]) | set(state["eliminated"])
        options = [m for m in ev.script.get("pool", []) if m["id"] not in excluded]
        if state["found_by"] or not options:
            state["key_deleted"] = True
            return Outcome(changed=True, bump=True)
        state["moves"] = state.get("moves", 0) + 1
        state["current"] = _key_for(random.Random(f"{ev.id}:{state['moves']}").choice(options))
        state["guesses"] = {}
        return Outcome(changed=True, bump=True)

    # --- play ------------------------------------------------------------

    def debug(self, ev: Event) -> str:
        script, state = ev.script, ev.state
        cur = self.current(ev)
        link = f"{script['jump'].rsplit('/', 1)[0]}/{cur['key']}" if script.get("jump") else f"message ID {cur['key']}"
        found = f"Found by **{state['found_by']}**." if state["found_by"] else "Not found yet."
        if state.get("key_deleted"):
            found = "⚠️ The key's message was deleted and there was nowhere left to move it. " + found
        elif state.get("moves"):
            found = f"Moved {state['moves']} time(s) after deletions. " + found
        return (
            f"🔑 Key is on **{cur['author']}**'s message: {link}\n> {cur['excerpt']}\n"
            f"{found} {len(state['guesses'])} hunter(s), {len(state['eliminated'])} ruled out, "
            f"{state['clues_shown']}/{len(cur['clues'])} clues shown, "
            f"{len(script['candidates'])} candidate messages."
        )

    def opening(self, ev: Event) -> str:
        return ev.script["speech"]

    def on_reaction(self, ev: Event, reaction: ReactionIn) -> Outcome:
        state, script = ev.state, ev.script
        if (reaction.emoji != KEY or state["found_by"] or state.get("key_deleted")
                or reaction.message_id not in script["candidates"]):
            return Outcome()
        uid = str(reaction.user_id)
        used = state["guesses"].get(uid, {"name": reaction.user_name, "count": 0})
        if used["count"] >= GUESSES_EACH:
            return Outcome()
        used["count"] += 1
        state["guesses"][uid] = used
        cur = self.current(ev)
        if reaction.message_id == cur["key"]:
            state["found_by"] = reaction.user_name
            return Outcome(changed=True, react=KEY, announce=(
                f"{KEY} **{reaction.user_name}** found the key! It was on **{cur['author']}**'s message: "
                f"\"{cur['excerpt']}\""
            ))
        if reaction.message_id in state["eliminated"]:
            return Outcome(changed=True)
        state["eliminated"].append(reaction.message_id)
        return Outcome(changed=True, react=WRONG)

    def on_tick(self, ev: Event, now: datetime) -> Outcome:
        state = ev.state
        clues = self.current(ev)["clues"]
        if state["found_by"] or state.get("key_deleted"):
            return Outcome()
        if state["clues_shown"] >= due_count(state["started"], now, CLUE_INTERVAL_SECONDS, len(clues)):
            return Outcome()
        state["clues_shown"] += 1
        return Outcome(changed=True, bump=True)

    def character_context(self, ev: Event, character: str) -> str:
        if ev.state.get("found_by"):
            return (f"TODAY IN THIS CHANNEL: the hidden key hunt is complete. {ev.state['found_by']} found it. "
                    "Do not invite more guesses or announce more clues.")
        if ev.state.get("key_deleted"):
            return "TODAY IN THIS CHANNEL: the hidden key hunt was called off. Do not invite guesses or announce clues."
        if character == ev.host:
            return ("TODAY IN THIS CHANNEL: you hid a key on one of yesterday's messages and people are hunting "
                    "for it by reacting 🔑. Tease them, but never say which message or who wrote it.")
        return f"TODAY IN THIS CHANNEL: {ev.host} hid a key on one of yesterday's messages and people are hunting for it."

    def panel(self, ev: Event) -> Panel:
        state, script = ev.state, ev.script
        cur = self.current(ev)
        where = f"[yesterday's messages]({script['jump']})" if script.get("jump") else "yesterday's messages"
        if state["found_by"] and state.get("key_deleted"):
            description = f"🏆 **{state['found_by']}** found it! (That message has since been deleted.)"
        elif state["found_by"]:
            description = (f"🏆 **{state['found_by']}** found it! It was on **{cur['author']}**'s message:\n"
                           f"> {cur['excerpt']}")
        elif state.get("key_deleted"):
            description = (f"Every message {ev.host} could hide the key on has been deleted, so the hunt is off "
                           "for today. Nobody wins this one.")
        else:
            description = (
                f"Overnight, {ev.host} hid a key on one of {where} in this channel.\n"
                f"React {KEY} to a message to guess. {GUESSES_EACH} guesses each. A {WRONG} means it's not there."
            )
            if state.get("moves"):
                description += (f"\n\n🔀 The key's message was deleted, so {ev.host} moved the key. "
                                "The clues are new and everyone has fresh guesses.")
        clue_text = clue_list(cur["clues"], state["clues_shown"], "None yet. One every two hours.")
        fields = [(f"🔍 Clues ({state['clues_shown']}/{len(cur['clues'])})", clue_text)]
        if state["guesses"] or state["eliminated"]:
            fields.append(("Hunt so far", f"{len(state['guesses'])} hunter(s), {len(state['eliminated'])} message(s) ruled out"))
        return Panel(f"{KEY} Hidden key", description, COLOR, tuple(fields))

    def recap(self, ev: Event) -> str:
        state = ev.state
        cur = self.current(ev)
        if state["found_by"]:
            return f"🌙 **Hidden key** is over. **{state['found_by']}** found it. {len(state['guesses'])} people hunted."
        if state.get("key_deleted"):
            return "🌙 **Hidden key** is over. The messages with the key were deleted, so nobody could find it."
        return (f"🌙 **Hidden key** is over. Nobody found it. It was on **{cur['author']}**'s message: "
                f"\"{cur['excerpt']}\"")


def _key_for_script(script: dict) -> dict:
    return {"key": script["key"], "author": script["author"], "excerpt": script["excerpt"], "clues": script["clues"]}
