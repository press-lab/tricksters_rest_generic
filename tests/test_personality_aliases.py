import unittest
from types import SimpleNamespace
from unittest.mock import patch

import bot


class PersonalityAliasTests(unittest.TestCase):
    def setUp(self):
        self.snape = SimpleNamespace(
            name="Snape",
            aliases=frozenset({"ProfSnape"}),
        )
        self.settings = SimpleNamespace(
            personalities=(self.snape,),
            default_personality=None,
        )

    def test_primary_name_and_alias_resolve_to_same_personality(self):
        with patch.object(bot, "settings", self.settings):
            self.assertIs(bot.find_personality_by_name("Snape"), self.snape)
            self.assertIs(bot.find_personality_by_name("ProfSnape"), self.snape)
            self.assertIs(bot.find_personality_by_name("profsnape,"), self.snape)

    def test_alias_routes_a_leading_mention_and_is_removed_from_prompt(self):
        with patch.object(bot, "settings", self.settings):
            personality, remaining = bot.leading_personality_from_prompt(
                "ProfSnape, explain bezoars"
            )

        self.assertIs(personality, self.snape)
        self.assertEqual("explain bezoars", remaining)

    def test_alias_gets_its_own_slash_command(self):
        command = bot._make_personality_cmd(self.snape, "ProfSnape")
        self.assertEqual("profsnape", command.name)
        self.assertEqual("Talk to Snape.", command.description)


if __name__ == "__main__":
    unittest.main()
