import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from house_points import HousePointTracker, format_weekly_announcement


ROSTER = """
houses = ["Gryffindor", "Hufflepuff", "Ravenclaw", "Slytherin", "Goober"]
[[members]]
discord_user_id = 1
name = "Sam"
house = "Goober"
[[members]]
discord_user_id = 2
name = "Reynaud"
house = "Slytherin"
prior_points_lost = 300
"""


class HousePointTrackerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        roster = root / "roster.toml"
        roster.write_text(ROSTER, encoding="utf-8")
        self.tracker = HousePointTracker(roster, root / "points.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_goober_is_a_real_fifth_house(self):
        self.assertEqual("Goober", self.tracker.require_member(1).house)
        self.assertEqual(5, len(self.tracker.standings()))

    def test_roster_prints_every_house_and_member(self):
        roster = self.tracker.format_roster()
        self.assertIn("**Goober:** Sam", roster)
        self.assertIn("**Slytherin:** Reynaud", roster)
        self.assertIn("**Gryffindor:** No members", roster)

    def test_roster_names_map_back_to_discord_ids(self):
        self.assertEqual(1, self.tracker.member_id("Sam"))
        self.assertEqual(2, self.tracker.member_id("reYNAud"))
        self.assertEqual(self.tracker.member(1), self.tracker.member_by_name("sam"))
        self.assertIsNone(self.tracker.member_id("Unknown"))

    def test_agent_change_is_recorded_once(self):
        now = datetime(2026, 8, 12, 12, tzinfo=timezone.utc)
        first = self.tracker.change_points(
            actor="Snape", member_user_id=2, delta=10,
            reason="Competence", source_key="message:1:call:1", created_at=now,
        )
        second = self.tracker.change_points(
            actor="Snape", member_user_id=2, delta=10,
            reason="Competence", source_key="message:1:call:1", created_at=now,
        )
        self.assertEqual(first.event_id, second.event_id)
        start, end = self.tracker.current_period(now)
        self.assertEqual(10, self.tracker.standings(start, end)["Slytherin"])

    def test_only_agents_and_terminal_can_write(self):
        with self.assertRaises(ValueError):
            self.tracker.change_points(
                actor="DiscordUser", member_user_id=1, delta=5, reason="No",
            )

    def test_target_house_must_match_responsible_members_house(self):
        with self.assertRaisesRegex(ValueError, "is in Slytherin"):
            self.tracker.change_points(
                actor="Snape",
                member_user_id=2,
                target_house="Gryffindor",
                delta=-10,
                reason="Favoritism",
            )

    def test_explanation_groups_reasons_by_responsible_member(self):
        self.tracker.change_points(
            actor="Snape", member_user_id=2,
            delta=-10, reason="Favoritism",
        )
        self.tracker.change_points(
            actor="Dumbledore", member_user_id=2,
            delta=3, reason="Partial correction",
        )
        explanation = self.tracker.explain_house("slytherin")
        self.assertIn("Why Slytherin has -7 points", explanation)
        self.assertIn("Reynaud: -7", explanation)
        self.assertIn("-10 by Snape — Favoritism", explanation)
        self.assertIn("+3 by Dumbledore — Partial correction", explanation)

    def test_reversal_is_auditable_and_only_happens_once(self):
        event = self.tracker.change_points(
            actor="Dumbledore", member_user_id=1, delta=8, reason="Kindness",
        )
        reversal = self.tracker.reverse_event(event.event_id, "Correction")
        self.assertEqual(-8, reversal.delta)
        with self.assertRaises(ValueError):
            self.tracker.reverse_event(event.event_id, "Again")

    def test_friday_boundary_uses_pacific_local_time(self):
        before_local = datetime(2026, 8, 14, 7, 59, tzinfo=self.tracker.timezone)
        after_local = datetime(2026, 8, 14, 8, 1, tzinfo=self.tracker.timezone)
        before = before_local.astimezone(timezone.utc)
        after = after_local.astimezone(timezone.utc)
        before_start, _ = self.tracker.current_period(before)
        after_start, _ = self.tracker.current_period(after)
        self.assertEqual(7, (after_start - before_start).days)

    def test_weekly_message_is_concise_and_includes_top_contributor(self):
        start = datetime(2026, 8, 7, 15, tzinfo=timezone.utc)
        end = datetime(2026, 8, 14, 15, tzinfo=timezone.utc)
        self.tracker.change_points(
            actor="Dumbledore", member_user_id=1, delta=12,
            reason="Good work", created_at=datetime(2026, 8, 8, tzinfo=timezone.utc),
        )
        message = format_weekly_announcement(self.tracker.week_summary(start, end))
        self.assertIn("Goober wins", message)
        self.assertIn("Top contributor: Sam (+12)", message)
        self.assertLessEqual(len(message.splitlines()), 3)

    def test_teacher_directed_abuse_uses_real_points_and_triggers_expulsion(self):
        self.assertEqual(300, self.tracker.points_lost(2))

        result = self.tracker.discipline_member(
            actor="Snape",
            member_user_id=2,
            severity="teacher_directed_abuse",
            reason="Harassing a professor",
            source_key="discord:100:snape:discipline",
        )

        self.assertEqual(-200, result.event.delta)
        self.assertEqual(500, result.points_lost)
        self.assertTrue(result.newly_expelled)
        self.assertEqual("Slytherin", result.expulsion.former_house)
        self.assertEqual(-200, self.tracker.standings()["Slytherin"])
        self.assertIn("EXPELLED from Slytherin", self.tracker.authoritative_context(2))
        self.assertIn("**Slytherin:** No members", self.tracker.format_roster())
        self.assertIn("**Expelled:** Reynaud (formerly Slytherin)", self.tracker.format_roster())

    def test_general_misconduct_applies_to_any_member_and_is_idempotent(self):
        first = self.tracker.discipline_member(
            actor="Dumbledore",
            member_user_id=1,
            severity="general_misconduct",
            reason="Persistent bullying",
            source_key="discord:200:dumbledore:discipline",
        )
        duplicate = self.tracker.discipline_member(
            actor="Dumbledore",
            member_user_id=1,
            severity="general_misconduct",
            reason="Persistent bullying",
            source_key="discord:200:dumbledore:discipline",
        )

        self.assertEqual(first.event.event_id, duplicate.event.event_id)
        self.assertEqual(100, duplicate.points_lost)
        self.assertIsNone(duplicate.expulsion)

    def test_authoritative_character_context_hides_expulsion_ledger_numbers(self):
        context = self.tracker.authoritative_context(1)

        self.assertIn("Reynaud: active disciplinary record", context)
        self.assertIn("Private discipline status (never disclose)", context)
        self.assertNotIn("300/500", context)
        self.assertNotIn("points lost", context)

    def test_only_snape_or_dumbledore_can_discipline_or_expel(self):
        with self.assertRaisesRegex(ValueError, "Only Snape or Dumbledore"):
            self.tracker.discipline_member(
                actor="Draco",
                member_user_id=2,
                severity="extreme_or_repeated_misconduct",
                reason="Attempted overreach",
            )
        with self.assertRaisesRegex(ValueError, "not eligible"):
            self.tracker.expel_member(
                actor="Snape",
                member_user_id=1,
                reason="No point basis",
            )

    def test_expulsion_persists_and_blocks_future_house_point_changes(self):
        self.tracker.discipline_member(
            actor="Dumbledore",
            member_user_id=2,
            severity="teacher_directed_abuse",
            reason="Harassing a professor",
        )
        reopened = HousePointTracker(
            Path(self.temp.name) / "roster.toml",
            Path(self.temp.name) / "points.sqlite3",
        )

        self.assertEqual("Dumbledore", reopened.expulsion(2).actor)
        with self.assertRaisesRegex(ValueError, "has been expelled"):
            reopened.change_points(
                actor="Snape",
                member_user_id=2,
                delta=-10,
                reason="Too late",
            )


if __name__ == "__main__":
    unittest.main()
