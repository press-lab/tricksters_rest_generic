import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import trivia_card
import trivia_host
from trivia_bank import TriviaBank
from trivia_tools import MAX_HINTS

CSV = """question,answer,aliases,category,subcategory,difficulty,source
What is the capital of France?,Paris,,Geography,Capitals,easy,t
Who directed Jaws?,Steven Spielberg,Spielberg,Film & TV,Movies,easy,t
In what year did WW2 end?,1945,,History,World Wars,easy,t
"""


class CardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        csv_path = Path(self.tmp.name) / "q.csv"
        csv_path.write_text(CSV, encoding="utf-8")
        self.bank = TriviaBank(Path(self.tmp.name) / "t.sqlite3")
        self.bank.import_csv(csv_path)
        self.patches = [
            patch.object(trivia_host, "ENABLED", True),
            patch.object(trivia_host, "CHANNEL_IDS", frozenset()),
            patch.object(trivia_host, "_bank", self.bank),
            patch.object(trivia_host, "LLM_MODE", "off"),
        ]
        for p in self.patches:
            p.start()
        self.seth = SimpleNamespace(id=42, display_name="Seth")
        self.amy = SimpleNamespace(id=43, display_name="Amy")

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        trivia_host._CHANNEL_SUBJECT.clear()
        self.tmp.cleanup()

    async def post_question(self):
        reply = await trivia_host.run_slash(7, self.seth, "get_question")
        self.assertIsNotNone(reply.card)
        return reply

    async def test_question_reply_carries_a_card_and_keeps_its_text(self):
        reply = await self.post_question()
        self.assertIn("TRIVIA", reply)  # plain text still there for the fallback
        self.assertEqual(reply.card.round_id, self.bank.active_round(7).id)

    async def test_non_question_replies_have_no_card(self):
        await self.post_question()
        reply = await trivia_host.run_slash(7, self.seth, "give_hint")
        self.assertIsNone(reply.card)

    async def test_split_reply_removes_plain_question_and_builds_embed(self):
        reply = await self.post_question()
        text, embed, view = trivia_card.split_reply(reply)
        self.assertNotIn("TRIVIA", text)
        self.assertNotIn(reply.card.question.question, text)
        self.assertEqual(embed.description, reply.card.question.question)
        self.assertIn("TRIVIA", embed.title)
        ids = [item.custom_id for item in view.children]
        self.assertEqual(ids, [f"trivia:hint:{reply.card.round_id}", f"trivia:next:{reply.card.round_id}"])

    async def test_plain_strings_pass_through_split_reply(self):
        self.assertEqual(trivia_card.split_reply("hello"), ("hello", None, None))

    def test_parse_custom_id(self):
        self.assertEqual(trivia_card.parse_custom_id("trivia:hint:42"), ("hint", 42))
        self.assertEqual(trivia_card.parse_custom_id("trivia:next:7"), ("next", 7))
        for bad in ("event:join", "trivia:hint", "trivia:hint:x", "trivia:wat:1", "trivia:hint:1:2", ""):
            self.assertIsNone(trivia_card.parse_custom_id(bad))

    async def test_hint_press_counts_up_and_stops_at_max(self):
        reply = await self.post_question()
        rid = reply.card.round_id
        for level in range(1, MAX_HINTS + 1):
            result = await trivia_host.press(7, self.amy, "hint", rid)
            self.assertEqual((result.hints_used, result.error), (level, None))
        result = await trivia_host.press(7, self.amy, "hint", rid)
        self.assertIsNotNone(result.error)
        self.assertEqual(result.hints_used, MAX_HINTS)
        self.assertTrue(trivia_card.card_view(rid, MAX_HINTS).children[0].disabled)
        self.assertFalse(trivia_card.card_view(rid, MAX_HINTS - 1).children[0].disabled)

    async def test_hint_field_shows_every_hint_so_far(self):
        reply = await self.post_question()
        embed = trivia_card.question_embed(reply.card, hints_used=2)
        self.assertEqual(len(embed.fields), 1)
        self.assertIn("1/3", embed.fields[0].value)
        self.assertIn("2/3", embed.fields[0].value)
        self.assertNotIn("3/3", embed.fields[0].value)

    async def test_next_reveals_answer_and_posts_new_question_for_anyone(self):
        reply = await self.post_question()
        old = reply.card
        result = await trivia_host.press(7, self.amy, "next", old.round_id)  # not the asker, and still fresh
        self.assertFalse(result.stale)
        self.assertEqual(result.answer, old.question.answer)
        self.assertIsNotNone(result.reply.card)
        self.assertNotEqual(result.reply.card.round_id, old.round_id)
        self.assertEqual(self.bank.active_round(7).id, result.reply.card.round_id)
        self.assertNotIn(old.question.answer, result.reply.card.text)

    async def test_old_buttons_are_stale(self):
        reply = await self.post_question()
        old_id = reply.card.round_id
        await trivia_host.press(7, self.seth, "next", old_id)
        for action in ("hint", "next"):
            self.assertTrue((await trivia_host.press(7, self.seth, action, old_id)).stale)

    async def test_next_still_works_after_the_question_was_answered(self):
        reply = await self.post_question()
        old = reply.card
        session = trivia_host._session(7, self.seth)
        session.run("check_answer", {"answer": old.question.answer})
        self.assertIsNone(self.bank.active_round(7))
        result = await trivia_host.press(7, self.amy, "next", old.round_id)
        self.assertFalse(result.stale)
        self.assertIsNone(result.answer)  # already answered, nothing to reveal
        self.assertEqual(self.bank.active_round(7).id, result.reply.card.round_id)
        # the same button can't be used twice: a newer round now exists
        self.assertTrue((await trivia_host.press(7, self.amy, "next", old.round_id)).stale)

    async def test_hint_after_answer_is_over_but_keeps_next(self):
        reply = await self.post_question()
        old = reply.card
        trivia_host._session(7, self.seth).run("check_answer", {"answer": old.question.answer})
        result = await trivia_host.press(7, self.amy, "hint", old.round_id)
        self.assertTrue(result.stale and result.ended)
        ids = [item.custom_id for item in trivia_card.card_view(old.round_id, hint=False).children]
        self.assertEqual(ids, [f"trivia:next:{old.round_id}"])

    async def test_winning_reply_gets_a_next_button(self):
        card = (await self.post_question()).card
        with patch.object(trivia_host, "LLM_MODE", "off"):
            reply = await trivia_host.answer_from_channel(7, self.amy, card.question.answer)
        self.assertEqual(reply.won_round_id, card.round_id)
        text, embed, view = trivia_card.split_reply(reply)
        self.assertIsNone(embed)
        self.assertIn("got it", text)
        self.assertEqual([i.custom_id for i in view.children], [f"trivia:next:{card.round_id}"])
        # and pressing it posts the next question
        result = await trivia_host.press(7, self.seth, "next", card.round_id)
        self.assertIsNotNone(result.reply.card)

    async def test_replies_without_a_win_have_no_next_button(self):
        card = (await self.post_question()).card
        reply = await trivia_host.run_slash(7, self.seth, "give_hint")
        self.assertEqual(trivia_card.split_reply(reply)[2], None)
        self.assertIsNone(getattr(await trivia_host.answer_from_channel(7, self.amy, "london"), "won_round_id", None))

    async def test_next_on_a_win_message_without_an_embed(self):
        card = (await self.post_question()).card
        trivia_host._session(7, self.seth).run("check_answer", {"answer": card.question.answer})
        interaction = MagicMock()
        interaction.data = {"custom_id": f"trivia:next:{card.round_id}"}
        interaction.channel_id = 7
        interaction.user = self.amy
        interaction.message = SimpleNamespace(embeds=[])
        interaction.response.edit_message = AsyncMock()
        interaction.followup.send = AsyncMock()
        self.assertTrue(await trivia_card.handle_press(interaction))
        interaction.response.edit_message.assert_awaited_once_with(view=None)
        self.assertIn("embed", interaction.followup.send.await_args.kwargs)  # the new question card

    async def test_stale_press_strips_buttons_and_tells_only_the_presser(self):
        interaction = MagicMock()
        interaction.data = {"custom_id": "trivia:hint:999"}
        interaction.channel_id = 7
        interaction.message = SimpleNamespace(embeds=[discord.Embed(title="x")])
        interaction.response.edit_message = AsyncMock()
        interaction.followup.send = AsyncMock()
        self.assertTrue(await trivia_card.handle_press(interaction))
        interaction.response.edit_message.assert_awaited_once_with(view=None)
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])

    async def test_foreign_buttons_are_ignored(self):
        interaction = MagicMock()
        interaction.data = {"custom_id": "event:join"}
        self.assertFalse(await trivia_card.handle_press(interaction))


if __name__ == "__main__":
    unittest.main()
