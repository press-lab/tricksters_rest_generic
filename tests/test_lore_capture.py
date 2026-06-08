import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import lore
from config import LoreCard


class LoreCaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.personalities_dir = Path(self.tmpdir.name)

    def _settings_for(self, personality):
        return SimpleNamespace(personalities=(personality,))

    def _personality(self, lore_cards=()):
        return SimpleNamespace(
            name="Krog",
            lore_cards_file="krog_lore.toml",
            lore_cards=lore_cards,
        )

    def test_capture_parses_operation_and_escaped_quotes(self):
        response = (
            'Answer.<lore operation="UPDATE" title="BirdyRae Canon" '
            'triggers="engaged, soup spoon" '
            'content="Human said &quot;yes&quot; to Krog."/>'
        )
        proposals = lore.parse_extraction_response(response)
        self.assertEqual("UPDATE", proposals[0]["operation"])
        self.assertEqual('Human said "yes" to Krog.', proposals[0]["content"])

    def test_strip_and_store_writes_lore_immediately(self):
        personality = self._personality()
        response = (
            'Krog understands.<lore title="Soup Law" '
            'triggers="soup law" content="Good soup means good soul."/>'
        )
        with (
            patch("config.settings", self._settings_for(personality)),
            patch("config.PERSONALITIES_DIR", self.personalities_dir),
        ):
            cleaned = lore.strip_and_store(response, "Krog")

        self.assertEqual("Krog understands.", cleaned)
        with (self.personalities_dir / "krog_lore.toml").open("rb") as card_file:
            cards = tomllib.load(card_file)["cards"]
        self.assertEqual("Soup Law", cards[0]["title"])
        self.assertEqual("Good soup means good soul.", personality.lore_cards[0].content)

    def test_user_profile_extraction_defaults_to_speaker_only(self):
        response = '<lore title="Reynaud" triggers="reynaud, 334192594953437186" content="Builder."/>'
        proposals = lore.parse_extraction_response(response, default_speaker_only=True)
        self.assertTrue(proposals[0]["speaker_only"])

    def test_existing_card_title_updates_without_duplicate(self):
        path = self.personalities_dir / "krog_lore.toml"
        path.write_text(
            '[[cards]]\n'
            'title = "BirdyRae Canon"\n'
            'triggers = ["engaged"]\n'
            'content = "Krog is engaged."\n',
            encoding="utf-8",
        )
        existing = LoreCard(
            title="BirdyRae Canon",
            triggers=("engaged",),
            content="Krog is engaged.",
        )
        personality = self._personality(lore_cards=(existing,))
        with (
            patch("config.settings", self._settings_for(personality)),
            patch("config.PERSONALITIES_DIR", self.personalities_dir),
        ):
            stored = lore.store_proposals(
                [{
                    "operation": "CREATE",
                    "title": "birdyrae canon",
                    "triggers": ["soup spoon"],
                    "content": "BirdyRae gets the big spoon.",
                }],
                "Krog",
            )

        self.assertEqual(1, stored)
        with path.open("rb") as card_file:
            cards = tomllib.load(card_file)["cards"]
        self.assertEqual(1, len(cards))
        self.assertEqual("BirdyRae Canon", cards[0]["title"])
        self.assertEqual(
            "Krog is engaged.\nBirdyRae gets the big spoon.",
            cards[0]["content"],
        )
        self.assertEqual(cards[0]["content"], personality.lore_cards[0].content)

    def test_duplicate_existing_content_is_unchanged(self):
        path = self.personalities_dir / "krog_lore.toml"
        path.write_text(
            '[[cards]]\n'
            'title = "Soup Law"\n'
            'triggers = ["soup law"]\n'
            'content = "Good soup means good soul."\n',
            encoding="utf-8",
        )
        personality = self._personality()
        proposal = {
            "operation": "CREATE",
            "title": "Soup Law",
            "triggers": ["soup law"],
            "content": "Good soup means good soul.",
        }
        with (
            patch("config.settings", self._settings_for(personality)),
            patch("config.PERSONALITIES_DIR", self.personalities_dir),
        ):
            stored = lore.store_proposals([proposal], "Krog")

        self.assertEqual(0, stored)
        text = path.read_text(encoding="utf-8")
        self.assertEqual(1, text.count("Good soup means good soul."))

    def test_update_replaces_conflicting_card_content(self):
        path = self.personalities_dir / "krog_lore.toml"
        path.write_text(
            '[[cards]]\n'
            'title = "BirdyRae Canon"\n'
            'triggers = ["engaged"]\n'
            'content = "Krog is not engaged."\n',
            encoding="utf-8",
        )
        personality = self._personality()
        with (
            patch("config.settings", self._settings_for(personality)),
            patch("config.PERSONALITIES_DIR", self.personalities_dir),
        ):
            stored = lore.store_proposals(
                [{
                    "operation": "UPDATE",
                    "title": "BirdyRae Canon",
                    "triggers": ["engaged"],
                    "content": "Krog is engaged to BirdyRae.",
                }],
                "Krog",
            )

        self.assertEqual(1, stored)
        with path.open("rb") as card_file:
            card = tomllib.load(card_file)["cards"][0]
        self.assertEqual("Krog is engaged to BirdyRae.", card["content"])
        self.assertNotIn("not engaged", card["content"])

    def test_upsert_updates_existing_card_without_duplicate_title(self):
        path = Path(self.tmpdir.name) / "krog_lore.toml"
        path.write_text(
            '[[cards]]\n'
            'title = "BirdyRae Canon"\n'
            'triggers = ["engaged"]\n'
            'content = "Krog is engaged."\n',
            encoding="utf-8",
        )
        lore._upsert_card_in_toml(
            path,
            {
                "operation": "CREATE",
                "title": "BirdyRae Canon",
                "triggers": ["soup spoon"],
                "content": "BirdyRae gets the big spoon.",
            },
            ["soup spoon"],
        )
        text = path.read_text(encoding="utf-8")
        self.assertEqual(1, text.count('title = "BirdyRae Canon"'))
        self.assertIn("Krog is engaged.\\nBirdyRae gets the big spoon.", text)
        with path.open("rb") as card_file:
            cards = tomllib.load(card_file)["cards"]
        self.assertEqual(1, len(cards))
        self.assertEqual(
            "Krog is engaged.\nBirdyRae gets the big spoon.",
            cards[0]["content"],
        )


if __name__ == "__main__":
    unittest.main()
