"""The Visitor: a character spends the day in the channel with a secret.

The visitor secretly loves one thing. Anyone who brings it up in chat gets a gift (🎁);
the first person to do so gets a speech. Clues come out every few hours, the visitor
chimes in now and then, and it leaves at close with a recap.
"""
from __future__ import annotations

import random
import re
from datetime import datetime

from event_formats import (
    Event, Format, Incoming, Outcome, Panel, clean_line, clean_list, clue_list, due_count, season_note,
    trim_profile,
)

CLUE_INTERVAL_SECONDS = 3 * 3600
MAX_UNPROMPTED_TALKS = 3
TALK_AFTER_MESSAGES = 12
TALK_COOLDOWN_SECONDS = 45 * 60
SIGNATURE_REACT_EVERY = 12
GIFT = "🎁"
COLOR = 0x0CA678
_RECENT_SECRETS_AVOIDED = 10

_NOISE = re.compile(r"<(?:@[!&]?|#)\d+>|<a?:\w+:\d+>|https?://\S+")
_WORD_OK = re.compile(r"^[a-z][a-z'\- ]{2,24}$")
_EMOJI = re.compile(r"^[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍]{1,8}$")
_STOPWORDS = frozenset(
    "the and you are was for with that this have not but what all can her his they our out get got "
    "just like now yes yeah lol okay one two day today time good bad new old big hello thanks"
    .split()
)

FALLBACK_SECRETS: tuple[dict, ...] = (
    {"secret": "boats", "emoji": "⛵",
     "secret_words": ["boat", "boats", "ship", "ships", "sail", "sailing", "anchor", "harbor", "canoe", "kayak"],
     "clues": ["Keeps glancing at the window like they're checking the tide.",
               "Was caught humming a sea shanty under their breath.",
               "Asked twice where the nearest dock is."]},
    {"secret": "cheese", "emoji": "🧀",
     "secret_words": ["cheese", "cheddar", "brie", "gouda", "parmesan", "mozzarella", "fondue", "cheesy"],
     "clues": ["Their pockets smell faintly... sharp.",
               "Sighed dreamily when someone said 'aged'.",
               "Is carrying a tiny wheel-shaped something wrapped in wax."]},
    {"secret": "the moon", "emoji": "🌙",
     "secret_words": ["moon", "moons", "lunar", "crescent", "eclipse", "werewolf", "moonlight", "tides"],
     "clues": ["Keeps asking what time it gets dark.",
               "Drew a circle on the table, then half of it.",
               "Howled very quietly when they thought nobody was looking."]},
    {"secret": "cats", "emoji": "🐈",
     "secret_words": ["cat", "cats", "kitten", "kittens", "kitty", "meow", "purr", "feline"],
     "clues": ["There's fur on their sleeve. Orange fur.",
               "Knocked a cup off the table, slowly, while making eye contact.",
               "Perked up at the sound of a can opening."]},
    {"secret": "rain", "emoji": "🌧️",
     "secret_words": ["rain", "rainy", "storm", "storms", "thunder", "umbrella", "puddle", "puddles", "drizzle"],
     "clues": ["Looks disappointed every time they check the sky.",
               "Is wearing boots. Indoors.",
               "Flinched happily at a loud noise and said 'was that—? no.'"]},
    {"secret": "music", "emoji": "🎶",
     "secret_words": ["song", "songs", "sing", "singing", "guitar", "piano", "drums", "music", "melody", "band"],
     "clues": ["Taps out a rhythm on everything they touch.",
               "Is mouthing words to something only they can hear.",
               "Has a pick tucked behind their ear."]},
    {"secret": "baking", "emoji": "🥐",
     "secret_words": ["bake", "baking", "bread", "cake", "cakes", "cookie", "cookies", "pie", "oven", "pastry"],
     "clues": ["There's flour on their elbow.",
               "Sniffed the air and said 'not quite done' to nobody.",
               "Keeps checking an invisible timer."]},
    {"secret": "old maps", "emoji": "🗺️",
     "secret_words": ["map", "maps", "treasure", "compass", "atlas", "explore", "exploring", "island", "islands"],
     "clues": ["Keeps turning around to figure out which way is north.",
               "Has a rolled-up paper sticking out of their coat.",
               "Muttered 'X marks...' and then stopped."]},
)
FALLBACK_GIFTS = (
    "a bent silver spoon", "a jar of fireflies", "a map with one island missing", "a lucky button",
    "half a sandwich", "a tiny brass key", "a feather that's warm to the touch", "a marble with a storm inside",
)
FALLBACK_LINES = {
    "arrival": "Hello, hello. Just passing through. Don't mind me.",
    "mood": "just passing through",
    "found_line": "Oh! You get it. Nobody ever gets it. Here, take this.",
    "farewell": "That's my cue. Thanks for having me.",
}

# December visitors (guest["season"] == "december") draw their backup secret from these instead.
WINTER_SECRETS: tuple[dict, ...] = (
    {"secret": "hot cocoa", "emoji": "☕",
     "secret_words": ["cocoa", "chocolate", "marshmallow", "marshmallows", "latte", "cider", "cocoas"],
     "clues": ["Both hands are wrapped around something that isn't there.",
               "Keeps blowing gently across an empty cup.",
               "Has a tiny soft white puff tucked in one pocket."]},
    {"secret": "snowmen", "emoji": "⛄",
     "secret_words": ["snowman", "snowmen", "snow", "snowball", "snowballs", "snowflake", "snowflakes", "flurries"],
     "clues": ["Keeps asking whether anyone has a spare carrot.",
               "Looked sadly at the sun, then at the thermostat.",
               "Stacked three round things in the corner and wandered off."]},
    {"secret": "ice skating", "emoji": "⛸️",
     "secret_words": ["skate", "skates", "skating", "skater", "skaters", "rink", "figure", "axel"],
     "clues": ["Glides across the floor in socks, very slowly.",
               "Practices tiny spins, then pretends that never happened.",
               "Is carrying boots with thin metal edges."]},
    {"secret": "gingerbread", "emoji": "🍪",
     "secret_words": ["gingerbread", "ginger", "gumdrop", "gumdrops", "icing", "frosting", "molasses"],
     "clues": ["Smells strongly of cinnamon and something dark and sweet.",
               "Built a small house out of crackers, then looked guilty.",
               "Keeps eyeing the little round candy buttons."]},
    {"secret": "holiday lights", "emoji": "💡",
     "secret_words": ["lights", "bulbs", "bulb", "twinkle", "twinkling", "tinsel", "garland", "wreath"],
     "clues": ["Is sorting out a very long cord that nobody gave them.",
               "Keeps measuring the edge of the ceiling with their eyes.",
               "Flinched when someone mentioned a fuse."]},
    {"secret": "sledding", "emoji": "🛷",
     "secret_words": ["sled", "sleds", "sledding", "sledge", "toboggan", "tobogganing", "sleigh"],
     "clues": ["Looks at every hill like it owes them something.",
               "Has a flat plastic thing strapped to their back.",
               "Keeps asking exactly how steep things are."]},
    {"secret": "cozy knitwear", "emoji": "🧣",
     "secret_words": ["scarf", "scarves", "mitten", "mittens", "beanie", "sweater", "sweaters", "knitting", "yarn"],
     "clues": ["Wiggles their fingers like they're thawing out.",
               "Is wearing three of something on their feet at once.",
               "Keeps fussing with a very long, very soft thing around their neck."]},
    {"secret": "candy canes", "emoji": "🍬",
     "secret_words": ["candy", "canes", "cane", "peppermint", "peppermints", "minty"],
     "clues": ["Keeps turning a striped stick over in their hand.",
               "Smells faintly of very strong toothpaste.",
               "Hooked something on a doorknob and smiled about it."]},
    {"secret": "the fireplace", "emoji": "🔥",
     "secret_words": ["fireplace", "fireplaces", "fire", "fires", "hearth", "chimney", "firewood", "embers"],
     "clues": ["Holds their hands out toward nothing in particular.",
               "Asked where the nearest stack of split timber is.",
               "Sighs happily at the sound of a pop and a crackle."]},
)
WINTER_GIFTS = (
    "a snow globe with a tiny storm in it", "one very long knitted scarf", "a candy cane that never gets shorter",
    "a jar of sparkly frost", "a mitten with no match", "a paper snowflake with your name hidden in it",
    "a bell that only rings when it snows", "a tiny wrapped box that rattles cheerfully",
)
WINTER_LINES = {
    "arrival": "Brr! Is this seat taken? Winter followed me in, so shut the door gently.",
    "mood": "cozy and a little frosty",
    "found_line": "Oh! You get it! Nobody ever gets it. Here, something for the season.",
    "farewell": "Time to go. Stay warm, all of you.",
}


def secret_pattern(words: list[str], loose: bool = False) -> re.Pattern:
    """loose=True also catches longer words built on a secret word, for checking clues."""
    alternatives = sorted({re.escape(w.lower()) for w in words}, key=len, reverse=True)
    suffix = r"\w*" if loose else r"(?:s|es|d|ed|ing)?\b"
    return re.compile(r"\b(?:" + "|".join(alternatives) + r")" + suffix, re.I)


class Visitor(Format):
    name = "visitor"
    label = "The Visitor"

    def engagement(self, ev: Event) -> int:
        return len(ev.state.get("finders", {})) + ev.state.get("talks", 0)

    def debug(self, ev: Event) -> str:
        script, state = ev.script, ev.state
        return (
            f"🎁 Secret: **{script['secret']}**\nWords that count: {', '.join(script['secret_words'])}\n"
            f"{len(state['finders'])} gift(s) given, {state['talks']}/{MAX_UNPROMPTED_TALKS} unprompted comments, "
            f"{state['clues_shown']}/{len(script['clues'])} clues shown."
        )

    def make_script(self, host: str, rng: random.Random, recent_scripts: list[dict], prep: dict | None = None) -> dict:
        winter = (prep or {}).get("season") == "december"
        secrets = WINTER_SECRETS if winter else FALLBACK_SECRETS
        recent = {s.get("secret") for s in recent_scripts[:_RECENT_SECRETS_AVOIDED]}
        choices = [s for s in secrets if s["secret"] not in recent] or list(secrets)
        secret = rng.choice(choices)
        gifts = list(WINTER_GIFTS if winter else FALLBACK_GIFTS)
        rng.shuffle(gifts)
        return {**(WINTER_LINES if winter else FALLBACK_LINES), **secret, "gifts": gifts[:6]}

    def ai_prompt(self, host: str, profile: str, script: dict, recent_scripts: list[dict]) -> str:
        recent = [s["secret"] for s in recent_scripts[:_RECENT_SECRETS_AVOIDED] if s.get("secret")]
        avoid = f"Don't reuse these recent secrets: {', '.join(recent)}.\n" if recent else ""
        return (
            f"You're writing today's script for a Discord game called The Visitor. {host} visits the channel "
            "for one day and leaves at midnight.\n\n"
            f"Character profile (for voice only):\n{trim_profile(profile)}\n\n"
            f"{host} secretly loves one specific thing. Players win gifts by bringing it up in chat without "
            f"being told what it is. Pick something specific and fun that suits {host} and that people could "
            "plausibly mention in casual chat.\n"
            f"{avoid}{season_note(script)}"
            "Reply with only a JSON object with these keys:\n"
            '"secret": the thing, 1-3 words.\n'
            '"secret_words": 8-12 lowercase single words that count as mentioning it. Avoid common everyday words.\n'
            f'"clues": 5 hints from vague to obvious, written as observations of {host}\'s behavior. '
            "Never use the secret, any secret word, or any word containing one.\n"
            f'"gifts": 6 odd little items {host} would hand out.\n'
            f'"arrival": what {host} says when arriving, 1-2 sentences in voice. Don\'t reveal the secret.\n'
            f'"mood": a status line about {host} today, under 40 characters.\n'
            f'"found_line": what {host} says to the first person who mentions it, 1-2 sentences.\n'
            f'"farewell": what {host} says when leaving, 1 sentence.\n'
            f'"emoji": one emoji for {host} today.'
        )

    def apply_ai(self, script: dict, data: dict) -> dict:
        words = []
        for word in clean_list(data.get("secret_words"), 24, 3, 15):
            word = word.lower()
            if _WORD_OK.match(word) and word not in _STOPWORDS:
                words.append(word)
        if len(words) < 3:
            raise ValueError("not enough usable secret words")
        pattern = secret_pattern(words, loose=True)
        clues =[c for c in clean_list(data.get("clues"), 200, 3, 6) if not pattern.search(c)]
        if len(clues) < 3:
            raise ValueError("clues give away the secret")
        emoji = data.get("emoji")
        return {
            "secret": clean_line(data.get("secret"), 40),
            "secret_words": words,
            "clues": clues[:3],
            "gifts": clean_list(data.get("gifts"), 60, 3, 8),
            "arrival": clean_line(data.get("arrival"), 300),
            "mood": clean_line(data.get("mood"), 60),
            "found_line": clean_line(data.get("found_line"), 300),
            "farewell": clean_line(data.get("farewell"), 300),
            "emoji": emoji.strip() if isinstance(emoji, str) and _EMOJI.match(emoji.strip()) else script["emoji"],
        }

    def initial_state(self, script: dict, now: float) -> dict:
        return {
            "started": now, "clues_shown": 0, "finders": {}, "first": None,
            "messages": 0, "since_talk": 0, "last_talk": now, "talks": 0,
        }

    def opening(self, ev: Event) -> str:
        return ev.script["arrival"]

    def on_message(self, ev: Event, msg: Incoming) -> Outcome:
        state, script = ev.state, ev.script
        state["messages"] += 1
        state["since_talk"] += 1
        uid = str(msg.author_id)
        text = _NOISE.sub(" ", msg.content)
        if uid not in state["finders"] and secret_pattern(script["secret_words"]).search(text):
            gifts = script["gifts"]
            gift = gifts[len(state["finders"]) % len(gifts)]
            state["finders"][uid] = {"name": msg.author_name, "gift": gift}
            if state["first"] is None:
                state["first"] = uid
                return Outcome(changed=True, react=GIFT, reply=True,
                               say=f"{script['found_line']} *(hands {msg.author_name} {gift})*")
            return Outcome(changed=True, react=GIFT)
        if (
            state["talks"] < MAX_UNPROMPTED_TALKS
            and state["since_talk"] >= TALK_AFTER_MESSAGES
            and msg.at - state["last_talk"] >= TALK_COOLDOWN_SECONDS
        ):
            state["talks"] += 1
            state["since_talk"] = 0
            state["last_talk"] = msg.at
            return Outcome(changed=True, improvise=(
                "You're visiting this channel today. Chime in on the conversation naturally and briefly, "
                "in character. Don't reveal your secret."
            ))
        if state["messages"] % SIGNATURE_REACT_EVERY == 0:
            return Outcome(changed=True, react=script["emoji"])
        return Outcome(changed=True)

    def on_tick(self, ev: Event, now: datetime) -> Outcome:
        state, clues = ev.state, ev.script["clues"]
        due = due_count(state["started"], now, CLUE_INTERVAL_SECONDS, len(clues))
        if state["clues_shown"] >= due:
            return Outcome()
        state["clues_shown"] += 1
        return Outcome(changed=True, bump=True)

    def character_context(self, ev: Event, character: str) -> str:
        script = ev.script
        if character != ev.host:
            return f"TODAY IN THIS CHANNEL: {ev.host} is visiting for the day."
        return (
            "TODAY IN THIS CHANNEL: you're a visitor here for one day, and you leave at midnight. "
            f"Your mood: {script['mood']}. You secretly love {script['secret']}. Never name it or hint at it "
            "directly; if someone brings it up, light up and be delighted. "
            f"You're carrying odd little gifts: {', '.join(script['gifts'])}."
        )

    def panel(self, ev: Event) -> Panel:
        script, state = ev.script, ev.state
        description = (
            f"*{script['mood']}*\n\n"
            f"{ev.host} secretly loves something. Bring it up in chat and they'll give you a gift {GIFT}\n"
            f"Talk to them by mentioning the bot with **{ev.host}** in your message."
        )
        clue_text = clue_list(script["clues"], state["clues_shown"], "None yet. One every three hours.")
        fields = [(f"🔍 Clues ({state['clues_shown']}/{len(script['clues'])})", clue_text)]
        if state["finders"]:
            lines = [
                f"{'⭐ ' if uid == state['first'] else ''}**{f['name']}**: {f['gift']}"
                for uid, f in list(state["finders"].items())[:8]
            ]
            fields.append((f"{GIFT} Gifts given", "\n".join(lines)))
        return Panel(f"{script['emoji']} {ev.host} is visiting", description, COLOR, tuple(fields))

    def recap(self, ev: Event) -> str:
        script, state = ev.script, ev.state
        lines = [f"🌙 **{ev.host} has left.** \"{script['farewell']}\"", f"The secret was **{script['secret']}**."]
        if state["first"]:
            first = state["finders"][state["first"]]["name"]
            lines.append(f"⭐ First to figure it out: **{first}**. {len(state['finders'])} gift(s) given.")
        else:
            lines.append("Nobody figured it out.")
        return "\n".join(lines)
