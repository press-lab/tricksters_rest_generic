import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from config import load_lore_cards
from house_points import HousePointTracker, load_roster
from house_point_tools import HousePointToolService


ROOT = Path(__file__).resolve().parents[1]
ROSTER_PATH = ROOT / "house_roster.toml"


class DumbledoreHouseMappingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.tracker = HousePointTracker(
            ROSTER_PATH,
            Path(self.temp.name) / "points.sqlite3",
        )
        _, self.members = load_roster(ROSTER_PATH)
        self.cards = load_lore_cards("dumbledore_lore.toml")
        self.service = HousePointToolService(self.tracker, max_change=100)

    def tearDown(self):
        self.temp.cleanup()

    def test_shared_roster_supplies_every_verified_house_to_dumbledore(self):
        for member in self.members.values():
            with self.subTest(user_id=member.discord_user_id, house=member.house):
                context = self.service.authorize(
                    SimpleNamespace(name="Dumbledore"),
                    current_user_id=member.discord_user_id,
                    current_message_id=100,
                )

                self.assertEqual(member.name, context.verified_speaker)
                self.assertIn(
                    f"Current speaker's verified house: {member.house}.",
                    context.prompt,
                )

    def test_dumbledore_lore_contains_no_house_roster_copy(self):
        for card in self.cards:
            with self.subTest(card=card.title):
                self.assertNotIn("VERIFIED HOUSE:", card.content)
                self.assertNotIn("verified Hufflepuff", card.title)
                self.assertNotIn("verified Ravenclaw", card.title)
                self.assertNotIn("verified Gryffindor", card.title)
                self.assertNotIn("verified Slytherin", card.title)

    def test_unknown_id_remains_unverified(self):
        context = self.service.authorize(
            SimpleNamespace(name="Dumbledore"),
            current_user_id=999,
            current_message_id=101,
        )

        self.assertIsNone(context.verified_speaker)
        self.assertIn("no verified house assignment", context.prompt)


if __name__ == "__main__":
    unittest.main()
