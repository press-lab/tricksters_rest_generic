import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from house_points import HousePointTracker
from house_point_tools import HousePointToolService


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
        tracker = HousePointTracker(roster, root / "points.sqlite3")
        self.service = HousePointToolService(tracker, max_change=100)
        self.draco = SimpleNamespace(name="Draco")

    def tearDown(self):
        self.temp.cleanup()

    def test_exact_configured_id_supplies_dracos_verified_house_and_full_roster(self):
        authority = self.service.authorize(
            self.draco,
            current_user_id=42,
            current_message_id=100,
        )
        self.assertEqual("Reynaud", authority.verified_speaker)
        self.assertIn("Current speaker's verified house: Slytherin.", authority.prompt)
        self.assertIn("Reynaud (Discord ID 42): Slytherin", authority.prompt)
        self.assertIn("Pan (Discord ID 43): Gryffindor", authority.prompt)
        self.assertIn("This record is read-only", authority.prompt)
        self.assertEqual((), authority.tools)
        self.assertIsNone(authority.executor)

    def test_unknown_id_remains_unverified_but_draco_still_receives_roster(self):
        authority = self.service.authorize(
            self.draco,
            current_user_id=99,
            current_message_id=101,
        )
        self.assertIn("no verified house assignment", authority.prompt)
        self.assertIn("Pan (Discord ID 43): Gryffindor", authority.prompt)
        self.assertNotIn(
            "Current speaker's verified house: Slytherin",
            authority.prompt,
        )

    def test_non_house_character_receives_no_house_authority(self):
        authority = self.service.authorize(
            SimpleNamespace(name="Krog"),
            current_user_id=42,
            current_message_id=102,
        )
        self.assertEqual("", authority.prompt)
        self.assertEqual((), authority.tools)


if __name__ == "__main__":
    unittest.main()
