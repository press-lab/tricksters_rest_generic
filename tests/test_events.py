import asyncio
import json
import random
import tempfile
import unittest
from datetime import datetime, time
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import discord

from event_cast import apply_cast, cast_prompt, fallback_character, personality_mix, pick_kind, used_names
from event_engine import EventEngine, EventsConfig, in_window
from event_formats import Event, Incoming
from event_rules import RULES_BY_ID, RuleOfTheDay, _text
from event_store import EventStore
from event_visitor import FALLBACK_SECRETS, Visitor

PACIFIC = ZoneInfo("America/Los_Angeles")
CHANNEL = 1512294453921058846
GUEST = {
    "name": "Grumbleton", "title": "Keeper of Lost Socks", "emoji": "🧦",
    "concept": "A tiny grump who guards every sock the dryer ever ate.",
    "personality": "Suspicious of laundry. Secretly sentimental.", "voice": "Mutters, then shouts.",
    "catchphrase": "Not MY sock.",
}


def check(rule_id: str, content: str, repeat: bool = False):
    return RULES_BY_ID[rule_id].check(_text(content), content, repeat)


class RuleCheckTests(unittest.TestCase):
    def test_lava_breaks_on_double_post(self):
        self.assertTrue(check("lava", "hi"))
        self.assertFalse(check("lava", "hi again", repeat=True))

    def test_no_e_ignores_links_and_mentions(self):
        self.assertTrue(check("no_e", "look at this https://example.com <@123>"))
        self.assertFalse(check("no_e", "hello"))
        self.assertIsNone(check("no_e", "https://example.com"))

    def test_questions(self):
        self.assertTrue(check("questions", "is it lunch?"))
        self.assertFalse(check("questions", "it is lunch"))

    def test_tiny(self):
        self.assertTrue(check("tiny", "one two three four five"))
        self.assertFalse(check("tiny", "one two three four five six"))

    def test_emoji_accepts_unicode_and_custom(self):
        self.assertTrue(check("emoji", "nice 🔥"))
        self.assertTrue(check("emoji", "nice <:pog:123456>"))
        self.assertFalse(check("emoji", "nice"))

    def test_whisper_and_shout(self):
        self.assertTrue(check("whisper", "quiet please"))
        self.assertFalse(check("whisper", "Quiet please"))
        self.assertTrue(check("shout", "WHAT DID YOU SAY 123"))
        self.assertFalse(check("shout", "WHAT did you say"))

    def test_no_i_catches_contractions_only_as_words(self):
        self.assertFalse(check("no_i", "I'm here"))
        self.assertFalse(check("no_i", "what do i do"))
        self.assertTrue(check("no_i", "hi it is fine"))


def make_event(rule: str) -> Event:
    fmt = RuleOfTheDay()
    script = {"rule": rule, "decree": "Krog has decreed:"}
    return Event(1, CHANNEL, "2026-10-24", fmt.name, "Krog", script, fmt.initial_state(script, 0.0))


class RuleOfTheDayTests(unittest.TestCase):
    def test_scoring_reactions_and_recap(self):
        fmt = RuleOfTheDay()
        ev = make_event("lava")
        self.assertIsNone(fmt.on_message(ev, Incoming(1, "Ana", "hi")).react)
        self.assertIsNone(fmt.on_message(ev, Incoming(2, "Ben", "yo")).react)
        self.assertEqual(fmt.on_message(ev, Incoming(2, "Ben", "again")).react, "🌋")
        self.assertEqual(ev.state["kept"], 2)
        self.assertEqual(ev.state["broke"], 1)
        panel = fmt.panel(ev)
        self.assertIn("Nobody may post twice in a row.", panel.description)
        recap = fmt.recap(ev)
        self.assertIn("Most law-abiding: **Ana**", recap)
        self.assertIn("Most fallen: **Ben**", recap)

    def test_ai_announcement_must_follow_the_rule(self):
        fmt = RuleOfTheDay()
        script = {"rule": "no_e", "decree": "Krog has decreed:"}
        with self.assertRaises(ValueError):
            fmt.apply_ai(script, {"speech": "No letter E today!"})
        self.assertEqual(fmt.apply_ai(script, {"speech": "Today, no fifth glyph. Got it?"})["speech"],
                         "Today, no fifth glyph. Got it?")

    def test_recap_with_no_players(self):
        self.assertIn("Nobody played", RuleOfTheDay().recap(make_event("tiny")))

    def test_script_avoids_recent_rules(self):
        fmt = RuleOfTheDay()
        recent = [{"rule": r} for r in ("lava", "questions", "no_e", "tiny", "emoji")]
        for seed in range(30):
            script = fmt.make_script("Krog", random.Random(seed), recent)
            self.assertNotIn(script["rule"], {"lava", "questions", "no_e", "tiny", "emoji"})
            self.assertIn("Krog", script["decree"])


class SchedulingTests(unittest.TestCase):
    def test_window(self):
        cfg = SimpleNamespace(open_time=time(9, 0), close_time=None)
        self.assertFalse(in_window(datetime(2026, 10, 24, 8, 59), cfg))
        self.assertTrue(in_window(datetime(2026, 10, 24, 9, 0), cfg))
        self.assertTrue(in_window(datetime(2026, 10, 24, 23, 59), cfg))

class GuestTests(unittest.TestCase):
    def test_backup_guests_never_reuse_names(self):
        used = set()
        rng = random.Random(0)
        for _ in range(100):
            guest = fallback_character(rng, used)
            self.assertNotIn(guest["name"].lower(), used)
            self.assertIn(guest["name"], guest["profile"])
            used.add(guest["name"].lower())

    def test_personality_mix_shapes_original_guests(self):
        mix = personality_mix(random.Random(3))
        prompt = cast_prompt("host a game", [], "original", mix)
        self.assertIn(f"Enneagram {mix['enneagram']}", prompt)
        self.assertIn(f"the {mix['archetype']}", prompt)
        guest = apply_cast(dict(GUEST), set(), "original", mix)
        self.assertEqual(guest["mix"], mix)
        self.assertIn("Core motivation", guest["profile"])
        self.assertIn("Never talk about politics or religion", guest["profile"])

    def test_famous_guests(self):
        self.assertIn("Never pick politicians", cast_prompt("host", [], "real"))
        self.assertIn("books, films, TV", cast_prompt("host", [], "fictional"))
        holmes = {**GUEST, "name": "Sherlock", "full_name": "Sherlock Holmes",
                  "source_work": "the Sherlock Holmes stories", "title": "the Consulting Detective"}
        guest = apply_cast(holmes, set(), "fictional")
        self.assertIn("You are Sherlock Holmes from the Sherlock Holmes stories", guest["profile"])
        self.assertIn("politics or religion", guest["profile"])
        with self.assertRaises(ValueError, msg="the same person can't come back under another name"):
            apply_cast({**holmes, "name": "Holmes"}, used_names([guest]), "fictional")
        ross = {**GUEST, "name": "Ross", "full_name": "Bob Ross", "known_for": "painting on TV"}
        self.assertIn("affectionate, good-natured impression of Bob Ross", apply_cast(ross, set(), "real")["profile"])
        self.assertEqual(apply_cast({**GUEST, "name": "McGonagall"}, set())["name"], "McGonagall")

    def test_kind_weights(self):
        rng = random.Random(0)
        kinds = [pick_kind(rng, {"original": 60, "fictional": 25, "real": 15}) for _ in range(400)]
        self.assertGreater(kinds.count("original"), kinds.count("fictional"))
        self.assertGreater(kinds.count("fictional"), kinds.count("real"))
        self.assertGreater(kinds.count("real"), 0)
        self.assertEqual({pick_kind(rng, {"original": 0, "fictional": 1, "real": 0}) for _ in range(20)}, {"fictional"})

    def test_ai_guest_validated(self):
        guest = apply_cast(dict(GUEST), set())
        self.assertEqual(guest["source"], "ai")
        self.assertIn("Keeper of Lost Socks", guest["profile"])
        with self.assertRaises(ValueError):
            apply_cast(dict(GUEST), {"grumbleton"})
        with self.assertRaises(ValueError):
            apply_cast({**GUEST, "name": "Two Words"}, set())
        with self.assertRaises(ValueError):
            apply_cast({**GUEST, "emoji": "sock"}, set())


class FakeMessage:
    def __init__(self, message_id, channel, content="", author=None):
        self.id = message_id
        self.channel = channel
        self.content = content
        self.author = author
        self.reactions = []

    async def delete(self):
        self.channel.deleted.append(self.id)

    async def edit(self, content=None, embed=None, view=None):
        self.channel.edits.append(self.id)

    async def add_reaction(self, emoji):
        self.reactions.append(emoji)


class FakeMe:
    def __init__(self):
        self.nick = "Tricksters"

    async def edit(self, nick=None):
        self.nick = nick


class FakeChannel:
    def __init__(self):
        self.id = CHANNEL
        self.guild = SimpleNamespace(id=42, me=FakeMe())
        self.sent = []
        self.views = []
        self.deleted = []
        self.edits = []
        self.past = []
        self.refuse_embeds = False
        self._next_id = 1000

    async def send(self, content=None, embed=None, allowed_mentions=None, reference=None, view=None):
        if embed is not None and self.refuse_embeds:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
        self._next_id += 1
        self.sent.append(content if embed is None else embed)
        if embed is not None:
            self.views.append(view)
        return FakeMessage(self._next_id, self)

    async def history(self, after=None, before=None, limit=None, oldest_first=False):
        for message in self.past:
            if after <= message.created_at < before:
                yield message

    def get_partial_message(self, message_id):
        return FakeMessage(message_id, self)


class FakeClient:
    def __init__(self, channel):
        self.channel = channel
        self.activity = "unset"

    def get_channel(self, channel_id):
        return self.channel if channel_id == self.channel.id else None

    async def change_presence(self, activity=None):
        self.activity = activity


class EngineBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db = Path(self.tmp.name) / "events.sqlite3"
        self.cfg = EventsConfig(
            enabled=True, channel_ids=(CHANNEL,), timezone=PACIFIC, open_time=time(9, 0), close_time=None,
            database_path=db, sticky_min_messages=3, sticky_cooldown_seconds=60,
        )
        self.store = EventStore(db)
        self.channel = FakeChannel()
        self.client = FakeClient(self.channel)
        self.now = datetime(2026, 10, 24, 8, 0, tzinfo=PACIFIC)
        self.clock = 0.0
        self.engine = self.make_engine()
        self.next_msg = 1

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def make_engine(self):
        return EventEngine(
            self.client, self.cfg, self.store, reserved_names=lambda: {"krog"}, roster=lambda: [],
            now=lambda: self.now, rng=random.Random(1), clock=lambda: self.clock,
        )

    async def say(self, author_id, content, bot=False):
        self.next_msg += 1
        author = SimpleNamespace(id=author_id, display_name=f"user{author_id}", bot=bot)
        message = FakeMessage(self.next_msg, self.channel, content, author)
        await self.engine.handle_message(message)
        return message


class EngineTests(EngineBase):
    async def test_full_day(self):
        await self.engine.tick(CHANNEL)
        self.assertEqual(self.channel.sent, [], "nothing before 9am")

        self.now = self.now.replace(hour=9, minute=1)
        await self.engine.tick(CHANNEL)
        ev = self.engine.active(CHANNEL)
        self.assertIsNotNone(ev)
        self.assertEqual(len(self.channel.sent), 1)
        self.assertEqual(self.channel.guild.me.nick, "Tricksters", "events never rename the bot")
        self.assertEqual(self.client.activity, "unset", "events never change the bot's status")
        self.assertNotEqual(ev.host.lower(), "krog", "regular characters never host")
        first_panel = ev.sticky_message_id

        for i in range(3):
            await self.say(10 + i, "hello there")
        await self.engine.tick(CHANNEL)
        self.assertEqual(ev.sticky_message_id, first_panel, "cooldown holds the panel in place")

        self.clock += 61
        await self.engine.tick(CHANNEL)
        self.assertIn(first_panel, self.channel.deleted)
        self.assertNotEqual(ev.sticky_message_id, first_panel, "panel moved back to the bottom")

        self.now = datetime(2026, 10, 25, 0, 1, tzinfo=PACIFIC)
        await self.engine.tick(CHANNEL)
        self.assertIsNone(self.engine.active(CHANNEL))
        self.assertTrue(self.channel.sent[-1].startswith("🌙"))
        self.assertEqual(self.channel.guild.me.nick, "Tricksters")

    async def test_restores_a_nickname_left_by_an_old_version(self):
        self.now = self.now.replace(hour=10)
        ev = await self.engine.start_now(CHANNEL, "rule_of_the_day")
        ev.state["_nick_before"] = "Tricksters"
        self.store.save(ev)
        self.channel.guild.me.nick = f"❓ {ev.host}"
        await self.engine.restore_nickname(CHANNEL)
        self.assertEqual(self.channel.guild.me.nick, "Tricksters")
        self.channel.guild.me.nick = "Something Else"
        await self.engine.restore_nickname(CHANNEL)
        self.assertEqual(self.channel.guild.me.nick, "Something Else", "a nickname set by hand is left alone")

    async def test_rule_break_gets_reaction_and_survives_restart(self):
        self.now = self.now.replace(hour=10)
        ev = await self.engine.start_now(CHANNEL, "rule_of_the_day")
        ev.script["rule"] = "lava"
        await self.say(5, "first")
        second = await self.say(5, "second")
        self.assertEqual(second.reactions, ["🌋"])

        self.engine = self.make_engine()
        resumed = self.engine.active(CHANNEL)
        self.assertEqual(resumed.id, ev.id)
        self.assertEqual(resumed.state["broke"], 1)
        await self.engine.tick(CHANNEL)
        self.assertEqual(len(self.store.recent(CHANNEL, 10)), 1, "no second event the same day")

    async def test_bot_messages_bump_panel_but_are_not_judged(self):
        self.now = self.now.replace(hour=10)
        await self.engine.tick(CHANNEL)
        message = await self.say(99, "Hello", bot=True)
        self.assertEqual(message.reactions, [])
        self.assertEqual(self.engine.active(CHANNEL).state["players"], {})

    async def test_panel_falls_back_to_text_without_embed_permission(self):
        self.channel.refuse_embeds = True
        self.now = self.now.replace(hour=10)
        ev = await self.engine.start_now(CHANNEL, "rule_of_the_day")
        self.assertIsNotNone(ev.sticky_message_id)
        panel = self.channel.sent[-1]
        self.assertIsInstance(panel, str)
        self.assertIn("Rule of the day", panel)
        self.assertIn(RULES_BY_ID[ev.script["rule"]].text, panel)

    async def test_start_now_replaces_event(self):
        self.now = self.now.replace(hour=10)
        await self.engine.tick(CHANNEL)
        old = self.engine.active(CHANNEL)
        new = await self.engine.start_now(CHANNEL)
        self.assertNotEqual(old.id, new.id)
        self.assertTrue(any(isinstance(s, str) and s.startswith("🌙") for s in self.channel.sent))


AI_VISITOR = {
    "secret": "volcanoes",
    "secret_words": ["volcano", "lava", "magma", "eruption", "the", "crater"],
    "clues": ["Keeps fanning themselves.", "Smells faintly of sulfur.", "Asked if the floor felt warm.",
              "Loves a good volcano."],
    "gifts": ["a warm rock", "a singed map", "obsidian chip"],
    "arrival": "KROG IS HERE. KROG BRING ROCKS.",
    "mood": "warm and rumbly",
    "found_line": "YOU KNOW THE MOUNTAIN FIRE!",
    "farewell": "KROG GO HOME NOW.",
    "emoji": "🌋",
}


def visitor_event(script=None) -> Event:
    fmt = Visitor()
    script = script or fmt.make_script("Krog", random.Random(0), [])
    return Event(2, CHANNEL, "2026-10-24", fmt.name, "Krog", script, fmt.initial_state(script, 0.0))


class VisitorTests(unittest.TestCase):
    def test_backup_script_avoids_recent_secrets(self):
        recent = [{"secret": s["secret"]} for s in FALLBACK_SECRETS[:-1]]
        script = Visitor().make_script("Krog", random.Random(3), recent)
        self.assertEqual(script["secret"], FALLBACK_SECRETS[-1]["secret"])

    def test_ai_script_is_cleaned(self):
        fmt = Visitor()
        merged = fmt.apply_ai(fmt.make_script("Krog", random.Random(0), []), json.loads(json.dumps(AI_VISITOR)))
        self.assertNotIn("the", merged["secret_words"])
        self.assertEqual(len(merged["clues"]), 3)
        self.assertNotIn("Loves a good volcano.", merged["clues"])
        self.assertEqual(merged["emoji"], "🌋")

    def test_ai_script_rejected_when_clues_leak(self):
        bad = {**AI_VISITOR, "clues": ["Loves lava.", "Talks about magma.", "Is a volcano."]}
        with self.assertRaises(ValueError):
            Visitor().apply_ai(Visitor().make_script("Krog", random.Random(0), []), bad)

    def test_bad_emoji_keeps_backup_emoji(self):
        fmt = Visitor()
        base = fmt.make_script("Krog", random.Random(0), [])
        merged = fmt.apply_ai(base, {**AI_VISITOR, "emoji": "volcano"})
        self.assertEqual(merged["emoji"], base["emoji"])

    def test_gifts_for_finders(self):
        fmt = Visitor()
        ev = visitor_event({**fmt.make_script("Krog", random.Random(0), []), **AI_VISITOR,
                            "secret_words": ["volcano", "lava"]})
        first = fmt.on_message(ev, Incoming(1, "Ana", "I love VOLCANOES so much"))
        self.assertEqual(first.react, "🎁")
        self.assertTrue(first.reply)
        self.assertIn("YOU KNOW THE MOUNTAIN FIRE!", first.say)
        second = fmt.on_message(ev, Incoming(2, "Ben", "lava lamps rule"))
        self.assertEqual(second.react, "🎁")
        self.assertIsNone(second.say)
        again = fmt.on_message(ev, Incoming(2, "Ben", "more lava"))
        self.assertNotEqual(again.react, "🎁")
        self.assertEqual(len(ev.state["finders"]), 2)
        self.assertIn("First to figure it out: **Ana**", fmt.recap(ev))
        self.assertIn("Ana", dict(fmt.panel(ev).fields)["🎁 Gifts given"])

    def test_chimes_in_after_enough_chat_and_time(self):
        fmt = Visitor()
        ev = visitor_event()
        outcomes = [fmt.on_message(ev, Incoming(i, f"u{i}", "just chatting", at=60.0)) for i in range(14)]
        self.assertFalse(any(o.improvise for o in outcomes), "too soon after arriving")
        late = fmt.on_message(ev, Incoming(50, "late", "still chatting", at=46 * 60.0))
        self.assertIsNotNone(late.improvise)
        self.assertEqual(ev.state["talks"], 1)

    def test_clues_every_three_hours(self):
        fmt = Visitor()
        ev = visitor_event()
        self.assertFalse(fmt.on_tick(ev, datetime.fromtimestamp(2 * 3600, PACIFIC)).changed)
        clue = fmt.on_tick(ev, datetime.fromtimestamp(3 * 3600 + 5, PACIFIC))
        self.assertTrue(clue.bump, "a new clue moves the panel to the bottom")
        self.assertIsNone(clue.announce, "clues stay out of chat")
        self.assertIn("1. " + ev.script["clues"][0] + " 🆕", dict(fmt.panel(ev).fields)["🔍 Clues (1/3)"])
        self.assertFalse(fmt.on_tick(ev, datetime.fromtimestamp(3 * 3600 + 30, PACIFIC)).changed)
        self.assertTrue(fmt.on_tick(ev, datetime.fromtimestamp(6 * 3600 + 5, PACIFIC)).bump)
        self.assertEqual(ev.state["clues_shown"], 2)

    def test_only_host_knows_the_secret(self):
        fmt = Visitor()
        ev = visitor_event()
        self.assertIn(ev.script["secret"], fmt.character_context(ev, "Krog"))
        self.assertNotIn(ev.script["secret"], fmt.character_context(ev, "Nyx"))


class FakeVoice:
    def __init__(self, written=None, fail=False, guest=None):
        self.written = written
        self.fail = fail
        self.guest = guest
        self.said = []
        self.improvised = []
        self.prompts = []

    async def write(self, prompt):
        self.prompts.append(prompt)
        if prompt.startswith("Invent a brand-new") and self.guest:
            return json.dumps(self.guest)
        if self.fail:
            raise RuntimeError("model down")
        return "```json\n" + json.dumps(self.written) + "\n```"

    async def say(self, channel, guest, text, reference=None):
        self.said.append((guest["name"], text, reference is not None))

    async def improvise(self, channel, guest, instruction, reference=None):
        self.improvised.append((guest["name"], instruction))


class EngineAITests(EngineBase):
    async def test_ai_written_visitor(self):
        self.voice = FakeVoice(AI_VISITOR, guest=GUEST)
        self.engine = self.make_engine()
        self.engine.voice = self.voice
        self.now = self.now.replace(hour=10)
        ev = await self.engine.start_now(CHANNEL, "visitor")
        self.assertEqual(ev.host, "Grumbleton")
        self.assertEqual(ev.script["character"]["source"], "ai")
        self.assertEqual(ev.script["source"], "ai")
        self.assertEqual(ev.script["secret"], "volcanoes")
        self.assertIn("Keeper of Lost Socks", self.voice.prompts[1], "script is written for the new guest")
        self.assertEqual(self.voice.said[0], ("Grumbleton", "KROG IS HERE. KROG BRING ROCKS.", False))
        self.assertIn("volcanoes", self.engine.character_context(CHANNEL, "Grumbleton"))
        self.assertIsNone(self.engine.character_context(999, "Grumbleton"))
        self.assertEqual(self.engine.guest_by_name("grumbleton")["title"], "Keeper of Lost Socks")
        self.assertEqual(self.engine.guest_in(CHANNEL)["name"], "Grumbleton")

        second = await self.engine.start_now(CHANNEL, "visitor")
        self.assertNotEqual(second.host, "Grumbleton", "a guest is never used twice")

        hit = await self.say(7, "anyone seen a volcano?")
        self.assertEqual(hit.reactions, ["🎁"])
        self.assertTrue(self.voice.said[-1][2], "found line replies to the finder")

    async def test_backup_script_when_ai_fails(self):
        self.engine = self.make_engine()
        self.engine.voice = FakeVoice(fail=True)
        self.now = self.now.replace(hour=10)
        ev = await self.engine.start_now(CHANNEL, "visitor")
        self.assertEqual(ev.script["source"], "backup")
        self.assertIn(ev.script["secret"], {s["secret"] for s in FALLBACK_SECRETS})

    async def test_visitor_improvises_through_voice(self):
        voice = FakeVoice(fail=True)
        self.engine = self.make_engine()
        self.engine.voice = voice
        self.now = self.now.replace(hour=10)
        await self.engine.start_now(CHANNEL, "visitor")
        self.engine.active(CHANNEL).state["last_talk"] = 0
        for i in range(12):
            await self.say(100 + i, "just talking about nothing")
        await asyncio.sleep(0)
        self.assertEqual(len(voice.improvised), 1)

    async def test_new_clue_moves_panel_down_without_chat(self):
        self.engine = self.make_engine()
        self.now = self.now.replace(hour=9, minute=30)
        ev = await self.engine.start_now(CHANNEL, "visitor")
        first_panel = ev.sticky_message_id
        await self.say(5, "hi all")
        chat_before = [s for s in self.channel.sent if isinstance(s, str)]
        self.now = self.now.replace(hour=12, minute=31)
        await self.engine.tick(CHANNEL)
        self.assertEqual(ev.state["clues_shown"], 1)
        self.assertNotEqual(ev.sticky_message_id, first_panel, "panel jumped to the bottom")
        self.assertIn(first_panel, self.channel.deleted)
        self.assertEqual([s for s in self.channel.sent if isinstance(s, str)], chat_before, "no chat message")


if __name__ == "__main__":
    unittest.main()
