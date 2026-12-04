import dataclasses
import random
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

import event_creature as creature
from event_engine import FORMATS, format_weight, pick_format
from event_formats import Event, Incoming, Press, ReactionIn
from event_hidden_key import HiddenKey, build_clues
from event_puzzle import SharedPuzzle, scramble, slide, solved_board
from event_raid import (
    HIT_MIN, MAX_HP, MAX_SWINGS, STAGGER_DAMAGE, SWING_REFILL_SECONDS, WEAKNESS_DAMAGE, WINDUP_EVERY,
    WINDUP_SECONDS, RaidBoss,
)
from event_rules import RuleOfTheDay
from tests.test_events import CHANNEL, PACIFIC, EngineBase, FakeMessage


def history(n: int = 12) -> list[dict]:
    return [
        {"id": 500 + i, "author_id": i, "author": f"Person{i}", "content": f"message number {i} about turtles", "hour": 8 + i}
        for i in range(n)
    ]


def event(fmt, script, now: float = 0.0) -> Event:
    return Event(1, CHANNEL, "2026-10-24", fmt.name, "Krog", script, fmt.initial_state(script, now))


class HiddenKeyTests(unittest.TestCase):
    def setUp(self):
        self.fmt = HiddenKey()
        prep = {"history": history(), "jump_base": "https://discord.com/channels/42/1/"}
        self.ev = event(self.fmt, self.fmt.make_script("Krog", random.Random(1), [], prep))
        self.key = self.ev.script["key"]
        self.wrong = next(c for c in self.ev.script["candidates"] if c != self.key)

    def test_needs_enough_history(self):
        self.assertFalse(self.fmt.available({"history": history(5)}))
        self.assertTrue(self.fmt.available({"history": history(10)}))

    def test_clues_are_true_facts(self):
        clues = build_clues({"content": "the giant turtles sleep", "author": "zed", "hour": 14})
        self.assertIn("afternoon", clues[0])
        self.assertIn("4 words", clues[1])
        self.assertIn("**Z**", clues[2])
        self.assertIn("**turtles**", clues[3])
        self.assertIn("**zed**", clues[4])

    def test_wrong_guess_crosses_off_and_limits(self):
        out = self.fmt.on_reaction(self.ev, ReactionIn(9, "Ana", self.wrong, "🔑"))
        self.assertEqual(out.react, "❌")
        self.assertIsNone(self.fmt.on_reaction(self.ev, ReactionIn(9, "Ana", self.wrong, "🔑")).react)
        self.fmt.on_reaction(self.ev, ReactionIn(9, "Ana", self.wrong, "🔑"))
        self.assertFalse(self.fmt.on_reaction(self.ev, ReactionIn(9, "Ana", self.key, "🔑")).changed,
                         "out of guesses")

    def test_ignores_other_emoji_and_messages(self):
        self.assertFalse(self.fmt.on_reaction(self.ev, ReactionIn(9, "Ana", self.key, "👍")).changed)
        self.assertFalse(self.fmt.on_reaction(self.ev, ReactionIn(9, "Ana", 123, "🔑")).changed)

    def test_finding_the_key(self):
        out = self.fmt.on_reaction(self.ev, ReactionIn(9, "Ana", self.key, "🔑"))
        self.assertEqual(out.react, "🔑")
        self.assertIn("**Ana** found the key", out.announce)
        self.assertIn("Ana", self.fmt.recap(self.ev))
        self.assertFalse(self.fmt.on_tick(self.ev, datetime.fromtimestamp(9 * 3600, PACIFIC)).changed)

    def test_deleted_key_moves_with_new_clues_and_fresh_guesses(self):
        self.fmt.on_reaction(self.ev, ReactionIn(9, "Ana", self.wrong, "🔑"))
        old_key = self.ev.script["key"]
        out = self.fmt.on_message_missing(self.ev)
        self.assertTrue(out.bump)
        current = self.ev.state["current"]
        self.assertNotIn(current["key"], (old_key, self.wrong), "never the deleted or a ruled-out message")
        self.assertEqual(self.ev.state["guesses"], {}, "everyone gets fresh guesses")
        self.assertIn(current["author"], current["clues"][-1])
        self.assertEqual(self.fmt.watched_message(self.ev), current["key"])
        self.assertIn("moved the key", self.fmt.panel(self.ev).description)
        self.assertIn(current["excerpt"], self.fmt.recap(self.ev), "the recap quotes the new message, not the deleted one")

    def test_hunt_is_off_when_nothing_is_left(self):
        for _ in range(len(self.ev.script["pool"])):
            self.fmt.on_message_missing(self.ev)
        self.assertTrue(self.ev.state["key_deleted"])
        self.assertIsNone(self.fmt.watched_message(self.ev))
        self.assertIn("hunt is off", self.fmt.panel(self.ev).description)
        self.assertIn("deleted", self.fmt.recap(self.ev))
        self.assertNotIn("some words", self.fmt.recap(self.ev))

    def test_clues_every_two_hours(self):
        self.assertFalse(self.fmt.on_tick(self.ev, datetime.fromtimestamp(3600, PACIFIC)).changed)
        clue = self.fmt.on_tick(self.ev, datetime.fromtimestamp(2 * 3600, PACIFIC))
        self.assertTrue(clue.bump)
        self.assertIsNone(clue.announce, "clues stay out of chat")
        self.assertIn("🆕", dict(self.fmt.panel(self.ev).fields)["🔍 Clues (1/5)"])


class AlwaysRoll:
    """rng stand-in: random() returns a fixed roll, randint returns the low end."""

    def __init__(self, roll):
        self.roll = roll

    def random(self):
        return self.roll

    def randint(self, low, high):
        return low


HIT, MISS, CRIT_ROLL = AlwaysRoll(0.9), AlwaysRoll(0.0), AlwaysRoll(0.2)


class RaidTests(unittest.TestCase):
    def setUp(self):
        self.fmt = RaidBoss()
        self.ev = event(self.fmt, self.fmt.make_script("Krog", random.Random(0), []))
        self.word = self.ev.script["weakness_words"][0]

    def press(self, uid, action, at, rng=HIT):
        return self.fmt.on_button(self.ev, Press(uid, f"P{uid}", action, at), rng)

    def test_rolls_hit_miss_crit(self):
        self.press(1, "attack", 10.0, HIT)
        self.assertEqual(self.ev.state["hp"], MAX_HP - HIT_MIN)
        self.press(2, "attack", 11.0, MISS)
        self.assertEqual(self.ev.state["hp"], MAX_HP - HIT_MIN, "a miss does nothing")
        self.press(3, "attack", 12.0, CRIT_ROLL)
        self.assertEqual(self.ev.state["hp"], MAX_HP - 3 * HIT_MIN, "a crit doubles")
        self.assertIn("missed", "\n".join(self.ev.state["log"]))

    def test_swings_run_out_and_refill(self):
        for i in range(MAX_SWINGS):
            self.assertIsNone(self.press(1, "attack", 10.0 + i).private, "successful swings stay quiet")
        out = self.press(1, "attack", 20.0)
        self.assertIn("Out of swings", out.private)
        hp = self.ev.state["hp"]
        self.press(1, "attack", 10.0 + SWING_REFILL_SECONDS + 1)
        self.assertLess(self.ev.state["hp"], hp, "a swing refilled after 10 minutes")

    def test_counterattack_blocked_by_defenders(self):
        for i in range(WINDUP_EVERY):
            result = self.press(i + 1, "attack", 100.0 + i)
        self.assertTrue(result.outcome.bump, "a wind-up moves the panel to the bottom")
        windup = self.ev.state["windup"]
        self.assertEqual(windup["needed"], 2)
        self.assertIn("defend", [b.action for b in self.fmt.buttons(self.ev)])
        hp = self.ev.state["hp"]
        self.press(9, "defend", 110.0)
        self.assertIsNotNone(self.ev.state["windup"], "one defender isn't enough")
        self.press(8, "defend", 111.0)
        self.assertIsNone(self.ev.state["windup"])
        self.assertEqual(self.ev.state["hp"], hp - STAGGER_DAMAGE, "blocking staggers it")

    def test_counterattack_knocks_out_and_revive(self):
        for i in range(WINDUP_EVERY):
            self.press(i % 3 + 1, "attack", 100.0 + i)
        targets = list(self.ev.state["windup"]["targets"])
        self.fmt.on_tick(self.ev, datetime.fromtimestamp(100.0 + WINDUP_SECONDS + 5, PACIFIC))
        self.assertIsNone(self.ev.state["windup"])
        later = 100.0 + WINDUP_SECONDS + 10
        out = self.press(int(targets[0]), "attack", later)
        self.assertIn("knocked out", out.private)
        self.assertIn("revive", [b.action for b in self.fmt.buttons(self.ev)])
        self.press(42, "revive", later + 1)
        self.assertTrue(any(self.ev.state["players"][t]["ko_until"] == 0 for t in targets))

    def test_enrage_at_half(self):
        self.ev.state["hp"] = MAX_HP // 2 + 5
        out = self.press(1, "attack", 10.0)
        self.assertTrue(self.ev.state["enraged"])
        self.assertIn(self.ev.script["enrage"], out.outcome.say)
        self.assertIn("ENRAGED", self.fmt.panel(self.ev).description)

    def test_weakness_crit_once_each(self):
        out = self.fmt.on_message(self.ev, Incoming(1, "Ana", f"what about {self.word}?", 5.0))
        self.assertEqual(out.react, "💥")
        self.assertIsNone(out.announce, "the weakness goes in the battle log, not chat")
        self.assertIn("weakness", "\n".join(self.ev.state["log"]))
        self.assertEqual(self.ev.state["hp"], MAX_HP - WEAKNESS_DAMAGE)
        self.assertFalse(self.fmt.on_message(self.ev, Incoming(1, "Ana", self.word, 6.0)).changed)
        self.assertEqual(self.fmt.on_message(self.ev, Incoming(2, "Ben", self.word, 7.0)).react, "💥")

    def test_defeat(self):
        self.ev.state["hp"] = 5
        self.ev.state["enraged"] = True
        result = self.press(1, "attack", 100.0)
        self.assertEqual(self.ev.state["hp"], 0)
        self.assertIn("final blow", result.outcome.say)
        self.assertEqual(self.fmt.buttons(self.ev), ())
        self.assertIn("defeated", self.fmt.recap(self.ev))

    def test_heals_when_ignored_and_clues_on_panel(self):
        self.ev.state["hp"] = 300
        self.assertTrue(self.fmt.on_tick(self.ev, datetime.fromtimestamp(3600 + 1, PACIFIC)).changed)
        self.assertGreater(self.ev.state["hp"], 300)
        clue = self.fmt.on_tick(self.ev, datetime.fromtimestamp(3 * 3600 + 1, PACIFIC))
        self.assertIsNone(clue.announce)
        self.assertEqual(self.ev.state["clues_shown"], 1)

    def test_ai_boss_validated(self):
        base = self.fmt.make_script("Krog", random.Random(0), [])
        data = {"boss": "Sir Moth", "emoji": "🦋", "description": "A moth in armor.", "weakness": "lamps",
                "weakness_words": ["lamp", "lamps", "lantern", "candle"],
                "clues": ["It stares at ceilings.", "It circles anything bright."],
                "taunts": ["Flutter.", "Dust everywhere."], "attacks": ["wing gust", "dust cloud"],
                "speech": "Moth incoming.", "enrage": "It's furious now.",
                "victory": "Squashed.", "escape": "It flew off."}
        self.assertEqual(self.fmt.apply_ai(base, data)["attacks"], ["WING GUST", "DUST CLOUD"])
        self.assertEqual(self.fmt.apply_ai(base, data)["boss"], "Sir Moth")
        with self.assertRaises(ValueError):
            self.fmt.apply_ai(base, {**data, "clues": ["It loves a lamp.", "Candles!"]})
        with self.assertRaises(ValueError, msg="longer forms of a weakness word count as leaks"):
            self.fmt.apply_ai(base, {**data, "clues": ["It stares at ceilings.", "It hates lanterned halls."]})


class PuzzleTests(unittest.TestCase):
    def test_slide_respects_edges(self):
        for size in (3, 4, 5):
            board = solved_board(size)  # gap bottom-right
            self.assertFalse(slide(board, "up"))
            self.assertFalse(slide(board, "left"))
            self.assertTrue(slide(board, "right"))
            self.assertEqual(board[-1], size * size - 1)

    def test_scramble_is_a_real_unsolved_board(self):
        for size in (3, 4, 5):
            board = scramble(random.Random(4), size)
            self.assertNotEqual(board, solved_board(size))
            self.assertEqual(sorted(board), sorted(solved_board(size)))

    def almost_solved(self, fmt, size=3):
        board = solved_board(size)
        slide(board, "right")
        return event(fmt, {"board": board, "speech": "go"})

    def test_solving_starts_a_bigger_round(self):
        fmt = SharedPuzzle()
        ev = self.almost_solved(fmt)
        result = fmt.on_button(ev, Press(1, "Ana", "left", 10.0), random.Random(0))
        self.assertIsNone(result.outcome.announce, "solving shows on the panel, not in chat")
        self.assertTrue(result.outcome.bump)
        self.assertEqual(ev.state["round"], 2)
        self.assertEqual(len(ev.state["board"]), 16, "round 2 is 4x4")
        self.assertIn("Round 2", fmt.panel(ev).description)
        self.assertIn("3x3 in 1 moves", dict(fmt.panel(ev).fields)["🏆 Solved today"])
        self.assertEqual(len(fmt.buttons(ev)), 4, "the game keeps going")

        board = solved_board(4)
        slide(board, "right")
        ev.state["board"] = board
        fmt.on_button(ev, Press(2, "Ben", "left", 20.0), random.Random(0))
        self.assertEqual(len(ev.state["board"]), 25, "round 3 is 5x5")
        board = solved_board(5)
        slide(board, "right")
        ev.state["board"] = board
        fmt.on_button(ev, Press(2, "Ben", "left", 30.0), random.Random(0))
        self.assertEqual(len(ev.state["board"]), 25, "it stays 5x5 after that")
        self.assertIn("Solved 3 time(s), up to 5x5", fmt.recap(ev))

    def test_ten_people_pressing_at_once(self):
        fmt = SharedPuzzle()
        ev = event(fmt, {"board": scramble(random.Random(5), 3), "speech": "go"})
        for i in range(10):
            fmt.on_button(ev, Press(i, f"P{i}", ("up", "down", "left", "right")[i % 4], 100.0), random.Random(0))
        self.assertEqual(sorted(ev.state["board"]), sorted(solved_board(3)), "the board is never corrupted")
        self.assertEqual(ev.state["moves"], sum(m["moves"] for m in ev.state["movers"].values()))
        self.assertIn("Last move", fmt.panel(ev).description)

    def test_press_cooldown_and_bad_move(self):
        fmt = SharedPuzzle()
        ev = event(fmt, {"board": scramble(random.Random(2)), "speech": "go"})
        moves = [m for m in ("up", "down", "left", "right") if slide(ev.state["board"][:], m)]
        self.assertTrue(fmt.on_button(ev, Press(1, "Ana", moves[0], 10.0), random.Random(0)).outcome.changed)
        mashed = fmt.on_button(ev, Press(1, "Ana", moves[0], 10.5), random.Random(0))
        self.assertFalse(mashed.outcome.changed)
        self.assertIsNone(mashed.private, "mashing is ignored silently")


class CreatureTests(unittest.TestCase):
    def setUp(self):
        self.pet = creature.hatch(random.Random(0))
        self.pet["name"] = "Pip"

    def set_need(self, need_id):
        creature.new_day(self.pet, "2026-10-24", random.Random(0))
        self.pet["today"]["need"] = need_id

    def test_good_morning_needs_three_people_before_noon(self):
        self.set_need("morning")
        creature.on_message(self.pet, Incoming(1, "Ana", "good morning!"), 9)
        creature.on_message(self.pet, Incoming(1, "Ana", "gm again"), 9)
        self.assertEqual(self.pet["today"]["progress"], 1)
        creature.on_message(self.pet, Incoming(2, "Ben", "gm"), 10)
        self.assertFalse(creature.on_message(self.pet, Incoming(3, "Cat", "good morning"), 13).changed, "too late")
        done = creature.on_message(self.pet, Incoming(3, "Cat", "Morning all"), 11)
        self.assertIsNone(done.announce)
        self.assertTrue(done.react and done.bump)
        self.assertIn("Thanks, Cat", creature.panel_field(self.pet)[1])

    def test_named_needs_require_the_name(self):
        self.set_need("fed")
        self.assertFalse(creature.on_message(self.pet, Incoming(1, "Ana", "I made soup"), 9).changed)
        self.assertTrue(creature.on_message(self.pet, Incoming(1, "Ana", "here's soup, Pip"), 9).changed)

    def test_evolves_and_sulks(self):
        self.set_need("chatty")
        self.pet["today"]["done"] = True
        self.assertIn("evolved into a **Hatchling**", creature.end_day(self.pet))
        self.assertIsNone(creature.end_day(self.pet), "a day only settles once")
        creature.new_day(self.pet, "2026-10-25", random.Random(0))
        self.assertNotEqual(self.pet["today"]["need"], "chatty")
        self.assertIn("sulking", creature.end_day(self.pet))
        self.assertEqual(self.pet["streak"], 0)
        self.assertIn("Pip the Hatchling", creature.panel_field(self.pet)[0])


class WeightTests(unittest.TestCase):
    def played(self, name, players, n):
        fmt = RuleOfTheDay() if name == "rule_of_the_day" else None
        state = {"players": {str(i): {} for i in range(players)}} if fmt else {"finders": {}, "talks": players}
        return [SimpleNamespace(format_name=name, state=state) for _ in range(n)]

    def test_popular_formats_weigh_more(self):
        from event_engine import FORMATS
        recent = self.played("rule_of_the_day", 10, 3) + self.played("visitor", 0, 3)
        self.assertGreater(format_weight(FORMATS["rule_of_the_day"], recent),
                           format_weight(FORMATS["visitor"], recent))
        self.assertEqual(format_weight(FORMATS["raid_boss"], recent), 1.5)

    def test_never_repeats_yesterday(self):
        recent = self.played("visitor", 5, 1)
        for seed in range(20):
            self.assertNotEqual(pick_format(recent, random.Random(seed)).name, "visitor")


class RosterTests(unittest.TestCase):
    def test_roster_is_valid(self):
        from config import settings
        from event_cast import _NAME, load_roster

        roster = load_roster()
        self.assertEqual(len(roster), 99)
        names = [g["name"] for g in roster]
        self.assertEqual(len(set(n.lower() for n in names)), 99, "no duplicate names")
        regulars = {p.name.lower() for p in settings.personalities}
        for guest in roster:
            self.assertRegex(guest["name"], _NAME)
            self.assertNotIn(guest["name"].lower(), regulars)
            self.assertIn(guest["kind"], ("fictional", "original"))
        kinds = [g["kind"] for g in roster]
        self.assertEqual((kinds.count("fictional"), kinds.count("original")), (87, 12))

    def test_every_roster_guest_has_a_full_voice_contract(self):
        from event_cast import load_roster, roster_file, roster_guest

        sections = ("Voice contract:", "- Rhythm:", "- Words:", "- Habits:", "- Never:", "- Mood:",
                    "In the tavern:", "Lines in your voice:", "Rules:", "Length:")
        lines = ("- Greeting:", "- Someone wins:", "- Someone loses:", "- Being teased:", "- Goodbye:")
        for entry in load_roster():
            path = roster_file(entry)
            self.assertTrue(path.exists(), f"missing {path.name}")
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("You are"), path.name)
            story = "Your story (original):" if entry["kind"] == "original" else "From your story:"
            for section in (story, *sections, *lines):
                self.assertIn(section, text, f"{path.name} lacks {section}")
            for leftover in ("skip it", "skip that", "(paraphrase", "no—", "keep it neutral"):
                self.assertNotIn(leftover, text, f"{path.name} has a drafting note left in")
            guest = roster_guest(entry)
            self.assertIn("politics or religion", guest["profile"])
            self.assertNotIn("short and playful", guest["profile"], "no shared tone that flattens voices")
            self.assertIn("Never invent a location, clue or answer", guest["profile"])
            self.assertNotIn("Giving a hint:", text, "example hints made guests invent fake clues")
            self.assertTrue(guest["emoji"] and guest["title"], entry["name"])
            self.assertTrue(20 <= guest["max_words"] <= 120, f"{entry['name']} word limit {guest['max_words']}")

    def test_voices_are_distinct(self):
        import re as _re
        from itertools import combinations
        from event_cast import load_roster, roster_file

        def example_lines(text):
            block = text.split("Lines in your voice:")[1].split("Rules:")[0]
            return [_re.sub(r"\W+", " ", line.split(":", 1)[1]).lower().strip()
                    for line in block.splitlines() if line.startswith("- ")]

        def trigrams(lines):
            words = " ".join(lines).split()
            return {tuple(words[i:i + 3]) for i in range(len(words) - 2)}

        voices = {e["name"]: example_lines(roster_file(e).read_text(encoding="utf-8")) for e in load_roster()}
        seen = {}
        for name, lines in voices.items():
            for line in lines:
                self.assertNotIn(line, seen, f"{name} and {seen.get(line)} share an example line")
                seen[line] = name
        grams = {name: trigrams(lines) for name, lines in voices.items()}
        for a, b in combinations(grams, 2):
            overlap = len(grams[a] & grams[b]) / max(1, min(len(grams[a]), len(grams[b])))
            self.assertLess(overlap, 0.15, f"{a} and {b} sound too alike ({overlap:.0%} shared phrasing)")



class FakeResponse:
    def __init__(self):
        self.edited = None
        self.private = None

    async def edit_message(self, content=None, embed=None, view=None):
        self.edited = (embed, view)

    async def send_message(self, text, ephemeral=False):
        self.private = text

    async def defer(self):
        pass


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, text, ephemeral=False):
        self.sent.append(text)


class EngineFeatureTests(EngineBase):
    def interaction(self, action, message_id, user_id=1):
        return SimpleNamespace(
            data={"custom_id": f"event:{action}"}, channel_id=CHANNEL, channel=self.channel,
            user=SimpleNamespace(id=user_id, display_name=f"user{user_id}"),
            message=SimpleNamespace(id=message_id), response=FakeResponse(), followup=FakeFollowup(),
            created_at=None,
        )

    async def test_raid_button_updates_panel_in_place(self):
        self.now = self.now.replace(hour=10)
        ev = await self.engine.start_now(CHANNEL, "raid_boss")
        self.assertIsNotNone(self.channel.views[-1], "panel has an Attack button")
        chat_before = [s for s in self.channel.sent if isinstance(s, str)]
        presses = []
        for _ in range(5):
            inter = self.interaction("attack", ev.sticky_message_id)
            self.assertTrue(await self.engine.handle_interaction(inter))
            presses.append(inter)
        self.assertIsNotNone(presses[0].response.edited, "the panel updates in place")
        self.assertEqual(presses[0].followup.sent, [], "successful swings send nothing private")
        self.assertIn("Out of swings", presses[3].followup.sent[0])
        self.assertEqual(presses[4].followup.sent, [], "repeat warnings are held back")
        self.assertLess(ev.state["hp"], 600)
        self.assertEqual([s for s in self.channel.sent if isinstance(s, str)], chat_before, "no chat messages")

    async def test_status_through_the_day(self):
        early = self.engine.status_text(CHANNEL)
        self.assertIn("closed now", early)
        self.assertIn("next one starts at 9:00 AM", early)

        self.now = self.now.replace(hour=9, minute=0, second=20)
        self.assertIn("should start within", self.engine.status_text(CHANNEL))
        self.now = self.now.replace(hour=10)
        self.assertIn("came online too late", self.engine.status_text(CHANNEL))

        ev = await self.engine.start_now(CHANNEL, "raid_boss")
        running = self.engine.status_text(CHANNEL)
        self.assertIn("**Running:** Raid boss", running)
        self.assertIn(f"https://discord.com/channels/42/{CHANNEL}/{ev.sticky_message_id}", running)
        self.assertIn("Creature:", running)
        self.assertIn("Recent events", running)

        await self.engine.end_now(CHANNEL)
        ended = self.engine.status_text(CHANNEL)
        self.assertIn("already ended", ended)
        self.assertIn("/event start", ended)

    async def test_guests_rotate_in_order_and_repeat(self):
        from event_cast import load_roster, rotation

        small = load_roster()[:3]
        self.engine._roster = lambda: small
        order = [g["name"] for g in rotation(small)]
        self.now = self.now.replace(hour=10)
        hosts = []
        for _ in range(4):
            ev = await self.engine.start_now(CHANNEL, "rule_of_the_day")
            self.assertEqual(ev.script["character"]["source"], "roster")
            self.assertIn("Voice contract:", ev.script["character"]["profile"])
            hosts.append(ev.host)
        self.assertEqual(hosts, order + order[:1], "goes through the rotation, then starts again")

    async def test_falls_back_when_no_roster_guest_loads(self):
        self.now = self.now.replace(hour=10)
        ev = await self.engine.start_now(CHANNEL, "rule_of_the_day")
        self.assertEqual(ev.script["character"]["source"], "backup")
        self.assertNotEqual(ev.host.lower(), "krog")

    async def test_every_event_type_resumes_after_a_restart(self):
        from event_engine import FORMATS

        self.now = self.now.replace(hour=10)
        for name in FORMATS:
            if name == "hidden_key":
                continue
            ev = await self.engine.start_now(CHANNEL, name)
            ev.state["_restart_marker"] = name
            self.store.save(ev)
            panel = ev.sticky_message_id

            self.engine = self.make_engine()  # a fresh bot process reading the same saved state
            resumed = self.engine.active(CHANNEL)
            self.assertEqual((resumed.id, resumed.format_name, resumed.host), (ev.id, name, ev.host))
            self.assertEqual(resumed.state["_restart_marker"], name, f"{name} kept its progress")
            self.assertEqual(resumed.sticky_message_id, panel, f"{name} kept its panel")
            await self.engine.tick(CHANNEL)
            self.assertEqual(self.engine.active(CHANNEL).id, ev.id, f"{name} wasn't replaced by a new event")

    async def test_restart_after_midnight_closes_old_day_and_waits(self):
        from datetime import time as clock_time

        self.cfg = dataclasses.replace(self.cfg, open_time=clock_time(0, 0))
        self.engine = self.make_engine()
        self.now = datetime(2026, 10, 29, 16, 0, tzinfo=PACIFIC)
        ev = await self.engine.start_now(CHANNEL, "visitor")
        self.engine = self.make_engine()
        self.now = datetime(2026, 10, 30, 8, 0, tzinfo=PACIFIC)  # bot was off over midnight
        await self.engine.tick(CHANNEL)
        self.assertIsNone(self.engine.active(CHANNEL), "yesterday's event closed, no new one mid-morning")
        self.assertTrue(any(isinstance(s, str) and s.startswith("🌙") for s in self.channel.sent), "recap posted")
        self.assertEqual(self.store.recent(CHANNEL, 1)[0].id, ev.id)

    async def test_late_start_up_waits_for_midnight(self):
        from datetime import time as clock_time

        self.engine.cfg = dataclasses.replace(self.cfg, open_time=clock_time(0, 0))
        self.now = datetime(2026, 10, 29, 16, 7, tzinfo=PACIFIC)
        await self.engine.tick(CHANNEL)
        self.assertIsNone(self.engine.active(CHANNEL), "no event when the bot starts mid-day")
        self.assertIn("came online too late", self.engine.status_text(CHANNEL))
        self.now = datetime(2026, 10, 30, 0, 0, 20, tzinfo=PACIFIC)
        await self.engine.tick(CHANNEL)
        self.assertIsNotNone(self.engine.active(CHANNEL), "starts at midnight")

    async def test_turned_off_formats_stay_out_of_rotation(self):
        self.engine.cfg = dataclasses.replace(self.cfg, disabled_formats=frozenset({"raid_boss", "shared_puzzle"}))
        self.now = self.now.replace(hour=10)
        for seed in range(12):
            self.engine._rng = random.Random(seed)
            ev = await self.engine.start_now(CHANNEL)
            self.assertNotIn(ev.format_name, ("raid_boss", "shared_puzzle"))
        ev = await self.engine.start_now(CHANNEL, "raid_boss")
        self.assertEqual(ev.format_name, "raid_boss", "still startable by hand for testing")
        self.assertIn("Turned off (not in the daily rotation): Raid boss, Shared puzzle", self.engine.status_text(CHANNEL))

    async def test_only_listed_admins(self):
        manager = SimpleNamespace(id=5, guild_permissions=SimpleNamespace(manage_guild=True, administrator=False))
        member = SimpleNamespace(id=6, guild_permissions=SimpleNamespace(manage_guild=False, administrator=False))
        self.assertTrue(self.engine.is_admin(manager), "no list: anyone with Manage Server")
        self.assertFalse(self.engine.is_admin(member))
        self.engine.cfg = dataclasses.replace(self.cfg, admin_user_ids=frozenset({334192594953437186}))
        self.assertFalse(self.engine.is_admin(manager), "with a list, Manage Server isn't enough")
        self.assertTrue(self.engine.is_admin(SimpleNamespace(id=334192594953437186)))

    async def test_guests_command(self):
        from event_cast import load_roster, rotation

        self.engine._roster = load_roster
        text = self.engine.guests_text(CHANNEL)
        self.assertIn("**Rotation:** 99 guests in a fixed order", text)
        self.assertIn("Next up is #1.", text)
        self.assertNotIn("Missing personality files", text)
        self.assertIn(rotation(load_roster())[0]["name"], text)
        self.now = self.now.replace(hour=10)
        ev = await self.engine.start_now(CHANNEL, "rule_of_the_day")
        text = self.engine.guests_text(CHANNEL)
        self.assertIn("Past guests here", text)
        self.assertIn(ev.host, text)

    async def test_debug_for_every_format(self):
        from event_engine import FORMATS
        self.assertIn("No event", self.engine.debug_text(CHANNEL))
        self.now = self.now.replace(hour=10)
        for name in FORMATS:
            if name == "hidden_key":
                continue
            await self.engine.start_now(CHANNEL, name)
            text = self.engine.debug_text(CHANNEL)
            self.assertIn(FORMATS[name].label, text)
            self.assertIn("Creature:", text)
        self.assertIn("Weakness", (await self.engine.start_now(CHANNEL, "raid_boss")) and self.engine.debug_text(CHANNEL))

    async def test_other_buttons_are_ignored(self):
        inter = self.interaction("x", 1)
        inter.data = {"custom_id": "trivia:skip"}
        self.assertFalse(await self.engine.handle_interaction(inter))

    async def test_hidden_key_from_yesterdays_messages(self):
        yesterday = datetime(2026, 10, 23, 15, 0, tzinfo=PACIFIC)
        for i in range(12):
            author = SimpleNamespace(id=i, display_name=f"Person{i}", bot=False)
            msg = FakeMessage(700 + i, self.channel, f"some words here {i}", author)
            msg.created_at = yesterday + timedelta(minutes=i)
            self.channel.past.append(msg)
        self.now = datetime(2026, 10, 24, 10, 0, tzinfo=PACIFIC)
        ev = await self.engine.start_now(CHANNEL, "hidden_key")
        self.assertIn(ev.script["key"], range(700, 712))
        self.assertTrue(ev.script["jump"].startswith("https://discord.com/channels/42/"))
        debug = self.engine.debug_text(CHANNEL)
        self.assertIn(f"https://discord.com/channels/42/{CHANNEL}/{ev.script['key']}", debug)
        self.assertIn("Not found yet", debug)
        await self.engine.handle_reaction(CHANNEL, ev.script["key"], 5, "Ana", "🔑")
        self.assertEqual(ev.state["found_by"], "Ana")
        self.assertTrue(any(isinstance(s, str) and "found the key" in s for s in self.channel.sent))

        panel_id = ev.sticky_message_id
        sent_count = len(self.channel.sent)
        # A solved hunt still updates its existing panel, but never bumps it.
        for _ in range(self.cfg.sticky_min_messages):
            await self.say(9, "ordinary channel conversation")
        self.clock += 601
        await self.engine.tick(CHANNEL)
        self.assertEqual(ev.sticky_message_id, panel_id)
        self.assertIn(panel_id, self.channel.edits)
        self.assertEqual(len(self.channel.sent), sent_count)

        # Saved completion must also suppress reposts after a restart.
        self.engine = self.make_engine()
        self.channel.gone.add(ev.script["key"])
        for _ in range(self.cfg.sticky_min_messages):
            await self.say(9, "ordinary channel conversation")
        self.clock += 601
        await self.engine.tick(CHANNEL)
        restored = self.engine.active(CHANNEL)
        self.assertEqual(restored.sticky_message_id, panel_id)
        self.assertEqual(len(self.channel.sent), sent_count)
        self.assertIsNone(FORMATS["hidden_key"].watched_message(restored))
        self.assertIn("hunt is complete", FORMATS["hidden_key"].character_context(restored, restored.host))

        # A missing completed panel must not be recreated either.
        restored.sticky_message_id = None
        await self.engine.tick(CHANNEL)
        self.assertEqual(len(self.channel.sent), sent_count)

    async def test_deleted_key_message_moves_the_key(self):
        yesterday = datetime(2026, 10, 23, 15, 0, tzinfo=PACIFIC)
        for i in range(12):
            author = SimpleNamespace(id=i, display_name=f"Person{i}", bot=False)
            msg = FakeMessage(700 + i, self.channel, f"some words here {i}", author)
            msg.created_at = yesterday + timedelta(minutes=i)
            self.channel.past.append(msg)
        self.now = datetime(2026, 10, 24, 10, 0, tzinfo=PACIFIC)
        ev = await self.engine.start_now(CHANNEL, "hidden_key")
        first_key = ev.script["key"]
        self.channel.gone.add(first_key)
        self.clock += 601
        await self.engine.tick(CHANNEL)
        new_key = ev.state["current"]["key"]
        self.assertNotEqual(new_key, first_key, "the key moved to another message")
        self.assertIn(new_key, ev.script["candidates"])
        await self.engine.handle_reaction(CHANNEL, first_key, 5, "Ana", "🔑")
        self.assertIsNone(ev.state["found_by"], "the deleted message no longer holds the key")
        await self.engine.handle_reaction(CHANNEL, new_key, 5, "Ana", "🔑")
        self.assertEqual(ev.state["found_by"], "Ana")

    async def test_hidden_key_unavailable_without_history(self):
        self.now = self.now.replace(hour=10)
        self.assertIsNone(await self.engine.start_now(CHANNEL, "hidden_key"))

    async def test_creature_lives_across_days(self):
        self.now = self.now.replace(hour=9, minute=5)
        await self.engine.start_now(CHANNEL, "shared_puzzle")
        pet = self.engine.creature_state(CHANNEL)
        pet["today"]["need"] = "morning"
        for uid in (1, 2, 3):
            await self.say(uid, "good morning")
        self.assertTrue(pet["today"]["done"])
        self.assertFalse(any(isinstance(s, str) and "happy" in s for s in self.channel.sent), "no chat message")
        self.now = datetime(2026, 10, 25, 0, 5, tzinfo=PACIFIC)
        await self.engine.tick(CHANNEL)
        self.assertIn("evolved", self.channel.sent[-1])
        self.assertEqual(self.store.creature(CHANNEL)["fed_days"], 1)


if __name__ == "__main__":
    unittest.main()
