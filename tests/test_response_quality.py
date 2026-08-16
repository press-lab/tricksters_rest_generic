import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord_adapter
from conversation import (
    ConversationService,
    last_complete_sentence,
    response_looks_incomplete,
)
from personality_registry import PersonalityRegistry


class ResponseCompletionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.personality = SimpleNamespace(
            name="Nyx",
            response_style=SimpleNamespace(min_words=3, max_words=80),
        )

    @staticmethod
    def service(responses) -> ConversationService:
        llm = SimpleNamespace(ask=Mock(side_effect=responses))
        return ConversationService(
            llm=llm,
            context_builder=SimpleNamespace(),
            lore_store=SimpleNamespace(),
            house_points=None,
            budget_exhausted_messages=(),
            error_messages={"generic": "error"},
        )

    def test_ellipsis_is_incomplete(self):
        self.assertTrue(response_looks_incomplete("Just know where I'm standi…"))
        self.assertTrue(response_looks_incomplete("One unfinished thought"))
        self.assertFalse(response_looks_incomplete("One finished thought."))

    def test_last_complete_sentence_ignores_ellipsis_tail(self):
        self.assertEqual(
            "Civilized.",
            last_complete_sentence("Civilized. Just know where I'm standi…"),
        )

    async def test_incomplete_response_is_repaired(self):
        service = self.service(
            [
                "Civilized. Just know where I'm standi…",
                "Civilized. Just know which door I'm standing behind.",
            ]
        )
        response = await service.generate_clean_response(
            "right, love or death. civilized",
            self.personality,
            None,
        )
        self.assertEqual(
            "Civilized. Just know which door I'm standing behind.",
            response,
        )

    async def test_failed_repair_drops_only_incomplete_tail(self):
        service = self.service(
            ["Civilized. Just know where I'm standi…", "Still standi…"]
        )
        response = await service.generate_clean_response(
            "right, love or death. civilized",
            self.personality,
            None,
        )
        self.assertEqual("Civilized.", response)


class ChaosLoreWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_chaos_response_is_sent_to_chaos_lore_extractor(self):
        personality = SimpleNamespace(
            name="Nyx",
            lore_cards=(),
            exhausted_messages=(),
            aliases=frozenset(),
            hidden=False,
        )
        conversations = SimpleNamespace(
            context_builder=SimpleNamespace(build=AsyncMock(return_value=None)),
            generate_clean_response=AsyncMock(
                return_value="I hid the Ash Key beneath the western bridge."
            ),
            capture_lore=AsyncMock(),
        )
        application = SimpleNamespace(
            personalities=PersonalityRegistry((personality,)),
            conversations=conversations,
        )
        channel = SimpleNamespace(id=77)
        with (
            patch.object(
                discord_adapter,
                "application",
                application,
                create=True,
            ),
            patch.object(
                discord_adapter,
                "bot",
                SimpleNamespace(user=None),
                create=True,
            ),
        ):
            response, selected = await discord_adapter.get_chaos_chamber_response(
                channel
            )

        self.assertEqual("I hid the Ash Key beneath the western bridge.", response)
        self.assertIs(personality, selected)
        source = conversations.capture_lore.await_args.args[1]
        self.assertEqual("chaos_comment", source.kind)
        self.assertEqual(response, source.items[0].text)
        self.assertEqual("Nyx", source.items[0].author_name)


if __name__ == "__main__":
    unittest.main()
