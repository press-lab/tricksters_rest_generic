import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot


class ResponseCompletionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.personality = SimpleNamespace(
            name="Nyx",
            response_style=SimpleNamespace(min_words=3, max_words=80),
        )

    def test_ellipsis_is_incomplete(self):
        self.assertTrue(bot.response_looks_incomplete("Just know where I'm standi…"))
        self.assertTrue(bot.response_looks_incomplete("One unfinished thought"))
        self.assertFalse(bot.response_looks_incomplete("One finished thought."))

    def test_last_complete_sentence_ignores_ellipsis_tail(self):
        self.assertEqual(
            "Civilized.",
            bot.last_complete_sentence("Civilized. Just know where I'm standi…"),
        )

    async def test_incomplete_response_is_repaired(self):
        with patch.object(
            bot,
            "ask_llm",
            side_effect=[
                "Civilized. Just know where I'm standi…",
                "Civilized. Just know which door I'm standing behind.",
            ],
        ):
            response = await bot.generate_clean_llm_response(
                "right, love or death. civilized",
                self.personality,
                None,
            )
        self.assertEqual(
            "Civilized. Just know which door I'm standing behind.",
            response,
        )

    async def test_failed_repair_drops_only_incomplete_tail(self):
        with patch.object(
            bot,
            "ask_llm",
            side_effect=[
                "Civilized. Just know where I'm standi…",
                "Still standi…",
            ],
        ):
            response = await bot.generate_clean_llm_response(
                "right, love or death. civilized",
                self.personality,
                None,
            )
        self.assertEqual("Civilized.", response)


class CharacterResponseRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_character_help_prompt_reaches_character_pipeline(self):
        personality = SimpleNamespace(
            name="Nyx",
            response_style=SimpleNamespace(min_words=3, max_words=80),
        )
        with (
            patch.object(bot, "get_channel_context", new=AsyncMock(return_value=None)),
            patch.object(
                bot,
                "generate_clean_llm_response",
                new=AsyncMock(return_value="I'm here. What happened?"),
            ),
        ):
            response = await bot.get_response("help", personality)

        self.assertEqual("I'm here. What happened?", response)


class ChaosLoreWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_chaos_response_is_sent_to_chaos_lore_extractor(self):
        personality = SimpleNamespace(
            name="Nyx",
            lore_cards=(),
            exhausted_messages=(),
        )
        channel = SimpleNamespace(id=77)
        with (
            patch.object(
                bot,
                "settings",
                SimpleNamespace(personalities=(personality,)),
            ),
            patch.object(bot, "resolve_personality", return_value=personality),
            patch.object(bot, "get_channel_context", new=AsyncMock(return_value=None)),
            patch.object(
                bot,
                "generate_clean_llm_response",
                new=AsyncMock(return_value="I hid the Ash Key beneath the western bridge."),
            ),
            patch.object(
                bot,
                "capture_lore_from_source",
                new=AsyncMock(),
            ) as capture,
        ):
            response, selected = await bot.get_chaos_chamber_response(channel)

        self.assertEqual("I hid the Ash Key beneath the western bridge.", response)
        self.assertIs(personality, selected)
        source = capture.await_args.args[1]
        self.assertEqual("chaos_comment", source.kind)
        self.assertEqual(response, source.items[0].text)
        self.assertEqual("Nyx", source.items[0].author_name)


if __name__ == "__main__":
    unittest.main()
