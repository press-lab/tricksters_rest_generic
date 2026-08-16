import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bot
from config import load_lore_cards
from house_points import HousePointTracker, load_roster
from lore import get_speaker_card, get_triggered_cards


ROOT = Path(__file__).resolve().parents[1]
ROSTER_PATH = ROOT / "house_roster.toml"


class SnapeHouseMappingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.tracker = HousePointTracker(
            ROSTER_PATH,
            Path(self.temp.name) / "points.sqlite3",
        )
        _, self.members = load_roster(ROSTER_PATH)
        self.cards = load_lore_cards("snape_lore.toml")

    def tearDown(self):
        self.temp.cleanup()

    def test_shared_roster_supplies_every_verified_house_to_snape(self):
        for member in self.members.values():
            with self.subTest(user_id=member.discord_user_id, house=member.house):
                author = SimpleNamespace(
                    id=member.discord_user_id,
                    display_name="Untrusted display name",
                )
                with patch.object(bot, "house_point_tracker", self.tracker):
                    context = bot.attach_house_point_authority(
                        None,
                        SimpleNamespace(name="Snape"),
                        current_author=author,
                        current_message_id=100,
                    )

                self.assertEqual(member.name, context.verified_speaker)
                self.assertIn(
                    f"Current speaker's verified house: {member.house}.",
                    context.authority,
                )

    def test_named_members_round_trip_to_their_discord_ids(self):
        expected = {
            "Shaggy": 523596074615701506,
            "Phoebe Boofay": 679319197691543572,
        }
        for name, user_id in expected.items():
            with self.subTest(name=name):
                self.assertEqual(user_id, self.tracker.member_id(name))
                self.assertEqual(name, self.tracker.member(user_id).name)

    def test_snape_lore_contains_no_house_roster_copy(self):
        for card in self.cards:
            with self.subTest(card=card.title):
                self.assertNotIn("VERIFIED HOUSE:", card.content)
                self.assertNotIn("verified Hufflepuff", card.title)
                self.assertNotIn("verified Ravenclaw", card.title)
                self.assertNotIn("verified Gryffindor", card.title)
                self.assertNotIn("verified Slytherin", card.title)

    def test_snape_retains_stars_completed_punishment_lore(self):
        speaker_card = get_speaker_card(1356773493600944230, self.cards)
        self.assertIsNotNone(speaker_card)
        self.assertIn("Snape has forgiven Star", speaker_card.content)
        self.assertIn("I shall not goon at Snape", speaker_card.content)
        self.assertIn("one thousand times", speaker_card.content)

        public_cards = get_triggered_cards(
            "Has Snape forgiven Lady Starglitter?", self.cards
        )
        self.assertEqual(1, len(public_cards))
        self.assertEqual(
            "Star's completed lines and Snape's forgiveness", public_cards[0].title
        )
        self.assertIn("The old matter is closed", public_cards[0].content)
        self.assertIn("new misconduct", public_cards[0].content)

    def test_unknown_id_remains_unverified(self):
        with patch.object(bot, "house_point_tracker", self.tracker):
            context = bot.attach_house_point_authority(
                None,
                SimpleNamespace(name="Snape"),
                current_author=SimpleNamespace(id=999, display_name="Slytherin"),
                current_message_id=101,
            )

        self.assertIsNone(context.verified_speaker)
        self.assertIn("no verified house assignment", context.authority)


if __name__ == "__main__":
    unittest.main()
