import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from trivia_bank import TriviaBank
from trivia_grading import Verdict, grade, hint_for
from trivia_tools import ROUND_END_LISTENERS, ToolSession, detect_intent, extract_question_args

CSV = """question,answer,aliases,category,subcategory,difficulty,source
What is the capital of France?,Paris,,Geography,Capitals,easy,t
Who is the Prince of all Saiyans in Dragon Ball Z?,Vegeta,,Anime & Manga,,easy,t
What house is Harry Potter sorted into at Hogwarts?,Gryffindor,,Literature,,easy,t
Which 2023 film was nicknamed half of Barbenheimer?,Oppenheimer,,Film & TV,2020s Movies,easy,t
Who was the 16th US president?,Abraham Lincoln,Honest Abe,History,US History,medium,t
In what year did WW2 end?,1945,,History,World Wars,easy,t
Who directed Jaws?,Steven Spielberg,Spielberg,Film & TV,Movies,easy,t
"What is the capital of France?",Paris,,Geography,,easy,dupe
,missing question,,Geography,,easy,bad
"""


def make_bank(tmp: str) -> TriviaBank:
    csv_path = Path(tmp) / "q.csv"
    csv_path.write_text(CSV, encoding="utf-8")
    bank = TriviaBank(Path(tmp) / "t.sqlite3")
    bank.import_csv(csv_path)
    return bank


class GradingTests(unittest.TestCase):
    def test_exact_and_case_and_articles(self):
        self.assertIs(grade("paris", ["Paris"]), Verdict.CORRECT)
        self.assertIs(grade("PARIS!!", ["Paris"]), Verdict.CORRECT)
        self.assertIs(grade("the beatles", ["The Beatles"]), Verdict.CORRECT)
        self.assertIs(grade("beatles", ["The Beatles"]), Verdict.CORRECT)

    def test_short_phrasing_and_typos(self):
        self.assertIs(grade("is it paris?", ["Paris"]), Verdict.CORRECT)
        self.assertIs(grade("steven spielburg", ["Steven Spielberg"]), Verdict.CORRECT)

    def test_numbers_must_be_exact(self):
        self.assertIs(grade("1945", ["1945"]), Verdict.CORRECT)
        self.assertIs(grade("1946", ["1945"]), Verdict.WRONG)

    def test_partial_name_is_close_not_correct(self):
        self.assertIs(grade("lincoln", ["Abraham Lincoln"]), Verdict.CLOSE)

    def test_long_chatter_containing_answer_is_not_an_answer(self):
        self.assertIsNot(grade("i went to paris last summer and it rained the whole time", ["Paris"]), Verdict.CORRECT)

    def test_wrong(self):
        self.assertIs(grade("london", ["Paris"]), Verdict.WRONG)
        self.assertIs(grade("", ["Paris"]), Verdict.WRONG)

    def test_hints_progress(self):
        self.assertEqual(hint_for("Abraham Lincoln", 1), "2 words, starts with 'A'")
        self.assertEqual(hint_for("Abraham Lincoln", 2), "A______ L______")
        self.assertEqual(hint_for("Paris", 3), "P_r_s")


class BankTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bank = make_bank(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_import_skips_duplicates_and_invalid(self):
        report = self.bank.import_csv(Path(self.tmp.name) / "q.csv")
        self.assertEqual((report.inserted, report.duplicates, report.invalid), (0, 8, 1))
        self.assertEqual(self.bank.question_count(), 7)

    def test_category_matching(self):
        self.assertEqual(self.bank.match_category("history"), "History")
        self.assertEqual(self.bank.match_category("movies"), "Film & TV")
        self.assertEqual(self.bank.match_category("capitals"), "Geography")
        self.assertIsNone(self.bank.match_category("knitting"))

    def test_topics_are_tagged_and_resolved(self):
        self.assertEqual(self.bank.resolve("dbz").label, "Dragon Ball")
        self.assertEqual(self.bank.resolve("the anime dragon ball z").label, "Dragon Ball")
        self.assertEqual(self.bank.resolve("harry potter").kind, "topic")
        self.assertEqual(self.bank.resolve("recent movies").label, "2020s Movies")
        self.assertEqual(self.bank.resolve("history").kind, "category")
        self.assertIsNone(self.bank.resolve("avatar the last airbender"))
        q = self.bank.pick_question(1, selection=self.bank.resolve("dbz"))
        self.assertEqual(q.answer, "Vegeta")
        named = dict(self.bank.topics(min_count=1, named_only=True))
        self.assertIn("Harry Potter", named)
        self.assertIn("Recent Pop Culture (2020s)", named)

    def test_topic_retag_on_version_change(self):
        with self.bank._connect() as conn:
            conn.execute("UPDATE meta SET value = 'old' WHERE key = 'topics_version'")
            conn.execute("DELETE FROM question_topics")
        self.bank.ensure_topics()
        self.assertIsNotNone(self.bank.resolve("dbz"))

    def test_no_repeats_until_exhausted(self):
        seen = set()
        for _ in range(7):
            q = self.bank.pick_question(1)
            rnd = self.bank.start_round(1, q)
            self.bank.end_round(rnd, "revealed")
            seen.add(q.id)
        self.assertEqual(len(seen), 7)
        import trivia_bank
        with patch.object(trivia_bank, "RECYCLE_GUARD", 1):
            self.assertIsNotNone(self.bank.pick_question(1))  # recycles once exhausted

    def test_no_repeat_window_is_global_and_recycles_oldest(self):
        bank = TriviaBank(Path(self.tmp.name) / "w.sqlite3", no_repeat_window=2)
        bank.import_csv(Path(self.tmp.name) / "q.csv")
        first = bank.pick_question(1)
        bank.end_round(bank.start_round(1, first), "revealed")
        second = bank.pick_question(2)  # other channel still avoids the first
        self.assertNotEqual(first.id, second.id)
        bank.end_round(bank.start_round(2, second), "revealed")
        third = bank.pick_question(1)
        self.assertNotIn(third.id, {first.id, second.id})

    def test_tiny_topic_does_not_repeat_back_to_back(self):
        q = self.bank.pick_question(1, "Geography")
        self.bank.end_round(self.bank.start_round(1, q), "revealed")
        self.assertIsNone(self.bank.pick_question(1, "Geography"))  # only one, and it was just asked

    def test_exhausted_category_recycles_least_recent_after_guard(self):
        import trivia_bank
        q = self.bank.pick_question(1, "Geography")
        self.bank.end_round(self.bank.start_round(1, q), "revealed")
        with patch.object(trivia_bank, "RECYCLE_GUARD", 0):
            self.assertEqual(self.bank.pick_question(1, "Geography").id, q.id)

    def test_random_picks_avoid_previous_category(self):
        q = self.bank.pick_question(1, "Film & TV")
        self.bank.end_round(self.bank.start_round(1, q), "revealed")
        for _ in range(15):
            self.assertNotEqual(self.bank.pick_question(1).category, "Film & TV")

    def test_first_answer_wins(self):
        rnd = self.bank.start_round(1, self.bank.pick_question(1))
        self.assertIsNotNone(self.bank.end_round(rnd, "correct", winner_id=1, winner_name="A"))
        self.assertIsNone(self.bank.end_round(rnd, "correct", winner_id=2, winner_name="B"))


class ToolSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bank = make_bank(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, judge=None):
        return ToolSession(self.bank, channel_id=7, speaker_id=42, speaker_name="Seth", judge=judge)

    def start(self, category="Geography"):
        s = self.session()
        result = s.run("get_question", {"category": category})
        self.assertEqual(result["status"], "posted")
        return s, result

    def test_question_is_posted_by_code_without_answer(self):
        s, result = self.start()
        self.assertNotIn("answer", result)
        self.assertIn("What is the capital of France?", s.blocks[0])
        self.assertNotIn("Paris", json.dumps(result))

    def test_only_one_question_per_turn(self):
        s, _ = self.start()
        self.assertIn("error", s.run("get_question", {}))

    def test_unknown_category_lists_options(self):
        result = self.session().run("get_question", {"category": "knitting"})
        self.assertIn("Geography", result["available_categories"])

    def test_correct_answer_ends_round_and_notifies_listeners(self):
        self.start()
        events = []
        ROUND_END_LISTENERS.append(events.append)
        try:
            s = self.session()
            result = s.run("check_answer", {"answer": "paris"})
        finally:
            ROUND_END_LISTENERS.remove(events.append)
        self.assertTrue(result["correct"])
        self.assertIn("Seth", s.blocks[0])
        self.assertEqual(events[0].winner_id, 42)
        self.assertEqual(events[0].outcome, "correct")
        self.assertIsNone(self.bank.active_round(7))

    def test_wrong_answer_keeps_round_open(self):
        self.start()
        self.assertFalse(self.session().run("check_answer", {"answer": "london"})["correct"])
        self.assertIsNotNone(self.bank.active_round(7))

    def start_lincoln(self):
        while True:
            q = self.bank.pick_question(7, "History")
            if q.answer == "Abraham Lincoln":
                return self.bank.start_round(7, q)

    def test_close_call_uses_judge(self):
        self.start_lincoln()
        self.assertTrue(self.session(judge=lambda g, q: True).run("check_answer", {"answer": "lincoln"})["correct"])

    def test_close_call_without_judge_is_wrong(self):
        self.start_lincoln()
        self.assertFalse(self.session().run("check_answer", {"answer": "lincoln"})["correct"])

    def test_hints_and_reveal(self):
        self.start()
        s = self.session()
        self.assertEqual(s.run("give_hint")["hint_level"], 1)
        self.assertEqual(self.bank.active_round(7).hints_used, 1)
        result = s.run("reveal_answer")
        self.assertEqual(result["answer"], "Paris")
        self.assertTrue(any("Paris" in b for b in s.blocks))
        self.assertIsNone(self.bank.active_round(7))

    def test_new_question_replaces_live_one_and_reveals_it(self):
        self.start()
        s = self.session()
        result = s.run("get_question", {"category": "Film & TV"})
        self.assertEqual(result["previous_question_answer"], "Paris")

    def test_appeal_overturns_revealed_round_once(self):
        self.start_lincoln()
        seth = ToolSession(self.bank, 7, 42, "Seth", judge=lambda g, q: False,
                           appeal_judge=lambda g, q, r: True)
        self.assertFalse(seth.run("check_answer", {"answer": "the guy with the stovepipe hat"})["correct"])
        ToolSession(self.bank, 7, 1, "x").run("reveal_answer")
        result = seth.run("appeal", {"reason": "that's him"})
        self.assertTrue(result["upheld"])
        self.assertIn("Appeal upheld", seth.blocks[-1])
        again = ToolSession(self.bank, 7, 42, "Seth", appeal_judge=lambda g, q, r: True).run("appeal")
        self.assertFalse(again["upheld"])  # round now has a winner

    def test_appeal_denied_keeps_round_live_and_hides_answer(self):
        self.start_lincoln()
        seth = ToolSession(self.bank, 7, 43, "Seth", judge=lambda g, q: False,
                           appeal_judge=lambda g, q, r: False)
        seth.run("check_answer", {"answer": "george washington"})
        result = seth.run("appeal", {"reason": "come on"})
        self.assertFalse(result["upheld"])
        self.assertNotIn("answer", result)
        self.assertIsNotNone(self.bank.active_round(7))
        self.assertFalse(ToolSession(self.bank, 7, 43, "Seth", appeal_judge=lambda g, q, r: True).run("appeal")["upheld"])

    def test_appeal_cannot_steal_a_won_round(self):
        self.start()
        ToolSession(self.bank, 7, 1, "Winner").run("check_answer", {"answer": "paris"})
        self.assertFalse(ToolSession(self.bank, 7, 2, "Loser", appeal_judge=lambda g, q, r: True).run("appeal")["upheld"])

    def test_flag_pulls_question_from_rotation(self):
        self.start()
        live = self.bank.active_round(7)
        s = self.session()
        self.assertTrue(s.run("flag_question", {"reason": "answer key is wrong"})["flagged"])
        self.assertIsNone(self.bank.active_round(7))
        self.assertTrue(any("Paris" in b for b in s.blocks))
        for _ in range(10):
            q = self.bank.pick_question(9, "Geography")
            self.assertTrue(q is None or q.id != live.question.id)

    def test_dry_topic_falls_back_to_something_else(self):
        q = self.bank.pick_question(7, "Geography")
        self.bank.end_round(self.bank.start_round(7, q), "revealed")
        s = self.session()
        self.assertEqual(s.run("get_question", {"category": "Geography"})["status"], "posted")
        self.assertIn("Out of fresh **Geography**", s.blocks[0])

    def test_missing_subject_is_not_swapped_for_random(self):
        s = self.session()
        self.assertIn("error", s.run("get_question", {"category": "knitting"}))
        self.assertIn("error", s.run("get_question", {}))  # model retrying without a subject
        self.assertIsNone(self.bank.active_round(7))

    def test_sci_fi_is_a_topic(self):
        from trivia_topics import find_topic, tag
        for ask in ("sci fi", "a sci-fi question", "science fiction please", "scifi"):
            self.assertEqual(find_topic(ask), "Sci-Fi", ask)
        self.assertIn("Sci-Fi", tag("Who played Spock in the original Star Trek?", "Leonard Nimoy"))
        self.assertNotIn("Sci-Fi", tag('Which M83 album is the song "Midnight City" featured in?', "Hurry Up, We're Dreaming"))

    def test_regex_fallback(self):
        self.assertEqual(detect_intent("hit me with a question about movies"), "get_question")
        self.assertEqual(extract_question_args("trivia about movies, hard"), {"category": "movies", "difficulty": "hard"})
        self.assertEqual(detect_intent("I give up"), "reveal_answer")
        self.assertEqual(detect_intent("can I get a hint"), "give_hint")
        self.assertEqual(detect_intent("what categories do you have"), "list_categories")
        self.assertIsNone(detect_intent("paris"))
        self.assertEqual(detect_intent("please. what is it then"), "reveal_answer")
        self.assertEqual(detect_intent("i was robbed. bs"), "appeal")
        self.assertEqual(detect_intent("that should count, close enough"), "appeal")
        self.assertEqual(detect_intent("this question is wrong"), "flag_question")
        self.assertEqual(detect_intent("MORE DBZ"), "get_question")
        self.assertEqual(detect_intent("dbz", recent_round=True), "get_question")
        self.assertIsNone(detect_intent("dbz"))
        stats = "do not give me another question. table format, list count of lord of the rings questions by difficulty"
        self.assertEqual(detect_intent(stats), "question_stats")
        self.assertIsNone(detect_intent("please don't give me any more trivia"))
        # Normal conversation must not start a round.
        for chat in ("hey bob", "I have another thing to tell you", "I love trivia nights",
                     "what's next for you bob?", "how was your day"):
            self.assertIsNone(detect_intent(chat), chat)
        placeholder = "[The current speaker called your name without adding another message. Respond directly.]"
        self.assertIsNone(detect_intent(placeholder))
        # Bare follow-ups only count right after a round.
        self.assertIsNone(detect_intent("another one"))
        self.assertEqual(detect_intent("another one", recent_round=True), "get_question")
        self.assertEqual(detect_intent("trivia time!"), "get_question")
        self.assertEqual(detect_intent("what topics do you have?"), "list_categories")
        s = self.session()
        self.assertEqual(s.run_fallback("quiz me on geography"), "get_question")
        self.assertEqual(self.session().run_fallback("paris"), "check_answer")


class FakeCall:
    def __init__(self, name, args, call_id="c1"):
        self.id = call_id
        self.function = SimpleNamespace(name=name, arguments=json.dumps(args))


def fake_response(content="", tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg)],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )


class AgentLoopTests(unittest.TestCase):
    def test_tool_loop_runs_tools_then_returns_text(self):
        import llm

        responses = [
            fake_response(tool_calls=[FakeCall("get_question", {"category": "geo"})]),
            fake_response("Fingers on buzzers!"),
        ]
        seen = []
        personality = SimpleNamespace(name="Bob", system_prompt="host", response_style=SimpleNamespace(min_words=3, max_words=80))
        create = MagicMock(side_effect=responses)
        fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        backend = llm.Backend(
            label="test", provider="openrouter", api_format="openai", model="m:free",
            client=fake_client, paid=False, routing_models=("backup:free",),
        )
        with patch.object(llm, "PRIMARY", backend), patch.object(llm, "FALLBACK", None):
            text = llm.ask_llm_with_tools(
                "give me trivia", personality, None, [], lambda n, a: seen.append((n, a)) or {"status": "posted"},
                extra_system="RULES",
            )
        self.assertEqual(text, "Fingers on buzzers!")
        self.assertEqual(seen, [("get_question", {"category": "geo"})])
        second_call_messages = create.call_args_list[1].kwargs["messages"]
        self.assertEqual(second_call_messages[-1]["role"], "tool")
        self.assertTrue(any(m["content"] == "RULES" for m in second_call_messages if m["role"] == "system"))
        self.assertEqual(create.call_args_list[0].kwargs["extra_body"], {"models": ["m:free", "backup:free"]})


class HostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import trivia_host

        self.host = trivia_host
        self.tmp = tempfile.TemporaryDirectory()
        self.bank = make_bank(self.tmp.name)
        self.personality = SimpleNamespace(name="Bob", system_prompt="host", response_style=SimpleNamespace(min_words=3, max_words=80))
        self.patches = [
            patch.object(trivia_host, "ENABLED", True),
            patch.object(trivia_host, "CHANNEL_IDS", frozenset()),
            patch.object(trivia_host, "_bank", self.bank),
            patch.object(trivia_host, "host_personality", return_value=self.personality),
            patch.object(trivia_host, "ask_llm", return_value="DING DING DING!"),
            # These tests cover the normal ("full") model mode, whatever bot_config.toml sets live.
            patch.object(trivia_host, "LLM_MODE", "full"),
            patch.object(trivia_host, "FREE_ONLY", False),
            patch.object(trivia_host, "MODEL_TALKS", True),
        ]
        for p in self.patches:
            p.start()
        self.author = SimpleNamespace(id=42, display_name="Seth")

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.host._CHANNEL_SUBJECT.clear()
        self.host._judge_calls.clear()
        self.tmp.cleanup()

    async def test_model_cannot_narrate_a_different_question(self):
        def liar(prompt, personality, context, tools, run_tool, extra):
            run_tool("get_question", {})
            return "Who's the legendary King of Pop whose 1982 album Thriller sold best? First correct buzzer wins!"
        with patch.object(self.host, "ask_llm_with_tools", side_effect=liar):
            reply = await self.host.respond("next", "x", self.personality, None, 7, self.author)
        self.assertNotIn("King of Pop", reply)
        self.assertIn("TRIVIA", reply)

    async def test_chat_cannot_invent_a_quiz(self):
        with patch.object(self.host, "ask_llm_with_tools",
                          return_value="Can you name the 1994 film that won Best Picture? First correct answer wins!"):
            reply = await self.host.respond("how's it going bob", "x", self.personality, None, 7, self.author)
        self.assertNotIn("1994", reply)

    async def test_model_without_tool_call_still_posts_question(self):
        with patch.object(self.host, "ask_llm_with_tools", return_value="Here we GO!"):
            reply = await self.host.respond("hit me with trivia about movies", "x", self.personality, None, 7, self.author)
        self.assertNotIn("Here we GO!", reply)  # host words come from code once a card posts
        self.assertIn("TRIVIA", reply)
        self.assertIn("TRIVIA** · Film & TV", reply)

    async def test_bare_mention_just_chats(self):
        placeholder = "[The current speaker called your name without adding another message. Respond directly.]"

        def eager_model(prompt, personality, context, tools, run_tool, extra):
            # Simulate a model that wants to start a round anyway.
            self.assertIn("error", run_tool("get_question", {}))
            return "Reynaud, you rang?"

        with patch.object(self.host, "ask_llm_with_tools", side_effect=eager_model):
            reply = await self.host.respond(placeholder, "x", self.personality, None, 7, self.author)
        self.assertEqual(reply, "Reynaud, you rang?")
        self.assertIsNone(self.bank.active_round(7))

    async def test_small_talk_never_posts_a_question(self):
        with patch.object(self.host, "ask_llm_with_tools", return_value="Doing GREAT, folks!"):
            reply = await self.host.respond("how's it going bob", "x", self.personality, None, 7, self.author)
        self.assertNotIn("TRIVIA", reply)

    async def test_small_talk_when_tools_fail_is_plain_chat(self):
        with patch.object(self.host, "ask_llm_with_tools", side_effect=RuntimeError("no tools")), \
             patch.object(self.host, "ask_llm", return_value="Just chatting!") as chat:
            reply = await self.host.respond("how's it going bob", "x", self.personality, None, 7, self.author)
        self.assertEqual(reply, "Just chatting!")
        chat.assert_called_once()

    async def test_categories_on_request(self):
        with patch.object(self.host, "ask_llm_with_tools", side_effect=RuntimeError("no tools")):
            reply = await self.host.respond("what categories do you have?", "x", self.personality, None, 7, self.author)
        self.assertIn("Categories:", reply)
        self.assertIn("Geography", reply)

    async def test_named_topic_without_tool_argument(self):
        def lazy_model(prompt, personality, context, tools, run_tool, extra):
            run_tool("get_question", {})  # model forgot to pass the subject
            return "Here we GO!"

        with patch.object(self.host, "ask_llm_with_tools", side_effect=lazy_model):
            reply = await self.host.respond("i want a question about the anime dragon ball z", "x",
                                            self.personality, None, 7, self.author)
        self.assertIn("Prince of all Saiyans", reply)

    def start_paris(self):
        ToolSession(self.bank, 7, 1, "x").run("get_question", {"category": "Geography"})

    async def test_full_sentence_answer_to_bob_is_judged_by_llm(self):
        self.start_paris()
        long_answer = "Pretty sure it's Paris, the city of lights, where they built the Eiffel Tower in 1889"
        with patch.object(self.host, "_judge", return_value=True) as judge, \
             patch.object(self.host, "ask_llm_with_tools") as loop:
            reply = await self.host.respond(long_answer, "x", self.personality, None, 7, self.author)
        judge.assert_called_once()
        self.assertEqual(judge.call_args.args[0], long_answer)  # judge sees the whole message
        loop.assert_not_called()
        self.assertIn("**Seth** got it", reply)

    async def test_wrong_guess_aimed_at_bob_is_just_a_reaction(self):
        self.start_paris()
        with patch.object(self.host, "_judge", return_value=False) as judge, \
             patch.object(self.host, "ask_llm_with_tools") as loop:
            reply = await self.host.respond("the french capital obviously", "x", self.personality, None, 7, self.author)
        judge.assert_called_once()
        loop.assert_not_called()                 # no Bob speech, no extra LLM call
        self.assertEqual(reply, self.host.REACT_WRONG)
        self.assertIsNotNone(self.bank.active_round(7))

    async def test_banter_during_a_round_gets_a_normal_reply(self):
        self.start_paris()
        with patch.object(self.host, "_judge", return_value="chat"), \
             patch.object(self.host, "ask_llm_with_tools", return_value="Ha! Keep 'em coming!") as loop:
            reply = await self.host.respond("bob you are a menace lol", "x", self.personality, None, 7, self.author)
        self.assertEqual(reply, "Ha! Keep 'em coming!")
        self.assertIn("not an answer attempt", loop.call_args.args[0])

    async def test_guess_right_after_reveal_is_a_reaction_not_a_new_round(self):
        self.start_paris()
        ToolSession(self.bank, 7, 1, "x").run("reveal_answer")
        with patch.object(self.host, "_judge", return_value=False), \
             patch.object(self.host, "ask_llm_with_tools",
                          return_value="Round's closed, grab me a fresh one whenever you're ready!") as loop:
            reply = await self.host.respond("Vodka", "x", self.personality, None, 7, self.author)
        loop.assert_not_called()
        self.assertEqual(reply, self.host.REACT_WRONG)
        self.assertIsNone(self.bank.active_round(7))

    def test_trailing_ellipsis_is_trimmed(self):
        self.assertEqual(self.host._clean_host_text("Great swing! The studio door's always open, anyti…"),
                         "Great swing!")

    async def test_channel_sentence_containing_answer_goes_to_judge(self):
        self.start_paris()
        with patch.object(self.host, "_judge", return_value=True) as judge:
            self.assertIsNone(await self.host.answer_from_channel(7, self.author, "anyway how was everyone's weekend lol"))
            judge.assert_not_called()  # chatter never costs an LLM call
            reply = await self.host.answer_from_channel(
                7, self.author, "it has to be Paris because the Louvre and Notre Dame are both there")
        judge.assert_called_once()
        self.assertIn("got it! Answer: **Paris**", reply)

    async def test_stats_request_never_starts_a_round(self):
        def eager_model(prompt, personality, context, tools, run_tool, extra):
            self.assertIn("error", run_tool("get_question", {"category": "Lord of the Rings"}))
            return "No filing cabinet here!\n\nTRIVIA · Movies · Lord of the Rings > fake card"

        msg = "do not give me another question. table format, list count of geography questions by difficulty"
        with patch.object(self.host, "ask_llm_with_tools", side_effect=eager_model):
            reply = await self.host.respond(msg, "x", self.personality, None, 7, self.author)
        self.assertIsNone(self.bank.active_round(7))
        self.assertIn("📊", reply)             # code ran the stats tool the model skipped
        self.assertIn("easy", reply)
        self.assertNotIn("fake card", reply)  # the model's hand-typed card was stripped

    async def test_owner_tools(self):
        browse = self.host.browse_text("geography")
        self.assertIn("Paris", browse)
        self.assertIn("1 questions", browse)
        self.assertIn("Count", self.host.stats_text(None, "category"))
        admin = SimpleNamespace(id=5, guild_permissions=SimpleNamespace(manage_guild=True, administrator=False))
        member = SimpleNamespace(id=6, guild_permissions=SimpleNamespace(manage_guild=False, administrator=False))
        self.assertTrue(self.host.is_admin(admin))
        self.assertFalse(self.host.is_admin(member))
        ToolSession(self.bank, 7, 1, "x").run("get_question", {"category": "Geography"})
        ToolSession(self.bank, 7, 1, "x").run("flag_question", {"reason": "nah"})
        self.assertIn("Paris", self.host.flagged_text())
        qid = self.bank.flagged()[0][0].id
        self.assertIn("Restored", self.host.restore_text(qid))
        self.assertEqual(self.host.flagged_text(), "No flagged questions. 🎉")

    async def test_model_cannot_invent_hints(self):
        self.start_paris()
        with patch.object(self.host, "ask_llm_with_tools",
                          return_value="Here ya go! Hint 1/3: `The city is London`"):
            reply = await self.host.respond("hint please", "x", self.personality, None, 7, self.author)
        self.assertNotIn("London", reply)
        self.assertIn("💡 Hint 1/3: `one word, starts with 'P'`", reply)  # real hint, run by code

    async def test_promised_question_gets_posted(self):
        with patch.object(self.host, "ask_llm_with_tools",
                          return_value="One fresh question coming at ya, Donut!"):
            reply = await self.host.respond("I'm waiting", "x", self.personality, None, 7, self.author)
        self.assertIn("TRIVIA", reply)
        self.assertIsNotNone(self.bank.active_round(7))

    async def test_skip_and_try_again_reveals_then_reuses_subject(self):
        with patch.object(self.host, "ask_llm_with_tools", side_effect=RuntimeError("no tools")):
            await self.host.respond("give me a question about movies", "x", self.personality, None, 7, self.author)
        first = self.bank.active_round(7).question
        with patch.object(self.host, "ask_llm_with_tools", return_value="Wiping the board!"):
            reply = await self.host.respond("skip it and try again", "x", self.personality, None, 7, self.author)
        self.assertIn(f"The answer was **{first.answer}**", reply)
        second = self.bank.active_round(7).question
        self.assertNotEqual(second.id, first.id)
        self.assertEqual(second.category, "Film & TV")

    async def test_reveal_runs_even_if_model_stalls(self):
        self.start_paris()
        with patch.object(self.host, "ask_llm_with_tools", return_value="Say the word!"):
            reply = await self.host.respond("please. what is it then", "x", self.personality, None, 7, self.author)
        self.assertIn("The answer was **Paris**", reply)

    async def test_subject_inferred_from_request_when_model_omits_it(self):
        def lazy(prompt, personality, context, tools, run_tool, extra):
            run_tool("get_question", {})
            return "Coming right up!"
        with patch.object(self.host, "ask_llm_with_tools", side_effect=lazy):
            await self.host.respond("give me a history question", "x", self.personality, None, 7, self.author)
        self.assertEqual(self.bank.active_round(7).question.category, "History")

    async def test_one_question_at_a_time(self):
        donut = SimpleNamespace(id=1, display_name="Donut")
        tac = SimpleNamespace(id=2, display_name="Tacakea")
        with patch.object(self.host, "ask_llm_with_tools", side_effect=RuntimeError("no tools")):
            await self.host.respond("give me a question about movies", "x", self.personality, None, 7, tac)
            first = self.bank.active_round(7)
            reply = await self.host.respond("give me a question about history", "x", self.personality, None, 7, donut)
        self.assertIn("One question at a time", reply)
        self.assertEqual(self.bank.active_round(7).id, first.id)  # Tacakea's question survives

    async def test_queued_request_never_hypes_a_new_question(self):
        donut = SimpleNamespace(id=1, display_name="Donut")
        crys = SimpleNamespace(id=2, display_name="Crys")
        ToolSession(self.bank, 7, 1, "Donut").run("get_question", {"category": "Geography"})
        with patch.object(self.host, "ask_llm_with_tools") as loop:
            reply = await self.host.respond("next", "x", self.personality, None, 7, crys)
        loop.assert_not_called()                     # code answers; no model call
        self.assertIn("One question at a time", reply)
        self.assertNotIn("here comes", reply.lower())

        def hype(prompt, personality, context, tools, run_tool, extra):
            run_tool("get_question", {})             # model tries anyway on a phrasing code didn't catch
            return "A fresh one, hot off the presses! Here comes the BIG one!"
        with patch.object(self.host, "ask_llm_with_tools", side_effect=hype), \
             patch.object(self.host, "_judge", return_value="chat"):
            reply = await self.host.respond("hit us with something fresh bob", "x", self.personality, None, 7, crys)
        self.assertIn("One question at a time", reply)
        self.assertNotIn("BIG one", reply)
        del donut

    async def test_late_answer_to_replaced_question_counts(self):
        reynaud = SimpleNamespace(id=3, display_name="Reynaud")
        tac = SimpleNamespace(id=2, display_name="Tacakea")
        ToolSession(self.bank, 7, 3, "Reynaud").run("get_question", {"category": "Geography"})
        ToolSession(self.bank, 7, 3, "Reynaud").run("get_question", {"category": "History"})  # own question: replace ok
        reply = await self.host.answer_from_channel(7, tac, "Paris")
        self.assertIn("Just in time! **Tacakea** got the previous question: **Paris**", reply)
        self.assertIsNotNone(self.bank.active_round(7))  # the new question is still live
        del reynaud

    async def test_missing_subject_is_shown_and_sticks(self):
        with patch.object(self.host, "ask_llm_with_tools",
                          return_value="Sengoku Jidai! Here comes your question, lock it in!"):
            reply = await self.host.respond("Sengoku Jidai question", "x", self.personality, None, 7, self.author)
            self.assertIn("No questions about **Sengoku Jidai**", reply)
            self.assertIsNone(self.bank.active_round(7))      # no random substitute, despite Bob's promise
            reply = await self.host.respond("QUESTION", "x", self.personality, None, 7, self.author)
            self.assertIn("No questions about **Sengoku Jidai**", reply)
            reply = await self.host.respond("give me a random question", "x", self.personality, None, 7, self.author)
        self.assertIn("TRIVIA", reply)

    async def test_channel_keeps_subject(self):
        other = SimpleNamespace(id=9, display_name="Reynaud")
        with patch.object(self.host, "ask_llm_with_tools", side_effect=RuntimeError("no tools")):
            await self.host.respond("give me a question about movies", "x", self.personality, None, 7, self.author)
            self.bank.end_round(self.bank.active_round(7), "revealed")
            await self.host.respond("QUESTION", "x", self.personality, None, 7, other)
        self.assertEqual(self.bank.active_round(7).question.category, "Film & TV")

    async def test_model_cannot_deny_a_live_question(self):
        self.start_paris()
        seen = {}
        def confused(prompt, personality, context, tools, run_tool, extra):
            seen["rules"] = extra
            return "There's no live question on my board!"
        with patch.object(self.host, "ask_llm_with_tools", side_effect=confused):
            reply = await self.host.respond("hint", "x", self.personality, None, 7, self.author)
        self.assertIn("A question IS live", seen["rules"])
        self.assertNotIn("no live question", reply)
        self.assertIn("Hint 1/3", reply)

    async def test_topic_name_guess_during_live_round_is_a_guess(self):
        self.start_paris()
        live_id = self.bank.active_round(7).id
        with patch.object(self.host, "_judge", return_value=False):
            reply = await self.host.respond("Mario Brothers", "x", self.personality, None, 7, self.author)
        self.assertEqual(reply, self.host.REACT_WRONG)
        self.assertEqual(self.bank.active_round(7).id, live_id)

    async def test_new_csv_files_import_on_startup(self):
        data = Path(self.tmp.name) / "data"
        data.mkdir()
        (data / "extra.csv").write_text(
            "question,answer,category\nWhat is Bluey's breed of dog?,Blue Heeler,Film & TV\n", encoding="utf-8")
        with patch.object(self.host, "DATA_DIR", data):
            self.host.sync_data_dir(self.bank)
            self.host.sync_data_dir(self.bank)  # unchanged file is skipped
        self.assertEqual(self.bank.question_count(), 8)

    async def test_categories_listing_includes_topics(self):
        import trivia_tools
        with patch.object(trivia_tools, "MIN_TOPIC_COUNT", 1):
            reply = await self.host.run_slash(7, self.author, "list_categories")
        self.assertIn("Popular topics:", reply)
        self.assertIn("Dragon Ball", reply)

    async def test_tool_failure_falls_back_to_regex(self):
        with patch.object(self.host, "ask_llm_with_tools", side_effect=RuntimeError("no tool endpoints")):
            reply = await self.host.respond("quiz me on geography", "x", self.personality, None, 7, self.author)
        self.assertIn("What is the capital of France?", reply)
        self.assertIn("DING DING DING!", reply)

    async def test_direct_correct_guess_skips_agent_loop(self):
        ToolSession(self.bank, 7, 1, "x").run("get_question", {"category": "Geography"})
        with patch.object(self.host, "ask_llm_with_tools") as loop:
            reply = await self.host.respond("Paris", "x", self.personality, None, 7, self.author)
        loop.assert_not_called()
        self.assertIn("**Seth** got it", reply)

    async def test_reply_prefix_is_stripped_before_grading(self):
        ToolSession(self.bank, 7, 1, "x").run("get_question", {"category": "Geography"})
        prompt = '[replying to Bob: "🎯 TRIVIA · Geography"]\nParis'
        reply = await self.host.respond(prompt, "x", self.personality, None, 7, self.author)
        self.assertIn("got it", reply)

    async def test_channel_answer_wins_and_chatter_is_ignored(self):
        ToolSession(self.bank, 7, 1, "x").run("get_question", {"category": "Geography"})
        self.assertIsNone(await self.host.answer_from_channel(7, self.author, "lol what"))
        self.assertIsNone(await self.host.answer_from_channel(7, self.author, "london"))
        reply = await self.host.answer_from_channel(7, self.author, "paris")
        self.assertIn("**Seth** got it! Answer: **Paris**", reply)
        self.assertIsNone(await self.host.answer_from_channel(7, self.author, "paris"))  # round over

    async def test_slash_commands_use_no_llm(self):
        with patch.object(self.host, "ask_llm") as llm_call:
            reply = await self.host.run_slash(7, self.author, "get_question", {"category": "history"})
            skip = await self.host.run_slash(7, self.author, "reveal_answer")
            nothing = await self.host.run_slash(7, self.author, "give_hint")
        llm_call.assert_not_called()
        self.assertIn("TRIVIA", reply)
        self.assertIn("The answer was", skip)
        self.assertIn("No live question", nothing)


if __name__ == "__main__":
    unittest.main()


class BotReactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_wrong_guess_becomes_reaction(self):
        from unittest.mock import AsyncMock
        import bot
        message = SimpleNamespace(add_reaction=AsyncMock(), channel=SimpleNamespace(id=7, send=AsyncMock()))
        await bot.react_wrong(message)
        message.add_reaction.assert_awaited_once_with("❌")
        message.channel.send.assert_not_awaited()

    def test_slash_commands_get_text(self):
        import trivia_host
        self.assertEqual(trivia_host.as_text(trivia_host.REACT_WRONG), "❌ Not quite!")
        self.assertEqual(trivia_host.as_text("hi"), "hi")


class ChannelExclusivityTests(unittest.TestCase):
    TRIVIA, TEST, GENERAL = 1560763584605192232, 1512294453921058846, 1512162994765824073

    def setUp(self):
        import trivia_host
        self.host = trivia_host
        self.patches = [
            patch.object(trivia_host, "ENABLED", True),
            patch.object(trivia_host, "EXCLUSIVE", True),
            patch.object(trivia_host, "CHANNEL_IDS", frozenset({self.TRIVIA, self.TEST})),
            patch.object(trivia_host, "BOB_ONLY_CHANNEL_IDS", frozenset({self.TRIVIA})),
            patch.object(trivia_host, "HOST_NAME", "Bob"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_channel_rules(self):
        bob, krog = SimpleNamespace(name="Bob"), SimpleNamespace(name="Krog")
        # Trivia channel: Bob only.
        self.assertTrue(self.host.bob_only_channel(self.TRIVIA))
        self.assertTrue(self.host.allowed_here(bob, self.TRIVIA))
        self.assertFalse(self.host.allowed_here(krog, self.TRIVIA))
        # Test channel: everyone, including Bob, and trivia works there.
        self.assertFalse(self.host.bob_only_channel(self.TEST))
        self.assertTrue(self.host.allowed_here(bob, self.TEST))
        self.assertTrue(self.host.allowed_here(krog, self.TEST))
        self.assertTrue(self.host.channel_enabled(self.TEST))
        # Everywhere else: no Bob, no trivia.
        self.assertFalse(self.host.allowed_here(bob, self.GENERAL))
        self.assertTrue(self.host.allowed_here(krog, self.GENERAL))
        self.assertFalse(self.host.channel_enabled(self.GENERAL))

    def test_bob_elsewhere_points_to_trivia_channel(self):
        import bot
        msg = bot._not_here_message(SimpleNamespace(name="Bob"))
        self.assertIn(f"<#{self.TRIVIA}>", msg)
        self.assertNotIn(str(self.TEST), msg)  # don't advertise the test channel

    def test_random_picks_and_name_list(self):
        import bot
        for _ in range(20):
            self.assertNotEqual(bot.resolve_personality(None).name, "Bob")
        self.assertNotIn("Bob", bot.get_no_name_message(self.GENERAL))
        self.assertIn("Bob", bot.get_no_name_message(self.TEST))


class CheapModeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import trivia_host
        self.host = trivia_host
        self.tmp = tempfile.TemporaryDirectory()
        self.bank = make_bank(self.tmp.name)
        self.p = SimpleNamespace(name="Bob", system_prompt="", response_style=SimpleNamespace(min_words=1, max_words=50))
        self.patches = [patch.object(trivia_host, k, v) for k, v in {
            "ENABLED": True, "CHANNEL_IDS": frozenset(), "_bank": self.bank, "LLM_MODE": "judge_only", "MODEL_TALKS": False, "FREE_ONLY": False}.items()]
        self.patches += [patch.object(trivia_host, "ask_llm", side_effect=AssertionError("no talking")),
                         patch.object(trivia_host, "ask_llm_with_tools", side_effect=AssertionError("no talking"))]
        for x in self.patches:
            x.start()
        self.me = SimpleNamespace(id=1, display_name="Solo")

    async def asyncTearDown(self):
        for x in self.patches:
            x.stop()
        self.host._CHANNEL_SUBJECT.clear()
        self.tmp.cleanup()

    async def test_full_round_without_talking_model(self):
        with patch.object(self.host, "_judge", side_effect=AssertionError("no judge for clear cases")):
            q = await self.host.respond("give me a question about geography", "x", self.p, None, 7, self.me)
            self.assertIn("TRIVIA", q)
            self.assertEqual(await self.host.respond("london", "x", self.p, None, 7, self.me), self.host.REACT_WRONG)
            hint = await self.host.respond("hint", "x", self.p, None, 7, self.me)
            self.assertIn("Hint 1/3", hint)
            win = await self.host.respond("paris", "x", self.p, None, 7, self.me)
            self.assertIn("got it", win)
            chat = await self.host.respond("how are you doing today bob", "x", self.p, None, 7, self.me)
            self.assertTrue(chat)

    async def test_close_call_still_uses_judge(self):
        ToolSession(self.bank, 7, 1, "x").run("get_question", {"category": "Geography"})
        with patch.object(self.host, "_judge", return_value=True) as judge:
            reply = await self.host.respond("pretty sure it's paris, france, the city of love", "x", self.p, None, 7, self.me)
        judge.assert_called_once()
        self.assertIn("got it", reply)


class ConfidenceGradingTests(unittest.TestCase):
    def test_filler_numbers_order(self):
        from trivia_grading import assess, Verdict
        self.assertIs(assess("um i think its paris lol", ["Paris"])[0], Verdict.CORRECT)
        self.assertIs(assess("five", ["5"])[0], Verdict.CORRECT)
        self.assertIs(assess("mccartney paul", ["Paul McCartney"])[0], Verdict.CORRECT)
        self.assertIs(assess("spiderman", ["Spider-Man"])[0], Verdict.CORRECT)
        self.assertIs(assess("lincoln", ["Abraham Lincoln"])[0], Verdict.CLOSE)
        self.assertIs(assess("london", ["Paris"])[0], Verdict.WRONG)

    def test_win_deck_cycles_all_100(self):
        import trivia_lines
        deck = trivia_lines.Deck(trivia_lines.WIN_LINES)
        self.assertEqual(len(set(deck.draw() for _ in range(100))), 100)

