import unittest
from types import SimpleNamespace

import discord_adapter
from personality_registry import PersonalityRegistry


class PersonalityAliasTests(unittest.TestCase):
    def setUp(self):
        self.snape = SimpleNamespace(
            name="Snape",
            aliases=frozenset({"ProfSnape"}),
            hidden=False,
        )
        self.registry = PersonalityRegistry((self.snape,))

    def test_primary_name_and_alias_resolve_to_same_personality(self):
        self.assertIs(self.registry.find("Snape"), self.snape)
        self.assertIs(self.registry.find("ProfSnape"), self.snape)
        self.assertIs(self.registry.find("profsnape,"), self.snape)

    def test_alias_routes_a_leading_mention_and_is_removed_from_prompt(self):
        personality, remaining = self.registry.parse_leading(
            "ProfSnape, explain bezoars"
        )
        self.assertIs(personality, self.snape)
        self.assertEqual("explain bezoars", remaining)

    def test_alias_gets_its_own_slash_command(self):
        command = discord_adapter._make_personality_cmd(self.snape, "ProfSnape")
        self.assertEqual("profsnape", command.name)
        self.assertEqual("Talk to Snape.", command.description)


if __name__ == "__main__":
    unittest.main()
