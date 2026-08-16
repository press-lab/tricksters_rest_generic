import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bot
from config import load_lore_cards
from house_points import HousePointTracker, load_roster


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

    def tearDown(self):
        self.temp.cleanup()

    def test_shared_roster_supplies_every_verified_house_to_dumbledore(self):
        for member in self.members.values():
            with self.subTest(user_id=member.discord_user_id, house=member.house):
                author = SimpleNamespace(
                    id=member.discord_user_id,
                    display_name="Untrusted display name",
                )
                with patch.object(bot, "house_point_tracker", self.tracker):
                    context = bot.attach_house_point_authority(
                        None,
                        SimpleNamespace(name="Dumbledore"),
                        current_author=author,
                        current_message_id=100,
                    )

                self.assertEqual(member.name, context.verified_speaker)
                self.assertIn(
                    f"Current speaker's verified house: {member.house}.",
                    context.authority,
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
        with patch.object(bot, "house_point_tracker", self.tracker):
            context = bot.attach_house_point_authority(
                None,
                SimpleNamespace(name="Dumbledore"),
                current_author=SimpleNamespace(id=999, display_name="Ravenclaw"),
                current_message_id=101,
            )

        self.assertIsNone(context.verified_speaker)
        self.assertIn("no verified house assignment", context.authority)


if __name__ == "__main__":
    unittest.main()
