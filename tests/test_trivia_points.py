import calendar
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import trivia_points
import trivia_tools
from trivia_bank import TriviaBank
from trivia_points import Points, score_round
from trivia_tools import ToolSession

CSV = "question,answer,category\n" + "".join(f"Question number {i}?,Answer{i},General\n" for i in range(30))


def win(bank, starter, winner, hints=0):
    """Start a question as `starter` (id, name) and have `winner` answer it."""
    rnd_session = ToolSession(bank, 7, starter[0], starter[1])
    rnd_session.run("get_question", {})
    live = bank.active_round(7)
    for _ in range(hints):
        bank.add_hint(live.id)
    s = ToolSession(bank, 7, winner[0], winner[1])
    result = s.run("check_answer", {"answer": live.question.answer})
    assert result["correct"], result
    return s


class ScoringRuleTests(unittest.TestCase):
    def test_rules(self):
        self.assertEqual(score_round(1, 1, 0, None, 0)[0], 10)               # plain win, own question
        self.assertEqual(score_round(1, 2, 0, None, 0)[0], 13)               # steal
        self.assertEqual(score_round(1, 1, 1, None, 0)[0], 7)                # one hint
        self.assertEqual(score_round(1, 1, 3, None, 0)[0], 4)                # floor
        self.assertEqual(score_round(1, 1, 0, 1, 1)[:6], (12, 0, 0, 2, 0, 2))  # 2-win streak
        self.assertEqual(score_round(1, 1, 0, 1, 9)[3], 6)                   # streak bonus capped
        self.assertEqual(score_round(2, 2, 0, 1, 3)[4], 3)                   # broke a 3-streak
        self.assertEqual(score_round(2, 2, 0, 1, 2)[4], 0)                   # 2-streak isn't enough


class PointsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        p = Path(self.tmp.name) / "q.csv"
        p.write_text(CSV, encoding="utf-8")
        self.bank = TriviaBank(Path(self.tmp.name) / "t.sqlite3")
        self.bank.import_csv(p)
        self.points = Points(self.bank)
        self.saved = (list(trivia_tools.ROUND_END_LISTENERS), list(trivia_tools.WIN_DECORATORS))
        trivia_tools.ROUND_END_LISTENERS[:] = [self.points.award]
        trivia_tools.WIN_DECORATORS[:] = [lambda r: (a := self.points.award_for(r.round_id)) and a.line()]

    def tearDown(self):
        trivia_tools.ROUND_END_LISTENERS[:], trivia_tools.WIN_DECORATORS[:] = self.saved
        self.tmp.cleanup()

    def test_win_card_shows_points_and_streaks(self):
        crys, donut = (1, "Crys"), (2, "Donut")
        s = win(self.bank, crys, crys)
        self.assertIn("`+10 pts`", s.blocks[-1])
        s = win(self.bank, crys, crys)
        self.assertIn("streak x2 +2", s.blocks[-1])
        win(self.bank, crys, crys)
        s = win(self.bank, crys, donut, hints=1)          # Donut steals Crys's question, breaks her 3-streak
        self.assertIn("+13 pts (hints -3, steal +3, streak breaker +3)", s.blocks[-1])
        board = self.points.leaderboard("all")
        self.assertEqual(board[0], ("Crys", 10 + 12 + 14, 3))
        self.assertEqual(board[1], ("Donut", 13, 1))
        me = self.points.player(1)
        self.assertEqual((me["all_points"], me["best_streak"], me["all_rank"]), (36, 3, 1))

    def test_reveals_dont_break_streaks(self):
        crys = (1, "Crys")
        win(self.bank, crys, crys)
        ToolSession(self.bank, 7, 1, "Crys").run("get_question", {})
        ToolSession(self.bank, 7, 1, "Crys").run("reveal_answer")
        s = win(self.bank, crys, crys)
        self.assertIn("streak x2", s.blocks[-1])

    def test_backfill_rebuilds_history(self):
        crys, donut = (1, "Crys"), (2, "Donut")
        win(self.bank, crys, crys)
        win(self.bank, donut, crys)
        before = self.points.leaderboard("all")
        with self.bank._connect() as conn:
            conn.execute("DELETE FROM scores")
        self.bank.set_meta("scoring_version", "old")
        rebuilt = Points(self.bank)  # new version on startup -> rebuild from rounds
        self.assertEqual(rebuilt.leaderboard("all"), before)

    def test_week_start_is_monday_midnight(self):
        wed = calendar.timegm((2026, 10, 14, 15, 0, 0))
        self.assertEqual(Points(self.bank).week_start(wed), calendar.timegm((2026, 10, 12, 0, 0, 0)))
        pacific = Points(self.bank, -8)
        self.assertEqual(pacific.week_start(wed), calendar.timegm((2026, 10, 12, 8, 0, 0)))
        sunday_night_pacific = calendar.timegm((2026, 10, 19, 6, 0, 0))  # Sun 22:00 PST
        self.assertEqual(pacific.week_start(sunday_night_pacific), calendar.timegm((2026, 10, 12, 8, 0, 0)))

    @patch.object(trivia_tools, "GUESS_LIMIT", 3)
    def test_guess_limit(self):
        ToolSession(self.bank, 7, 9, "Starter").run("get_question", {})
        spammer = ToolSession(self.bank, 7, 5, "Spam", judge=lambda g, q: False)
        for guess in ("nope", "nah", "no"):
            self.assertTrue(spammer.run("check_answer", {"answer": guess})["attempt"])
        live = self.bank.active_round(7)
        result = spammer.run("check_answer", {"answer": live.question.answer})
        self.assertTrue(result.get("limited"))   # even the right answer doesn't count after 3 misses
        self.assertIsNotNone(self.bank.active_round(7))


class HostPointsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import trivia_host
        self.host = trivia_host
        self.tmp = tempfile.TemporaryDirectory()
        p = Path(self.tmp.name) / "q.csv"
        p.write_text(CSV, encoding="utf-8")
        self.bank = TriviaBank(Path(self.tmp.name) / "t.sqlite3")
        self.bank.import_csv(p)
        self.saved = (list(trivia_tools.ROUND_END_LISTENERS), list(trivia_tools.WIN_DECORATORS),
                      list(trivia_tools.LEADERBOARD_TEXT), list(trivia_tools.PLAYER_TEXT), trivia_host._points)
        self.personality = SimpleNamespace(name="Bob", system_prompt="host",
                                           response_style=SimpleNamespace(min_words=3, max_words=80))
        self.patches = [
            patch.object(trivia_host, "ENABLED", True),
            patch.object(trivia_host, "CHANNEL_IDS", frozenset()),
            patch.object(trivia_host, "_bank", self.bank),
            patch.object(trivia_host, "host_personality", return_value=self.personality),
            patch.object(trivia_host, "ask_llm", return_value="DING!"),
        ]
        for p in self.patches:
            p.start()
        trivia_host.enable_points(self.bank)

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        (trivia_tools.ROUND_END_LISTENERS[:], trivia_tools.WIN_DECORATORS[:], trivia_tools.LEADERBOARD_TEXT[:],
         trivia_tools.PLAYER_TEXT[:], self.host._points) = self.saved
        self.host._CHANNEL_SUBJECT.clear()
        self.tmp.cleanup()

    async def test_channel_win_shows_points_and_leaderboard_works(self):
        crys = SimpleNamespace(id=1, display_name="Crys")
        ToolSession(self.bank, 7, 2, "Donut").run("get_question", {})
        answer = self.bank.active_round(7).question.answer
        reply = await self.host.answer_from_channel(7, crys, answer)
        self.assertIn("`+13 pts (steal +3)`", reply)
        with patch.object(self.host, "ask_llm_with_tools", return_value="Big board!"):
            board = await self.host.respond("who's winning?", "x", self.personality, None, 7, crys)
            mine = await self.host.respond("what's my score", "x", self.personality, None, 7, crys)
        self.assertIn("🥇 **Crys**: 13 pts (1 win)", board)
        self.assertIn("This week: **13 pts**", mine)
        self.assertIn("Steals: 1", mine)

    async def test_unlimited_guesses_by_default(self):
        spam = SimpleNamespace(id=5, display_name="Spam")
        ToolSession(self.bank, 7, 2, "Donut").run("get_question", {})
        with patch.object(self.host, "_judge", return_value=False):
            for guess in ("one", "two", "three", "four", "five"):
                self.assertEqual(await self.host.respond(guess, "x", self.personality, None, 7, spam),
                                 self.host.REACT_WRONG)

    @patch.object(trivia_tools, "GUESS_LIMIT", 3)
    async def test_fourth_guess_gets_no_entry_reaction(self):
        spam = SimpleNamespace(id=5, display_name="Spam")
        ToolSession(self.bank, 7, 2, "Donut").run("get_question", {})
        with patch.object(self.host, "_judge", return_value=False):
            for guess in ("one", "two", "three"):
                self.assertEqual(await self.host.respond(guess, "x", self.personality, None, 7, spam),
                                 self.host.REACT_WRONG)
            self.assertEqual(await self.host.respond("four", "x", self.personality, None, 7, spam),
                             self.host.REACT_LIMIT)


if __name__ == "__main__":
    unittest.main()
