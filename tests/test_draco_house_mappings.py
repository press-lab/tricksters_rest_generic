import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bot
from house_points import HousePointTracker


ROSTER = """
houses = ["Gryffindor", "Slytherin"]
[[members]]
discord_user_id = 42
name = "Reynaud"
house = "Slytherin"
[[members]]
discord_user_id = 43
name = "Pan"
house = "Gryffindor"
"""


class DracoHouseMappingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        roster = root / "roster.toml"
        roster.write_text(ROSTER, encoding="utf-8")
        self.tracker = HousePointTracker(roster, root / "points.sqlite3")
        self.draco = SimpleNamespace(name="Draco")

    def tearDown(self):
        self.temp.cleanup()

    def test_exact_configured_id_supplies_dracos_verified_house_and_full_roster(self):
        author = SimpleNamespace(id=42, display_name="Definitely Gryffindor")

        with patch.object(bot, "house_point_tracker", self.tracker):
            context = bot.attach_house_point_authority(
                None,
                self.draco,
                current_author=author,
                current_message_id=100,
            )

        self.assertEqual("Reynaud", context.verified_speaker)
        self.assertIn("Current speaker's verified house: Slytherin.", context.authority)
        self.assertIn("Reynaud (Discord ID 42): Slytherin", context.authority)
        self.assertIn("Pan (Discord ID 43): Gryffindor", context.authority)
        self.assertIn("This record is read-only", context.authority)
        self.assertEqual((), context.agent_tools)
        self.assertIsNone(context.execute_agent_tool)

    def test_unknown_id_remains_unverified_but_draco_still_receives_roster(self):
        author = SimpleNamespace(id=99, display_name="Slytherin")

        with patch.object(bot, "house_point_tracker", self.tracker):
            context = bot.attach_house_point_authority(
                None,
                self.draco,
                current_author=author,
                current_message_id=101,
            )

        self.assertIn("no verified house assignment", context.authority)
        self.assertIn("Pan (Discord ID 43): Gryffindor", context.authority)
        self.assertNotIn("Current speaker's verified house: Slytherin", context.authority)

    def test_non_house_character_receives_no_house_authority(self):
        context = SimpleNamespace()
        krog = SimpleNamespace(name="Krog")

        with patch.object(bot, "house_point_tracker", self.tracker):
            result = bot.attach_house_point_authority(
                context,
                krog,
                current_author=SimpleNamespace(id=42),
                current_message_id=102,
            )

        self.assertIs(context, result)


if __name__ == "__main__":
    unittest.main()
