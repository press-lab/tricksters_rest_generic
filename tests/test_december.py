"""December dry run: the 31 visitors, winter event content, and winter trivia limited to test channels."""
import csv
import random
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, time, timezone
from itertools import combinations
from pathlib import Path

import event_cast
from event_hidden_key import HiddenKey
from event_formats import WINTER_NOTE
from event_rules import RuleOfTheDay
from event_visitor import FALLBACK_SECRETS, WINTER_SECRETS, Visitor, secret_pattern
from tests.test_events import CHANNEL, PACIFIC, EngineBase
from trivia_bank import DORMANT, WINTER_CATEGORY, TriviaBank
from trivia_tools import ToolSession

LIVE = 99  # a scheduled (live) channel id, as opposed to the December test channel
DATA = Path(__file__).resolve().parent.parent / "trivia_data"
SECTIONS = ("From your story:", "Voice contract:", "- Rhythm:", "- Words:", "- Habits:", "- Never:", "- Mood:",
            "In the tavern:", "Lines in your voice:", "Rules:", "Length:",
            "- Greeting:", "- Someone wins:", "- Someone loses:", "- Being teased:", "- Goodbye:")


def example_lines(text: str) -> list[str]:
    block = text.split("Lines in your voice:")[1].split("Rules:")[0]
    return [re.sub(r"\W+", " ", line.split(":", 1)[1]).lower().strip() for line in block.splitlines() if line.startswith("- ")]


class DecemberScheduleTests(unittest.TestCase):
    def setUp(self):
        self.entries = event_cast.load_december()
        self.by_day = {e["day"]: e for e in self.entries}

    def test_one_visitor_for_each_day_of_december(self):
        self.assertEqual([e["day"] for e in self.entries], list(range(1, 32)))

    def test_the_agreed_order(self):
        names = {day: e["name"] for day, e in self.by_day.items()}
        self.assertEqual(names[2], "Tumnus")
        self.assertEqual(names[22], "Grinch")
        self.assertEqual([names[d] for d in (23, 24, 25, 26)], ["Scrooge", "Marley", "Santa", "Scrooge"])
        self.assertEqual(names[31], "Janus")
        self.assertNotIn("scout", {n.lower() for n in names.values()}, "no Elf on the Shelf")
        self.assertEqual(len(set(names.values())), 30, "only Scrooge appears twice")

    def test_two_scrooges(self):
        miser, reformed = self.by_day[23], self.by_day[26]
        self.assertEqual((miser["title"], reformed["title"]), ("the Unredeemable", "the Reformed"))
        miser_text = event_cast.roster_file(miser).read_text(encoding="utf-8")
        happy_text = event_cast.roster_file(reformed).read_text(encoding="utf-8")
        self.assertNotEqual(event_cast.roster_file(miser), event_cast.roster_file(reformed))
        self.assertIn("Good day!", miser_text)
        self.assertIn("Spirited", miser_text)
        self.assertIn("turkey", happy_text)
        self.assertIn("morning after the three spirits", happy_text)
        self.assertEqual(event_cast.december_guest("23")["title"], "the Unredeemable")
        self.assertEqual(event_cast.december_guest("26")["title"], "the Reformed")

    def test_lookup_by_day_or_name(self):
        self.assertEqual(event_cast.december_guest("25")["name"], "Santa")
        self.assertEqual(event_cast.december_guest("santa")["day"], 25)
        self.assertIsNone(event_cast.december_guest("32"))
        self.assertIsNone(event_cast.december_guest("nobody"))
        guest = event_cast.december_guest("25")
        self.assertEqual((guest["season"], guest["kind"], guest["source"]), ("december", "fictional", "roster"))

    def test_names_are_valid_and_never_regular_characters(self):
        from config import settings

        regulars = {p.name.lower() for p in settings.personalities}
        for entry in self.entries:
            self.assertRegex(entry["name"], event_cast._NAME)
            self.assertNotIn(entry["name"].lower(), regulars)
            self.assertIn(entry["kind"], ("fictional", "original"))

    def test_every_visitor_has_a_full_voice_contract(self):
        for entry in self.entries:
            path = event_cast.roster_file(entry)
            self.assertTrue(path.exists(), f"day {entry['day']}: missing {path.name}")
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("You are"), path.name)
            for section in SECTIONS:
                self.assertIn(section, text, f"{path.name} lacks {section}")
            for leftover in ("skip it", "skip that", "(paraphrase", "no—", "keep it neutral", "Giving a hint:"):
                self.assertNotIn(leftover, text, f"{path.name} has a drafting note left in")
            guest = event_cast.roster_guest(entry)
            self.assertIn("politics or religion", guest["profile"])
            self.assertIn("Never invent a location, clue or answer", guest["profile"])
            self.assertTrue(guest["emoji"] and guest["title"], entry["name"])
            self.assertTrue(20 <= guest["max_words"] <= 120, f"{entry['name']} word limit {guest['max_words']}")

    def test_voices_are_distinct(self):
        voices = {e["day"]: example_lines(event_cast.roster_file(e).read_text(encoding="utf-8")) for e in self.entries}
        seen = {}
        for day, lines in voices.items():
            for line in lines:
                self.assertNotIn(line, seen, f"days {day} and {seen.get(line)} share an example line")
                seen[line] = day

        def trigrams(lines):
            words = " ".join(lines).split()
            return {tuple(words[i:i + 3]) for i in range(len(words) - 2)}

        grams = {day: trigrams(lines) for day, lines in voices.items()}
        for a, b in combinations(grams, 2):
            overlap = len(grams[a] & grams[b]) / max(1, min(len(grams[a]), len(grams[b])))
            self.assertLess(overlap, 0.15, f"days {a} and {b} sound too alike ({overlap:.0%})")


class WinterEventContentTests(unittest.TestCase):
    def test_winter_clues_never_give_the_secret_away(self):
        for secret in WINTER_SECRETS:
            pattern = secret_pattern(secret["secret_words"], loose=True)
            self.assertGreaterEqual(len(secret["clues"]), 3)
            for clue in secret["clues"]:
                self.assertIsNone(pattern.search(clue), f"{secret['secret']}: {clue}")

    def test_december_visitors_get_a_winter_secret_and_others_do_not(self):
        winter = Visitor().make_script("Santa", random.Random(1), [], {"season": "december"})
        self.assertIn(winter["secret"], {s["secret"] for s in WINTER_SECRETS})
        plain = Visitor().make_script("Krog", random.Random(1), [], {})
        self.assertIn(plain["secret"], {s["secret"] for s in FALLBACK_SECRETS})
        self.assertIsNone(Visitor().make_script("Krog", random.Random(1), []).get("season"))

    def test_ai_prompts_carry_the_winter_note_only_for_december(self):
        december = {"season": "december", "rule": "lava"}
        ordinary = {"rule": "lava"}
        for fmt in (Visitor(), RuleOfTheDay(), HiddenKey()):
            self.assertIn(WINTER_NOTE, fmt.ai_prompt("Santa", "profile", december, []), fmt.name)
            self.assertNotIn(WINTER_NOTE, fmt.ai_prompt("Krog", "profile", ordinary, []), fmt.name)


class TestChannelEngineTests(EngineBase):
    """The December test channel: events start only by hand, with a December visitor, and no creature."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg = replace(self.cfg, channel_ids=(LIVE,), test_channel_ids=(CHANNEL,), creature=True,
                           open_time=time(0, 0))
        self.engine = self.make_engine()
        self.now = datetime(2026, 11, 22, 0, 0, 30, tzinfo=PACIFIC)

    async def test_config_separates_live_and_test_channels(self):
        self.assertEqual(self.cfg.event_channel_ids, (LIVE, CHANNEL))
        self.assertTrue(self.cfg.is_test_only(CHANNEL))
        self.assertFalse(self.cfg.is_test_only(LIVE))
        self.assertFalse(self.cfg.is_test_only(12345))

    async def test_nothing_starts_on_its_own_in_the_test_channel(self):
        await self.engine.tick(CHANNEL)
        self.assertIsNone(self.engine.active(CHANNEL))
        self.assertEqual(self.channel.sent, [])

    async def test_calling_a_december_visitor(self):
        guest = event_cast.december_guest("25")
        ev = await self.engine.start_now(CHANNEL, "visitor", guest)
        self.assertEqual(ev.host, "Santa")
        self.assertEqual(ev.script["season"], "december")
        self.assertIn(ev.script["secret"], {s["secret"] for s in WINTER_SECRETS})
        self.assertEqual(ev.script["character"]["day"], 25)
        self.assertEqual(self.engine.guest_in(CHANNEL)["name"], "Santa")
        self.assertIsNone(self.engine.guest_by_name("Santa"), "test guests can't be named from other channels")
        await self.say(10, "hello there")
        self.assertEqual(self.engine.active(CHANNEL).state["messages"], 1, "chat still plays the event")

    async def test_no_creature_in_the_test_channel(self):
        self.assertIsNone(self.engine.creature_state(CHANNEL))
        await self.engine.start_now(CHANNEL, "rule_of_the_day", event_cast.december_guest("1"))
        self.assertIsNone(self.store.creature(CHANNEL))

    async def test_status_and_schedule_text(self):
        self.assertIn("/event december", self.engine.status_text(CHANNEL))
        text = self.engine.guests_text(CHANNEL)
        self.assertIn("**25**", text)
        self.assertIn("Santa", text)
        self.assertNotIn("Missing personality files", text)

    async def test_ordinary_guest_events_are_not_winter_themed(self):
        ev = await self.engine.start_now(CHANNEL, "visitor")
        self.assertNotIn("season", ev.script)


WINTER_CSV = """question,answer,aliases,category,subcategory,difficulty
Which reindeer has a glowing nose?,Rudolph,,Winter & Holidays,Christmas Movies & TV,easy
What do Dutch children leave in a shoe for Sinterklaas's horse?,Carrots,Hay,Winter & Holidays,Holidays Around the World,medium
At what Celsius temperature does water freeze?,0,zero,Winter & Holidays,"Snow, Ice & Winter Science",easy
"""
NORMAL_CSV = """question,answer,aliases,category,subcategory,difficulty
What is the capital of France?,Paris,,Geography,Capitals,easy
Who was the 16th US president?,Abraham Lincoln,Honest Abe,History,US History,medium
"""


class WinterTriviaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "normal.csv").write_text(NORMAL_CSV, encoding="utf-8")
        (root / "winter.csv").write_text(WINTER_CSV, encoding="utf-8")
        self.bank = TriviaBank(root / "t.sqlite3")
        self.bank.import_csv(root / "normal.csv")
        self.bank.import_csv(root / "winter.csv")
        self.assertEqual(self.bank.park_winter(), 3)
        self.bank.winter_channels = frozenset({50})

    def tearDown(self):
        self.tmp.cleanup()

    def test_winter_questions_are_invisible_to_every_other_channel(self):
        self.assertEqual(self.bank.question_count(), 2)
        self.assertEqual(self.bank.winter_count(), 3)
        self.assertNotIn(WINTER_CATEGORY, [c for c, _ in self.bank.categories()])
        self.assertIsNone(self.bank.resolve(WINTER_CATEGORY))
        for _ in range(40):
            self.assertNotEqual(self.bank.pick_question(7, None, None, None).category, WINTER_CATEGORY)

    def test_the_test_channel_only_ever_gets_winter_questions(self):
        for _ in range(40):
            q = self.bank.pick_question(50, None, None, None)
            self.assertEqual(q.category, WINTER_CATEGORY)
        asked_for_geography = self.bank.pick_question(50, "Geography", "easy", None)
        self.assertEqual(asked_for_geography.category, WINTER_CATEGORY)
        self.assertEqual(asked_for_geography.difficulty, "easy")

    def test_winter_questions_rotate_through_subtopics(self):
        last = None
        for _ in range(3):  # three questions, three subtopics
            q = self.bank.pick_question(50, None, None, None)
            if last is not None:
                self.assertNotEqual(q.subcategory, last, "never the same subtopic twice in a row")
            self.bank.start_round(50, q, 1, "x")
            last = q.subcategory

    def test_a_requested_subject_is_ignored_in_the_test_channel(self):
        session = ToolSession(self.bank, 50, 1, "Seth", request_text="give me a geography question")
        result = session.run("get_question", {"category": "Geography"})
        self.assertEqual(result["category"], WINTER_CATEGORY)
        self.assertTrue(any("winter" in block.lower() for block in session.blocks))
        other = ToolSession(self.bank, 7, 1, "Seth", request_text="give me a geography question")
        self.assertEqual(other.run("get_question", {"category": "Geography"})["category"], "Geography")

    def test_restoring_a_flagged_winter_question_keeps_it_parked(self):
        with self.bank._connect() as conn:
            qid = conn.execute("SELECT id FROM questions WHERE category = ? LIMIT 1", (WINTER_CATEGORY,)).fetchone()[0]
        self.bank.flag_question(qid, 1, "x", "bad")
        self.assertEqual(self.bank.winter_count(), 2)
        self.assertTrue(self.bank.restore_question(qid))
        self.assertEqual(self.bank.winter_count(), 3)
        self.assertEqual(self.bank.question_count(), 2, "restored winter questions stay hidden elsewhere")
        with self.bank._connect() as conn:
            self.assertEqual(conn.execute("SELECT active FROM questions WHERE id = ?", (qid,)).fetchone()[0], DORMANT)


class WinterQuestionFileTests(unittest.TestCase):
    def test_the_winter_csvs_are_clean(self):
        files = sorted(DATA.glob("winter_*.csv"))
        self.assertGreaterEqual(len(files), 10)
        seen, total = {}, 0
        for path in files:
            with open(path, newline="", encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[0], ["question", "answer", "aliases", "category", "subcategory", "difficulty"], path.name)
            for n, row in enumerate(rows[1:], 2):
                where = f"{path.name}:{n}"
                self.assertEqual(len(row), 6, where)
                question, answer, _aliases, category, subcategory, difficulty = [c.strip() for c in row]
                self.assertTrue(question and answer and subcategory, where)
                self.assertEqual(category, WINTER_CATEGORY, where)
                self.assertIn(difficulty, ("easy", "medium", "hard"), where)
                self.assertNotRegex(question + answer, r"(?i)\bhmm\b|,skip|TODO", where)
                key = re.sub(r"[^a-z0-9]+", " ", question.lower()).strip()
                self.assertNotIn(key, seen, f"{where} repeats {seen.get(key)}")
                seen[key] = where
                total += 1
        self.assertGreaterEqual(total, 700)

    def test_winter_files_avoid_politics_and_religion_terms(self):
        banned = re.compile(r"(?i)\b(election|congress|parliament|republican|democrat|pope|bible|church|"
                            r"allah|jesus|prayer)\b")
        for path in DATA.glob("winter_*.csv"):
            with open(path, newline="", encoding="utf-8-sig") as f:
                for row in list(csv.reader(f))[1:]:
                    text = row[0] + " " + row[1]
                    match = banned.search(text)
                    if match and "Christmas" not in text and "Gregorian" not in text:
                        self.fail(f"{path.name}: {match.group(0)!r} in {row[0]!r}")


if __name__ == "__main__":
    unittest.main()


class DecemberLiveSwitchTests(EngineBase):
    """With [december] live = true, December days use the December schedule and winter-only trivia."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from unittest.mock import patch
        import december_mode

        self.cfg = replace(self.cfg, open_time=time(0, 0), creature=False)
        self.engine = self.make_engine()
        self.engine._roster_dir = event_cast.ROSTER_DIR
        self.live = patch.object(december_mode, "LIVE", True)
        self.live.start()

    async def asyncTearDown(self):
        self.live.stop()
        await super().asyncTearDown()

    async def test_december_days_get_that_days_visitor(self):
        self.now = datetime(2026, 12, 25, 0, 0, 30, tzinfo=PACIFIC)
        await self.engine.tick(CHANNEL)
        ev = self.engine.active(CHANNEL)
        self.assertEqual(ev.host, "Santa")
        self.assertEqual(ev.script["season"], "december")

    async def test_november_is_untouched(self):
        self.now = datetime(2026, 11, 30, 0, 0, 30, tzinfo=PACIFIC)
        await self.engine.tick(CHANNEL)
        self.assertNotEqual(self.engine.active(CHANNEL).script["character"].get("season"), "december")

    async def test_december_starts_at_los_angeles_midnight(self):
        import december_mode

        self.assertFalse(december_mode.in_december(datetime(2026, 12, 1, 7, 59, 59, tzinfo=timezone.utc)))
        self.assertTrue(december_mode.in_december(datetime(2026, 12, 1, 8, tzinfo=timezone.utc)))
        self.assertTrue(december_mode.in_december(datetime(2027, 1, 1, 7, 59, 59, tzinfo=timezone.utc)))
        self.assertFalse(december_mode.in_december(datetime(2027, 1, 1, 8, tzinfo=timezone.utc)))

        self.now = datetime(2026, 12, 1, tzinfo=PACIFIC)
        await self.engine.tick(CHANNEL)
        self.assertEqual(self.engine.active(CHANNEL).host, "Olaf")

    async def test_december_hosts_dont_move_the_regular_rotation(self):
        self.now = datetime(2026, 12, 22, 0, 0, 30, tzinfo=PACIFIC)
        await self.engine.tick(CHANNEL)
        self.assertEqual(self.engine.active(CHANNEL).host, "Grinch")
        self.assertNotIn("Grinch", self.engine._recent_hosts(CHANNEL))

    async def test_switch_off_means_no_december(self):
        import december_mode

        self.assertFalse(december_mode.in_december(datetime(2026, 12, 25, tzinfo=PACIFIC), live=False))
        self.assertTrue(december_mode.in_december(datetime(2026, 12, 25, tzinfo=PACIFIC), live=True))
        self.assertFalse(december_mode.in_december(datetime(2027, 1, 1, tzinfo=PACIFIC), live=True))


class WinterEverywhereTests(WinterTriviaTests):
    def test_december_makes_every_channel_winter(self):
        self.bank.winter_everywhere = lambda: True
        for channel in (7, 8, 50):
            self.assertEqual(self.bank.pick_question(channel, None, None, None).category, WINTER_CATEGORY)
