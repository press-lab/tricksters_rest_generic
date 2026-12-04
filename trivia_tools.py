"""Trivia tools the host LLM can call, plus deterministic fallbacks.

Code owns the game: questions come from the bank, grading is deterministic
(with an optional injected judge for close calls), and anything players must
see verbatim (question text, revealed answers, hints) is emitted as a display
block by code rather than trusted to the LLM to copy correctly.

No discord/config/llm imports here so the whole game loop is unit-testable.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from trivia_bank import DIFFICULTIES, Question, Round, RoundResult, TriviaBank
from trivia_grading import Verdict, grade, hint_for
from trivia_topics import find_topic

logger = logging.getLogger("discord_ask_bot.trivia")

MAX_HINTS = 3
GUESS_LIMIT = 0  # wrong guesses per player per question before ⛔; 0 = unlimited
QUEUED_NOTICE = "⏳ One question at a time! Answer the current one, ask for a hint, or say **skip**."
REPLACE_AFTER_SECONDS = 120   # someone else's live question can only be replaced after this long
LATE_ANSWER_SECONDS = 30      # answers to a question skipped/revealed this recently still count
MIN_TOPIC_COUNT = 3  # don't advertise topics with fewer questions than this

# Judge: (guess, question) -> True/False, or None if unavailable.
# Judge: (guess, question) -> True (correct), False (wrong answer), "chat" (not an answer at all), None (unavailable)
Judge = Callable[[str, Question], "bool | str | None"]
CHAT = "chat"

# (round_id, user_id) pairs that already used their one appeal. Resets on restart, which is fine.
_APPEALS: set[tuple[int, int | None]] = set()

# Round-end listeners. A points system subscribes here later; nothing does yet.
ROUND_END_LISTENERS: list[Callable[[RoundResult], None]] = []


# Extra lines shown under a win (the points system adds "+15 pts (steal +3)").
WIN_DECORATORS: list[Callable[[RoundResult], "str | None"]] = []

# Points-system hooks: (period) -> table text, and (user_id, user_name) -> stats text.
LEADERBOARD_TEXT: list[Callable[[str], str]] = []
PLAYER_TEXT: list[Callable[[object, str], str]] = []


def win_extras(result: RoundResult) -> str:
    lines = []
    for decorate in WIN_DECORATORS:
        try:
            line = decorate(result)
        except Exception:
            logger.exception("Trivia win decorator failed")
            line = None
        if line:
            lines.append(line)
    return (" " + " ".join(lines)) if lines else ""


def emit_round_end(result: RoundResult) -> None:
    for listener in ROUND_END_LISTENERS:
        try:
            listener(result)
        except Exception:
            logger.exception("Trivia round-end listener failed")


TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "get_question",
            "description": (
                "Start a new trivia question for the channel. Use only when a player asks for "
                "trivia, a question, another one, or a specific subject. Subjects can be broad "
                "categories (history, music) or specific topics (Harry Potter, Dragon Ball Z, Marvel, "
                "the NFL, recent pop culture). The question is shown to players automatically below "
                "your message."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": (
                            "The subject the player asked for, in their words, e.g. 'history', "
                            "'Harry Potter', 'DBZ', 'recent movies'. Omit only if they asked for any question."
                        ),
                    },
                    "difficulty": {"type": "string", "enum": list(DIFFICULTIES)},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_answer",
            "description": "Grade the current speaker's guess for the live question. Never decide correctness yourself.",
            "parameters": {
                "type": "object",
                "properties": {"answer": {"type": "string", "description": "The player's guess, as they wrote it."}},
                "required": ["answer"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "give_hint",
            "description": "Give a hint for the live question when a player asks for one.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reveal_answer",
            "description": "End the live question and reveal the answer when players give up or want to skip.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_categories",
            "description": (
                "List trivia categories and popular specific topics when a player asks what's available. "
                "Pass a category to list the topics inside it."
            ),
            "parameters": {
                "type": "object",
                "properties": {"category": {"type": "string", "description": "Optional category to drill into."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "appeal",
            "description": (
                "When the speaker disputes a ruling on their own answer (\"I was robbed\", \"that should "
                "count\", \"I was right\"), re-judge their last answer on the current or just-finished "
                "question. If upheld they get the win. Each player gets one appeal per question."
            ),
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string", "description": "Why they think it counts, in their words."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "flag_question",
            "description": (
                "Only when a player says the question itself or its answer key is factually wrong or broken. "
                "It is removed from rotation for the bot owner to review. NOT for 'that's not the category I "
                "asked for': for that, apologize and call get_question with the subject they wanted."
            ),
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string", "description": "What they say is wrong with it."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "question_stats",
            "description": (
                "Count the questions in the bank (optionally for one subject) grouped by difficulty, category, "
                "or topic. Use for 'how many X questions', 'breakdown by difficulty', 'table of questions'. "
                "Never start a question for these requests. The table is shown to players automatically."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string", "description": "Category or topic, e.g. 'Lord of the Rings'. Omit for everything."},
                    "group_by": {"type": "string", "enum": ["difficulty", "category", "topic"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "leaderboard",
            "description": "Show the points leaderboard when players ask about scores, standings, or who's winning.",
            "parameters": {
                "type": "object",
                "properties": {"period": {"type": "string", "enum": ["week", "all"],
                                          "description": "This week (default) or all time."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "my_score",
            "description": "Show the speaker's own points, rank, and streaks when they ask about their score.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "current_question",
            "description": "Look up the live question (text, category, hints used). Does not include the answer.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

HOST_RULES = """\
== TRIVIA HOST RULES (authoritative) ==
You can run a channel-wide trivia game with tools, but most messages are just conversation.
- Chat normally by default. Greetings, small talk, questions about you, or someone just saying your name are NOT requests for trivia. Do not push trivia on anyone.
- Only call get_question when the speaker clearly asks for a trivia question (e.g. "give me a question", "trivia time", "another one", "quiz me on history"). Never invent trivia questions yourself.
- "What categories/topics do you have?": call list_categories.
- The question, hints, and revealed answers are displayed automatically right below your message. Do not repeat the question text and do not write hints or answers yourself.
- Code handles wrong guesses silently (a ❌ reaction). Never announce that a round is over, closed, or "on ice"; only reveal_answer or a correct answer ends a round.
- You do not know the answer to a live question. Never guess it, hint at it, or confirm a guess. If the speaker is clearly answering, call check_answer.
- Hint requests: call give_hint. Never make up hints or clues yourself, not even a year or a first letter. Give up / skip / "what was it" / "what's the answer": call reveal_answer right away.
- If the speaker disputes a ruling on their answer ("I was robbed", "that should count"): call appeal. If they say the question or answer key itself is wrong: call flag_question. Never decide appeals yourself.
- Questions about the question bank itself ("how many Harry Potter questions", "table by difficulty"): call question_stats. Never start a round for these.
- If the speaker says not to give them a question, don't.
- Never type out question cards, tables, hints, or answers yourself; code displays them.
- Score questions ("leaderboard", "who's winning", "what's my score"): call leaderboard or my_score.
- Keep it short and in character.
"""

# Explicit requests only: ordinary chat ("another thing...", "I love trivia") must not start a round.
_INTENT_QUESTION = re.compile(
    r"\b(give|hit|throw|send|toss|ask|quiz|test)\s+(me|us)\b.{0,40}\b(question|trivia|quiz|one)\b|"
    r"\b(quiz)\s+(me|us)\b|"
    r"\b(trivia|quiz)\s+(time|me|us|question|round|please|pls)\b|"
    r"\b(another|next|new|different)\s+(trivia\s+)?question\b|"
    r"\b(question|trivia|quiz)\s+(about|on|from|in)\b|"
    r"\b(start|play|begin|run|do)\s+(a\s+|some\s+|the\s+)?(trivia|quiz)\b|"
    r"\blet'?s\s+(play|do)\s+(some\s+)?(trivia|a\s+quiz)\b|"
    r"^\W*(trivia|quiz|question)\W*$|"
    r"\b(new|next|different|another)\s+(category|topic|subject)\b|\b(category|topic|subject)\s*[,:]\s*\w",
    re.I,
)
# Short follow-ups that only mean "new question" right after a round.
_INTENT_STATS = re.compile(
    r"\b(how many|count|number of|stats|statistics|breakdown|table|tally|totals?)\b.{0,60}\bquestions?\b|"
    r"\bquestions?\b.{0,40}\b(by|per)\s+(difficulty|category|categories|topic|topics)\b",
    re.I,
)
_INTENT_LEADERBOARD = re.compile(
    r"\b(leaderboard|leader board|scoreboard|standings|rankings|top players|who'?s winning|"
    r"what'?s the score|high ?scores?)\b", re.I,
)
_INTENT_MY_SCORE = re.compile(
    r"\b(my (score|points|stats|rank|streak)|how many points (do )?i|what'?s my (score|rank))\b", re.I,
)
_NEGATED = re.compile(
    r"\b(do not|don'?t|dont|no more|stop|quit|enough|without)\b.{0,30}\b(questions?|trivia|quiz)\b", re.I,
)
_MORE_TOPIC = re.compile(r"^\W*(more|another|next|again)\b", re.I)
_GROUP_BY = re.compile(r"\b(by|per)\s+(difficulty|category|categories|topic|topics)\b", re.I)
_INTENT_FOLLOWUP = re.compile(r"^\W*(another( one)?|next( one)?|one more|again|go again|more)\W*$", re.I)
_INTENT_REVEAL = re.compile(
    r"\b(i give up|we give up|give up|i give|skip (it|this|this one)|reveal( it| the answer)?|i pass|"
    r"what was (it|the answer)|tell (me|us) the answer|what'?s the answer|what is the answer|"
    r"just tell (me|us)|tell (me|us) (what it is|already))\b|\bwhat (is|was) it,? then\b|^\W*what is it\W*$",
    re.I,
)
_INTENT_APPEAL = re.compile(
    r"\b(robbed|appeal|should(\s*'?ve| have)? (count|counted)|that (should )?counts?|i was right|i'?m right|"
    r"that'?s (basically |technically |literally )?(right|correct)|close enough|recount)\b",
    re.I,
)
_INTENT_FLAG = re.compile(
    r"\b(flag|report)\b.{0,20}\bquestion\b|\bbroken question\b|"
    r"\bquestion (is|was) (wrong|broken|incorrect)\b|\banswer (key )?(is|was) (wrong|incorrect)\b",
    re.I,
)
_INTENT_HINT = re.compile(r"\b(hint|clue)\b", re.I)
_INTENT_CATEGORIES = re.compile(
    r"\bcategor(y|ies)\b|\b(what|which)\s+(topics|subjects)\b|\btopics\s+(do|can)\b", re.I,
)
_CATEGORY_PHRASE = re.compile(r"\b(?:about|on|from|in|category[:\s]+)\s+([\w &'/-]{3,40})", re.I)
_TRIVIA_WORD = re.compile(r"\b(trivia|questions?|quiz)\b", re.I)
_LIKES = re.compile(r"\b(love|like|hate|enjoy|loved|liked)\b", re.I)
_DIFFICULTY = re.compile(r"\b(easy|medium|hard)\b", re.I)
PLACEHOLDER_PREFIX = "[The current speaker called your name"


def is_placeholder(text: str) -> bool:
    """bot.py substitutes this when someone pings a character with no message."""
    return text.strip().startswith(PLACEHOLDER_PREFIX)


_AGAIN = re.compile(r"\b(try again|again|another|more|same)\b", re.I)
_NEXT_TOO = re.compile(r"\b(try again|another|new one|new question|next one|next question|one more|go again)\b", re.I)


def wants_same_subject(text: str) -> bool:
    return bool(text) and bool(_AGAIN.search(text))


def wants_next_question(text: str) -> bool:
    """"skip it and try again": reveal AND start a new one."""
    return bool(text) and bool(_NEXT_TOO.search(text))


def blocks_new_question(text: str) -> bool:
    """Requests where starting a round would be wrong: stats questions, or "don't give me a question"."""
    return bool(text) and bool(_INTENT_STATS.search(text) or _NEGATED.search(text))


def detect_intent(text: str, recent_round: bool = False, live: bool = False) -> str | None:
    if not text or is_placeholder(text):
        return None
    if _INTENT_MY_SCORE.search(text):
        return "my_score"
    if _INTENT_LEADERBOARD.search(text):
        return "leaderboard"
    if _INTENT_STATS.search(text):
        return "question_stats"  # "how many LOTR questions by difficulty" is not a request to play
    if _INTENT_HINT.search(text):
        return "give_hint"
    if _INTENT_FLAG.search(text):
        return "flag_question"
    if _INTENT_APPEAL.search(text):
        return "appeal"
    if _INTENT_REVEAL.search(text):
        return "reveal_answer"
    if _NEGATED.search(text):
        return None  # "do not give me another question"
    if _INTENT_QUESTION.search(text):
        return "get_question"
    if _INTENT_CATEGORIES.search(text):
        return "list_categories"
    if _TRIVIA_WORD.search(text) and find_topic(text) and not _LIKES.search(text):
        return "get_question"  # "harry potter trivia", "a dbz question pls"
    m = _BARE_SUBJECT_REQUEST.match(text)
    if m and not (set(m.group(1).lower().split()) & _CHAT_WORDS):
        return "get_question"  # the whole message is "<subject> question": "Sengoku Jidai question"
    if _MORE_TOPIC.search(text) and find_topic(text):
        return "get_question"  # "MORE DBZ", "another harry potter one"
    if recent_round and _INTENT_FOLLOWUP.search(text):
        return "get_question"
    if recent_round and not live and len(text.split()) <= 4 and find_topic(text) and not _LIKES.search(text):
        return "get_question"  # just "DBZ" right after a round
    return None


_SUBJECT_PATTERNS = (
    re.compile(r"\b(?:category|topic|subject)\s*[,:]?\s+([\w &'/.-]{2,40})", re.I),
    re.compile(r"\b(?:about|on|from)\s+([\w &'/.-]{2,40})", re.I),
    re.compile(r"\b(?:a|an|some|another|more|one)\s+([\w &'/.-]{2,40}?)\s+(?:question|trivia|quiz|one)\b", re.I),
    re.compile(r"^\W*(?:give me |hit me with )?([\w &'/.-]{2,40}?)\s+(?:question|trivia|quiz)s?\b", re.I),
)
_GENERIC_WORDS = {
    "a", "an", "the", "new", "another", "next", "different", "random", "good", "fun", "quick", "real", "tough",
    "simple", "any", "some", "one", "more", "trivia", "question", "questions", "please", "pls", "me", "give",
    "easy", "medium", "hard", "other", "fresh", "bob", "hit", "with", "us", "my", "your", "this", "that",
}
_RANDOM_REQUEST = re.compile(
    r"\b(random|anything|any (question|category|topic|subject)|surprise me|whatever|dealer'?s choice|"
    r"doesn'?t matter|don'?t care)\b", re.I)


def extract_subject(text: str) -> str | None:
    """The subject a player named: "give me a video game question" -> "video game"."""
    if not text:
        return None
    for pattern in _SUBJECT_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        words = [w for w in re.split(r"[\s,.!?]+", m.group(1)) if w]
        while words and words[0].lower() in _GENERIC_WORDS:
            words = words[1:]
        while words and words[-1].lower() in _GENERIC_WORDS:
            words = words[:-1]
        if words:
            return " ".join(words)
    return None


_BARE_SUBJECT_REQUEST = re.compile(
    r"^\W*(?:an?\s+)?([\w&'.-]+(?:\s+[\w&'.-]+){0,3})\s+(?:question|trivia|quiz)s?(?:\s+(?:please|pls|plz))?\W*$", re.I,
)
_CHAT_WORDS = {
    "what", "that", "this", "was", "is", "weird", "hard", "dumb", "stupid", "good", "great", "tough", "crazy",
    "nice", "cool", "bad", "easy", "last", "first", "previous", "same", "your", "my", "the", "lol", "wow",
    "love", "hate", "best", "worst", "trick", "fair", "unfair", "wrong",
}


def wants_random(text: str) -> bool:
    return bool(text) and bool(_RANDOM_REQUEST.search(text))


def extract_question_args(text: str) -> dict:
    args: dict = {}
    subject = find_topic(text) or extract_subject(text)
    if subject and not wants_random(text):
        args["category"] = subject
    d = _DIFFICULTY.search(text)
    if d:
        args["difficulty"] = d.group(1).lower()
    return args


def question_tags(q: Question, topic: str | None = None) -> str:
    return " · ".join(x for x in (q.category, topic, q.difficulty.capitalize() if q.difficulty else "") if x)


def format_question(q: Question, topic: str | None = None) -> str:
    return f"🎯 **TRIVIA** · {question_tags(q, topic)}\n> {q.question}\n*First correct answer in chat wins.*"


@dataclass(frozen=True)
class Card:
    """A question just posted. The Discord layer shows it as an embed with Hint/Next buttons."""
    round_id: int
    question: Question
    topic: str | None
    text: str  # the plain-text form (format_question), used when an embed can't be sent


def format_table(title: str, key_header: str, rows: list[tuple[str, int]], limit: int = 25) -> str:
    rows = rows[:limit]
    width = max([len(key_header), len("Total"), *(len(k) for k, _ in rows)])
    lines = [f"{key_header:<{width}} | Count", f"{'-' * width}-+------"]
    lines += [f"{k:<{width}} | {n:>5}" for k, n in rows]
    lines += [f"{'-' * width}-+------", f"{'Total':<{width}} | {sum(n for _, n in rows):>5}"]
    body = "\n".join(lines)
    return f"📊 **{title}**\n```\n{body}\n```"


def format_win(result: RoundResult) -> str:
    return f"✅ **{result.winner_name}** got it! Answer: **{result.question.answer}**" + win_extras(result)


def format_reveal(q: Question) -> str:
    return f"📢 The answer was **{q.answer}**"


@dataclass
class ToolSession:
    """One host turn. Runs tools against the bank and collects display blocks."""
    bank: TriviaBank
    channel_id: int
    speaker_id: int | None
    speaker_name: str | None
    judge: Judge | None = None
    blocks: list[str] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    outcomes: list[tuple[str, dict]] = field(default_factory=list)
    results: list[RoundResult] = field(default_factory=list)
    posted_question: bool = False
    card: Card | None = None  # set when this turn posted a question
    allow_new_question: bool = True
    request_text: str = ""
    # Set when the player asked for a subject we don't have, so the model can't quietly swap in a random one.
    missing_subject: str | None = None
    # Subject of this channel's previous request, reused for "try again" / "another one".
    last_subject: str | None = None
    reuse_subject: bool = False
    chosen_subject: str | None = None
    queued: bool = False  # a new-question request was refused because another question is live
    # True when the message was aimed at the host: let the LLM judge even answers code calls wrong.
    judge_all: bool = True
    # Second-look judge for appeals: (guess, question, reason) -> True/False/None
    appeal_judge: "Callable[[str, Question, str], bool | None] | None" = None

    def run(self, name: str, args: dict | None = None) -> dict:
        args = args or {}
        self.calls.append(name)
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {"error": f"unknown tool {name}"}
        try:
            result = handler(**{k: v for k, v in args.items() if isinstance(k, str)})
        except Exception as error:
            logger.exception("Trivia tool %s failed", name)
            result = {"error": str(error)}
        self.outcomes.append((name, result))
        return result

    def _end(self, rnd: Round, outcome: str, **winner) -> RoundResult | None:
        result = self.bank.end_round(rnd, outcome, **winner)
        if result is not None:
            self.results.append(result)
            emit_round_end(result)
        return result

    def _tool_get_question(self, category=None, difficulty=None, **_) -> dict:
        category = str(category).strip() if category else None
        difficulty = str(difficulty).strip().lower() if difficulty else None
        if not self.allow_new_question:
            return {"error": "The player did not ask for a question. Just chat with them."}
        if self.posted_question:
            return {"error": "A question was already posted this turn."}
        selection = None
        winter = self.bank.is_winter_channel(self.channel_id)
        if winter:
            # December dry run: every question here is winter, whatever subject was asked for.
            if category:
                self.blocks.append("🎄 It's winter-question season in here, so this one's festive!")
            category = None
        if winter:
            pass
        elif not category and self.request_text and not wants_random(self.request_text):
            # The model didn't pass a subject; use one the player clearly named ("a video game question").
            category = find_topic(self.request_text) or extract_subject(self.request_text)
        if not winter and not category and self.reuse_subject and self.last_subject:
            category = self.last_subject  # the channel keeps its subject until someone picks another
        if category:
            selection = self.bank.resolve(category)
        if category is None and selection is None and self.missing_subject and not winter:
            return {
                "error": f"The player asked for '{self.missing_subject}', which isn't in the bank. Don't substitute "
                "a random question. Tell them it's not available and suggest a category or topic they could pick.",
            }
        if category and selection is None:
            self.missing_subject = category
            return {
                "error": f"No questions about '{category}' yet. Tell the player; don't swap in a random question.",
                "available_categories": [c for c, _ in self.bank.categories()[:25]],
                "popular_topics": [t for t, _ in self.bank.topics()[:25]],
            }
        q = self.bank.pick_question(self.channel_id, None, difficulty, selection)
        if q is None and difficulty:
            q = self.bank.pick_question(self.channel_id, None, None, selection)
        if q is None and selection is not None:
            # Topic ran dry: say so on the board and keep the game going with something else.
            self.blocks.append(f"📭 Out of fresh **{selection.label}** questions for now, so here's something different!")
            selection, category = None, None
            q = self.bank.pick_question(self.channel_id, None, difficulty, None)
        if q is None:
            return {"error": "The question bank is empty."}

        live = self.bank.active_round(self.channel_id)
        if self.question_is_queued():
            self.queued = True
            self.blocks.append(QUEUED_NOTICE)
            return {"error": "Another player's question is still live. Tell them to answer it, get a hint, or say "
                             "skip first. Don't say a new question is coming."}

        previous = None
        if live is not None and self._end(live, "replaced") is not None:
            previous = live.question.answer
            self.blocks.append(f"📢 Previous answer: **{previous}**")

        rnd = self.bank.start_round(self.channel_id, q, self.speaker_id, self.speaker_name)
        self.posted_question = True
        self.chosen_subject = category if selection is not None else None
        self.missing_subject = None
        topic = selection.label if selection and selection.kind != "category" else None
        self.blocks.append(format_question(q, topic))
        self.card = Card(rnd.id, q, topic, self.blocks[-1])
        return {
            "status": "posted",
            "subject": selection.label if selection else "random",
            "category": q.category,
            "difficulty": q.difficulty or "unrated",
            "question": q.question,
            "previous_question_answer": previous,
            "note": "Shown to players below your message. Don't repeat it.",
        }

    def question_is_queued(self) -> bool:
        """True when someone else's question is still live and too fresh to replace."""
        live = self.bank.active_round(self.channel_id)
        return (
            live is not None
            and live.started_by_id != self.speaker_id
            and time.time() - live.started_at < REPLACE_AFTER_SECONDS
        )

    def _late_answer(self, answer: str, judge_wrong: bool = False) -> dict | None:
        """
        Credit an answer to a question that was skipped or revealed seconds ago. Returns None when
        there's no such question; otherwise a check_answer-style result.
        """
        closed = self.bank.recently_closed(self.channel_id, LATE_ANSWER_SECONDS)
        attempted = False
        for rnd in closed:
            ruling = judge_attempt(answer, rnd.question, self.judge, judge_wrong=judge_wrong)
            attempted = attempted or ruling == "wrong"
            if ruling != "correct":
                continue
            result = self.bank.overturn(rnd, self.speaker_id, self.speaker_name, answer)
            if result is None:
                continue
            self.results.append(result)
            emit_round_end(result)
            self.blocks.append(f"✅ Just in time! **{self.speaker_name}** got the previous question: "
                               f"**{rnd.question.answer}**" + win_extras(result))
            return {"correct": True, "late": True, "answer": rnd.question.answer, "winner": self.speaker_name,
                    "note": "This answered the PREVIOUS question, which just ended. Any current question is still live."}
        if not closed:
            return None
        return {"correct": False, "attempt": attempted}

    def _tool_check_answer(self, answer="", **_) -> dict:
        answer = str(answer or "")
        if not answer.strip():
            return {"correct": False}
        live = self.bank.active_round(self.channel_id)
        if live is None:
            return (self._late_answer(answer, judge_wrong=self.judge_all)
                    or {"error": "No live question. Offer to start one.", "attempt": False})
        if GUESS_LIMIT and self.bank.wrong_attempts(live.id, self.speaker_id) >= GUESS_LIMIT:
            return {"correct": False, "attempt": True, "limited": True,
                    "note": f"This player used all {GUESS_LIMIT} guesses on this question."}
        ruling = judge_attempt(answer, live.question, self.judge, judge_wrong=self.judge_all)
        correct = ruling == "correct"
        if ruling != "chat":
            self.bank.record_attempt(live.id, self.speaker_id, self.speaker_name, answer, correct)
        if not correct:
            late = self._late_answer(answer)
            if late and late.get("correct"):
                return late
            return {"correct": False, "attempt": ruling == "wrong"}
        result = self._end(
            live, "correct",
            winner_id=self.speaker_id, winner_name=self.speaker_name, winning_text=answer,
        )
        if result is None:
            return {"correct": False, "note": "Someone else already answered it."}
        self.blocks.append(format_win(result))
        return {"correct": True, "answer": live.question.answer, "winner": self.speaker_name}

    def _tool_give_hint(self, **_) -> dict:
        live = self.bank.active_round(self.channel_id)
        if live is None:
            return {"error": "No live question."}
        if live.hints_used >= MAX_HINTS:
            return {"error": "Out of hints. Players can guess or give up."}
        level = self.bank.add_hint(live.id)
        hint = hint_for(live.question.answer, level)
        self.blocks.append(f"💡 Hint {level}/{MAX_HINTS}: `{hint}`")
        return {"hint_level": level, "note": "Hint shown to players below your message."}

    def _tool_reveal_answer(self, **_) -> dict:
        live = self.bank.active_round(self.channel_id)
        if live is None:
            return {"error": "No live question."}
        if self._end(live, "revealed") is None:
            return {"error": "That question just ended."}
        self.blocks.append(format_reveal(live.question))
        return {"answer": live.question.answer, "question": live.question.question}

    def _tool_list_categories(self, category=None, **_) -> dict:
        cats = self.bank.categories()
        if not cats:
            return {"error": "The question bank is empty."}
        if category:
            matched = self.bank.match_category(str(category))
            if matched:
                topics = self.bank.topics(matched, min_count=2)
                if topics:
                    self.blocks.append(
                        f"🏷️ Topics in {matched}: " + ", ".join(f"{t} ({n})" for t, n in topics[:30])
                    )
                    return {"category": matched, "topics": [t for t, _ in topics[:30]],
                            "note": "Shown to players below your message."}
        topics = self.bank.topics(named_only=True, min_count=MIN_TOPIC_COUNT)
        self.blocks.append("📚 Categories: " + ", ".join(f"{c} ({n})" for c, n in cats[:30]))
        if topics:
            self.blocks.append("🏷️ Popular topics: " + ", ".join(f"{t} ({n})" for t, n in topics[:30]))
        self.blocks.append("*Ask for any of these, or name something specific and I'll dig.*")
        return {
            "categories": [c for c, _ in cats[:30]],
            "popular_topics": [t for t, _ in topics[:30]],
            "note": "Shown to players below your message.",
        }

    def _tool_appeal(self, reason="", **_) -> dict:
        last = self.bank.last_round(self.channel_id)
        if last is None:
            return {"error": "There's no question to appeal."}
        rnd, outcome = last
        if outcome == "correct":
            return {"upheld": False, "note": "Someone already won that question, so it can't be appealed."}
        key = (rnd.id, self.speaker_id)
        if key in _APPEALS:
            return {"upheld": False, "note": "This player already used their appeal on this question."}
        attempt = self.bank.last_wrong_attempt(rnd.id, self.speaker_id)
        if attempt is None:
            return {"upheld": False, "note": "No answer from this player on that question was ruled wrong."}
        if self.appeal_judge is None:
            return {"error": "The judge is unavailable right now. Try again in a minute."}
        _APPEALS.add(key)
        verdict = self.appeal_judge(attempt, rnd.question, str(reason or ""))
        if verdict is None:
            _APPEALS.discard(key)
            return {"error": "The judge is unavailable right now. Try again in a minute."}
        if not verdict:
            self.blocks.append(f"⚖️ Appeal denied: \"{attempt}\" doesn't count.")
            return {"upheld": False, "note": "The judges reviewed it and the ruling stands. Don't reveal the answer."}
        if outcome is None:
            result = self._end(rnd, "correct", winner_id=self.speaker_id, winner_name=self.speaker_name,
                               winning_text=attempt)
        else:
            result = self.bank.overturn(rnd, self.speaker_id, self.speaker_name, attempt)
            if result is not None:
                self.results.append(result)
                emit_round_end(result)
        if result is None:
            return {"upheld": False, "note": "Someone else won it in the meantime."}
        self.blocks.append(
            f"⚖️ Appeal upheld! **{self.speaker_name}** gets the win for \"{attempt}\". "
            f"(Answer key: **{rnd.question.answer}**)" + win_extras(result)
        )
        return {"upheld": True, "answer": rnd.question.answer, "winner": self.speaker_name}

    def _tool_flag_question(self, reason="", **_) -> dict:
        last = self.bank.last_round(self.channel_id)
        if last is None:
            return {"error": "There's no question to flag."}
        rnd, outcome = last
        self.bank.flag_question(rnd.question.id, self.speaker_id, self.speaker_name, str(reason or ""))
        if outcome is None and self._end(rnd, "replaced") is not None:
            self.blocks.append(format_reveal(rnd.question))
        self.blocks.append("🚩 Question flagged and pulled from rotation. The bot owner will review it.")
        return {"flagged": True, "answer": rnd.question.answer}

    def _tool_question_stats(self, subject=None, group_by="difficulty", **_) -> dict:
        group_by = str(group_by or "difficulty").lower().rstrip("s").replace("categorie", "category")
        if group_by not in ("difficulty", "category", "topic"):
            group_by = "difficulty"
        selection = None
        subject = str(subject).strip() if subject else ""
        if not subject and self.request_text:
            topic = find_topic(self.request_text)
            subject = topic or ""
        if subject:
            selection = self.bank.resolve(subject)
            if selection is None:
                return {"error": f"No questions about '{subject}'."}
        rows = self.bank.stats(selection, group_by)
        label = selection.label if selection else "All"
        self.blocks.append(format_table(f"{label} questions by {group_by}", group_by.capitalize(), rows))
        return {"subject": label, "group_by": group_by, "counts": dict(rows),
                "total": sum(n for _, n in rows), "note": "Table shown to players below your message."}

    def _tool_leaderboard(self, period="week", **_) -> dict:
        period = "all" if str(period or "").lower().startswith("all") else "week"
        if not LEADERBOARD_TEXT:
            return {"error": "Points aren't enabled."}
        self.blocks.append(LEADERBOARD_TEXT[0](period))
        return {"period": period, "note": "Leaderboard shown to players below your message. Don't restate it."}

    def _tool_my_score(self, **_) -> dict:
        if not PLAYER_TEXT:
            return {"error": "Points aren't enabled."}
        self.blocks.append(PLAYER_TEXT[0](self.speaker_id, self.speaker_name or "you"))
        return {"note": "Stats shown to the player below your message. Don't restate the numbers."}

    def _tool_current_question(self, **_) -> dict:
        live = self.bank.active_round(self.channel_id)
        if live is None:
            return {"live": False}
        return {
            "live": True,
            "question": live.question.question,
            "category": live.question.category,
            "hints_used": live.hints_used,
        }

    def run_fallback(self, text: str, recent_round: bool = False) -> str | None:
        """Regex routing for when tool calling is unavailable. Returns the tool used."""
        intent = detect_intent(text, recent_round)
        if intent == "get_question":
            self.run(intent, extract_question_args(text))
        elif intent == "leaderboard":
            self.run(intent, {"period": "all" if re.search(r"\ball[- ]?time\b", text, re.I) else "week"})
        elif intent == "question_stats":
            m = _GROUP_BY.search(text)
            self.run(intent, {"group_by": m.group(2)} if m else {})
        elif intent in ("appeal", "flag_question"):
            self.run(intent, {"reason": text})
        elif intent == "list_categories":
            m = _CATEGORY_PHRASE.search(text)
            self.run(intent, {"category": m.group(1).strip()} if m else {})
        elif intent:
            self.run(intent)
        elif self.bank.active_round(self.channel_id) is not None and not is_placeholder(text):
            self.run("check_answer", {"answer": text})
            intent = "check_answer"
        return intent

    def event_summary(self) -> str:
        """Plain-language description of what happened, for a flavor-only LLM call."""
        if not self.outcomes:
            return ""
        lines = [f"- {name}: {json.dumps(result, ensure_ascii=False)}" for name, result in self.outcomes]
        shown = "\n".join(self.blocks) if self.blocks else "(nothing)"
        return "Game actions this turn:\n" + "\n".join(lines) + f"\nAlready displayed to players below your message:\n{shown}"


def judge_attempt(guess: str, question: Question, judge: Judge | None, judge_wrong: bool = False) -> str:
    """
    "correct", "wrong", or "chat". Code accepts clear matches for free. Close calls (and, for messages
    aimed at the host, anything else) go to the LLM judge, which reads the player's whole message.
    """
    verdict = grade(guess, question.accepted)
    if verdict is Verdict.CORRECT:
        return "correct"
    ruling = None
    if judge is not None and (verdict is Verdict.CLOSE or judge_wrong):
        ruling = judge(guess, question)
    if ruling is True:
        return "correct"
    if ruling == CHAT:
        return "chat"
    if ruling is False or verdict is Verdict.CLOSE:
        return "wrong"
    # Code says no match and no judge ruled: a short message is a guess, a long one is probably chat.
    return "wrong" if len(guess.split()) <= 4 else "chat"


def grade_with_judge(guess: str, question: Question, judge: Judge | None, judge_wrong: bool = False) -> bool:
    return judge_attempt(guess, question, judge, judge_wrong) == "correct"
