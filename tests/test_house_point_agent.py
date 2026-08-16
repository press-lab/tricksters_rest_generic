import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from house_points import HousePointTracker
from house_point_tools import HousePointToolService


ROSTER = """
houses = ["Gryffindor", "Hufflepuff", "Ravenclaw", "Slytherin", "Goober"]
[[members]]
discord_user_id = 1
name = "Sam"
house = "Goober"
prior_points_lost = 300
"""


class HousePointAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        roster = root / "roster.toml"
        roster.write_text(ROSTER, encoding="utf-8")
        self.tracker = HousePointTracker(roster, root / "points.sqlite3")
        self.author = SimpleNamespace(id=1, display_name="Sam")
        self.service = HousePointToolService(self.tracker, max_change=100)

    def tearDown(self):
        self.temp.cleanup()

    def test_all_house_characters_share_the_tracker_membership_lookup(self):
        expected = self.tracker.member(1)

        for character_name in ("Snape", "Dumbledore", "Draco"):
            with self.subTest(character=character_name):
                resolved = self.service.resolve_member(
                    SimpleNamespace(name=character_name),
                    1,
                )
                self.assertIs(expected, resolved)

    def test_snape_gets_real_point_tool_and_records_change(self):
        context = self.service.authorize(
            SimpleNamespace(name="Snape"),
            current_user_id=self.author.id,
            current_message_id=99,
        )
        self.assertEqual("change_house_points", context.tools[0]["name"])
        result = context.executor(
                "change_house_points",
                {"member_user_id": 1, "points": 7, "reason": "Persistence"},
                "call-1",
            )
        self.assertIn("SUCCESS", result)
        self.assertEqual(7, self.tracker.standings()["Goober"])

    def test_non_point_character_gets_no_authority_or_tool(self):
        context = self.service.authorize(
            SimpleNamespace(name="Krog"),
            current_user_id=self.author.id,
            current_message_id=100,
        )
        self.assertEqual("", context.prompt)
        self.assertEqual((), context.tools)

    def test_no_discord_turn_means_no_agent_mutation_tool(self):
        context = self.service.authorize(
            SimpleNamespace(name="Dumbledore"),
            current_user_id=None,
            current_message_id=None,
        )
        self.assertEqual((), context.tools)
        self.assertIn("AUTHORITATIVE HOUSE RECORD", context.prompt)

    def test_dumbledore_can_discipline_and_expel_through_real_point_tracker(self):
        context = self.service.authorize(
            SimpleNamespace(name="Dumbledore"),
            current_user_id=self.author.id,
            current_message_id=101,
        )
        tool_names = {tool["name"] for tool in context.tools}
        self.assertIn("discipline_house_member", tool_names)
        result = context.executor(
                "discipline_house_member",
                {
                    "member_user_id": 1,
                    "severity": "teacher_directed_abuse",
                    "reason": "Harassing a professor",
                },
                "call-discipline",
            )

        self.assertIn("expelled them from Goober", result)
        self.assertEqual(-200, self.tracker.standings()["Goober"])
        self.assertIsNotNone(self.tracker.expulsion(1))

    def test_discipline_tool_classifies_persistent_sexualized_flirting_as_harassment(self):
        context = self.service.authorize(
            SimpleNamespace(name="Snape"),
            current_user_id=self.author.id,
            current_message_id=103,
        )
        discipline_tool = next(
                tool for tool in context.tools if tool["name"] == "discipline_house_member"
            )
        description = discipline_tool["description"]
        result = context.executor(
                "discipline_house_member",
                {
                    "member_user_id": 1,
                    "severity": "general_misconduct",
                    "reason": "Persistent sexualized flirting after a refusal",
                },
                "call-warning",
            )

        self.assertIn("persistent flirting aimed at a teacher after a refusal", description)
        self.assertIn("continued misconduct risks expulsion", description)
        self.assertIn("Never disclose the numerical threshold", description)
        self.assertNotIn("400/500", result)
        self.assertNotIn("Expulsion progress", result)
        self.assertIn("They have not been expelled", result)
        self.assertIn("REQUIRED RESPONSE: explicitly warn", result)
        self.assertIn("Never mention the numerical expulsion threshold", result)

    def test_discipline_cannot_target_someone_other_than_current_speaker(self):
        context = self.service.authorize(
            SimpleNamespace(name="Snape"),
            current_user_id=self.author.id,
            current_message_id=102,
        )
        with self.assertRaisesRegex(ValueError, "only the verified author"):
            context.executor(
                "discipline_house_member",
                {
                    "member_user_id": 999,
                    "severity": "general_misconduct",
                    "reason": "A third-party accusation",
                },
                "call-wrong-target",
            )


if __name__ == "__main__":
    unittest.main()
