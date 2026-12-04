"""Bob, the trivia host: Discord-facing glue between the LLM and the trivia game.

Flow for a message addressed to Bob:
  1. If a question is live and the message isn't a request (hint/skip/new
     question), grade it deterministically first. Correct -> Bob celebrates.
  2. Otherwise run the tool-calling agent loop so Bob can start questions,
     give hints, reveal answers, and banter.
  3. If tool calling fails (provider/model can't do it), route with regex and
     make one plain LLM call for flavor. If the LLM is down, use canned lines.
  4. Display blocks (question text, hints, answers) are appended by code.

Plain channel messages (no mention) during a live round are graded with no
LLM call unless the grader says it's a close call.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import random
import re
import time

import december_mode
from config import BASE_DIR, Personality, load_bot_config, settings
from llm import BudgetExhausted, ToolsUnsupported, ask_llm, ask_llm_raw, ask_llm_with_tools
import lore as lore_module
import trivia_points
import trivia_lines
import trivia_tools
from trivia_bank import Question, TriviaBank
from trivia_points import Points
from trivia_grading import Verdict, grade
from trivia_tools import (
    HOST_RULES,
    TOOL_SCHEMAS,
    ToolSession,
    blocks_new_question,
    detect_intent,
    wants_next_question,
    wants_random,
    LATE_ANSWER_SECONDS,
    extract_question_args,
    format_table,
    is_placeholder,
    CHAT,
    QUEUED_NOTICE,
)

logger = logging.getLogger("discord_ask_bot.trivia")

_config = load_bot_config().get("trivia", {})
ENABLED: bool = bool(_config.get("enabled", False))
HOST_NAME: str = str(_config.get("host", "Bob"))
CHANNEL_IDS: frozenset[int] = frozenset(int(c) for c in _config.get("channel_ids", []))
POINTS_ENABLED: bool = bool(_config.get("points_enabled", True))
# Weekly leaderboard resets Monday 00:00 at this offset from UTC (-8 = US Pacific standard time).
WEEK_RESET_UTC_OFFSET: float = float(_config.get("week_reset_utc_offset", 0))
ADMIN_USER_IDS: frozenset[int] = frozenset(int(u) for u in _config.get("admin_user_ids", []))
# "full": Bob talks with the model. "judge_only": canned lines; the model only rules on close answers.
# "off": no model at all (fuzzy matching only).
LLM_MODE: str = str(_config.get("llm_mode", "full")).lower()
# "free": Bob talks through the free OpenRouter model only (never paid); any failure -> canned/deterministic.
FREE_ONLY: bool = LLM_MODE == "free"
MODEL_TALKS: bool = LLM_MODE in ("full", "free")
# Code accepts answers at/above this confidence; below it (but not clearly wrong) the model judges.
import trivia_grading as _grading
_grading.JUDGE_THRESHOLD = float(_config.get("judge_threshold", _grading.JUDGE_THRESHOLD))
MAX_ANSWER_WORDS: int = int(_config.get("max_answer_words", 40))
MAX_JUDGE_CALLS_PER_ROUND: int = int(_config.get("max_judge_calls_per_round", 5))
NO_REPEAT_WINDOW: int = int(_config.get("no_repeat_window", 500))
RECENT_ROUND_SECONDS = 30 * 60  # "another one" only means a new question within 30 min of a round
DB_PATH = BASE_DIR / str(_config.get("database_file", "trivia.sqlite3"))
DATA_DIR = BASE_DIR / str(_config.get("data_dir", "trivia_data"))

_bank: TriviaBank | None = None
_judge_calls: dict[int, int] = {}

_CANNED = {
    "get_question": [
        "Ladies and gentlemen, EYES ON THE BOARD!", "Here it comes, folks!", "Fingers on buzzers!",
        "Lock it in, contestants, this one's the BIG one!", "Don't touch that dial!",
        "Fresh off the prize wheel!", "Survey says... it's question time!", "Let's goooo!",
        "Brought to you by Gristle-Brand Soup. It's soup... probably.", "Show 'em what's behind door number one!",
        "The lights are hot and so is this one!", "Somebody cue the dramatic music!",
    ],
    "give_hint": ["A little help from your pal Bob!", "Bob's feeling generous!", "Psst... don't tell the producers.",
                  "A lifeline, folks!", "Bob slides a little something under the table..."],
    "reveal_answer": ["Ohhh, so close and yet so FAR!", "The board has spoken!", "And the answer WAS...",
                      "(sad trombone)", "Ohhh, the HUMANITY!", "Let's pull back the curtain!"],
    "chat": [
        "Bob's just the host, folks! Ask me for a question anytime.",
        "Love the energy! Say \"give me a question\" and we're LIVE.",
        "Studio's open! Name a topic and I'll fire one off.",
        "Between rounds, Bob just smiles and waves. Want a question?",
    ],
    "check_answer": ["Not quite, keep 'em coming!", "Survey says... nope!"],
    "list_categories": ["Pick your poison, contestants!"],
    "question_stats": ["Let's go to the big board!"],
    "leaderboard": ["Let's check the BIG board, folks!"],
    "my_score": ["Let's see how you're doing, contestant!"],
    "appeal": ["The judges are reviewing the tape..."],
    "flag_question": ["Noted! That one's going back to the writers' room."],
    "win": ["DING DING DING! WE HAVE A WINNER!", "Give it up for our champion!", "HISTORY IN THE MAKING!",
            "(the crowd goes WILD)", "Somebody get this contestant a trophy!", "Survey says... CORRECT!",
            "THAT'S what I'm talking about!", "Lock it in, that's a WINNER!"],
    "streak": ["The streak LIVES!", "Is ANYONE going to stop this?!", "On FIRE, folks!", "Unstoppable!"],
    "steal": ["Stolen right out from under 'em!", "A STEAL, folks!", "Snatched it!"],
    None: ["Bob's on a quick commercial break, folks! Back in a flash."],
}


def bank() -> TriviaBank:
    global _bank
    if _bank is None:
        _bank = TriviaBank(DB_PATH, NO_REPEAT_WINDOW)
        _bank.winter_channels = december_mode.TEST_CHANNEL_IDS
        _bank.winter_everywhere = december_mode.in_december
        sync_data_dir(_bank)
        logger.info("Trivia bank ready: %d questions", _bank.question_count())
        if POINTS_ENABLED:
            enable_points(_bank)
    return _bank


_points: Points | None = None


def enable_points(target: TriviaBank) -> Points:
    """Score every win, show points under win cards, and power the leaderboard tools."""
    global _points
    old = _points
    _points = Points(target, WEEK_RESET_UTC_OFFSET)
    if old is not None and old.award in trivia_tools.ROUND_END_LISTENERS:
        trivia_tools.ROUND_END_LISTENERS.remove(old.award)
    trivia_tools.ROUND_END_LISTENERS.append(_points.award)
    trivia_tools.WIN_DECORATORS[:] = [_award_line]
    trivia_tools.LEADERBOARD_TEXT[:] = [leaderboard_text]
    trivia_tools.PLAYER_TEXT[:] = [player_text]
    logger.info("Trivia points enabled (scoring %s)", trivia_points.SCORING_VERSION)
    return _points


def _award_line(result) -> str | None:
    award = _points.award_for(result.round_id) if _points else None
    return award.line() if award else None


def leaderboard_text(period: str = "week") -> str:
    if _points is None:
        return "Points aren't enabled."
    return trivia_points.format_leaderboard(_points.leaderboard(period), period)


def player_text(user_id, user_name: str) -> str:
    if _points is None:
        return "Points aren't enabled."
    return trivia_points.format_player(user_name, _points.player(user_id))


def _win_event(session: ToolSession, guess: str) -> str:
    """Event text for Bob's celebration, including streak/steal so he can hype them."""
    event = f"{session.speaker_name} answered '{guess}' and got it right!"
    if _points and session.results:
        award = _points.award_for(session.results[-1].round_id)
        if award:
            extras = []
            if award.streak_len >= 2:
                extras.append(f"that's a {award.streak_len}-win streak")
            if award.steal_bonus:
                extras.append("they stole someone else's question")
            if award.breaker_bonus:
                extras.append("they just broke someone's winning streak")
            if extras:
                event += " (" + "; ".join(extras) + ")"
    return event


def sync_data_dir(target: TriviaBank) -> None:
    """Import any new or changed CSV in trivia_data/ on startup. Duplicates are skipped."""
    if not DATA_DIR.is_dir():
        return
    for path in sorted(DATA_DIR.glob("*.csv")):
        stamp = f"{path.stat().st_mtime_ns}:{path.stat().st_size}"
        key = f"imported:{path.name}"
        if target.get_meta(key) == stamp:
            continue
        try:
            report = target.import_csv(path, default_source=path.stem)
        except Exception:
            logger.exception("Could not import trivia file %s", path.name)
            continue
        target.set_meta(key, stamp)
        logger.info("Imported %s: %s", path.name, report)
    parked = target.park_winter()
    if parked:
        logger.info("Parked %d winter question(s): only the December test channel can draw them", parked)


def is_host(personality: Personality | None) -> bool:
    return ENABLED and personality is not None and personality.name.lower() == HOST_NAME.lower()


def host_personality() -> Personality | None:
    for p in settings.personalities:
        if p.name.lower() == HOST_NAME.lower():
            return p
    return None


# Bob plays trivia in CHANNEL_IDS and talks nowhere else. BOB_ONLY_CHANNEL_IDS (a subset) are the
# trivia rooms where only Bob answers; the rest of CHANNEL_IDS (e.g. a test channel) are shared.
EXCLUSIVE: bool = bool(_config.get("exclusive_channels", True))
BOB_ONLY_CHANNEL_IDS: frozenset[int] = frozenset(int(c) for c in _config.get("bob_only_channel_ids", []))


def bob_only_channel(channel_id: int | None) -> bool:
    return ENABLED and EXCLUSIVE and channel_id in BOB_ONLY_CHANNEL_IDS


def allowed_here(personality: Personality | None, channel_id: int | None) -> bool:
    """Whether this character may speak in this channel."""
    if personality is None or not (ENABLED and EXCLUSIVE and CHANNEL_IDS):
        return True
    if is_host(personality):
        return channel_id in CHANNEL_IDS
    return channel_id not in BOB_ONLY_CHANNEL_IDS


def trivia_rooms_text() -> str:
    """Where to send people looking for Bob: the Bob-only rooms (or every trivia channel if none)."""
    rooms = sorted(BOB_ONLY_CHANNEL_IDS or CHANNEL_IDS)
    return ", ".join(f"<#{cid}>" for cid in rooms)


def channel_enabled(channel_id: int | None) -> bool:
    if not ENABLED or channel_id is None:
        return False
    return not CHANNEL_IDS or channel_id in CHANNEL_IDS


_JUDGE_RULES = (
    "Rules:\n"
    "- The player may answer in a full sentence and add extra details. Judge only the answer they give. "
    "Extra details being slightly off does not matter.\n"
    "- Minor misspellings, missing articles, and common short forms or nicknames are fine.\n"
    "- A partial name is fine if it clearly identifies the answer.\n"
    "- Answer keys are sometimes incomplete or wrong. If the player's answer is genuinely correct for the "
    "question as worded, based on your own knowledge, accept it even if it differs from the key. Only do "
    "this when you are confident.\n"
    "- Say NO if they give a wrong answer or hedge between several answers.\n"
    "- Say CHAT if the message isn't an attempt to answer at all (banter, complaints, asking for a hint, "
    "talking to someone else).\n"
    "Reply with exactly one word: YES, NO, or CHAT."
)


def _ask_judge(prompt: str):
    """True (correct), False (wrong), "chat" (not an answer), or None if the judge is unavailable."""
    try:
        reply = ask_llm_raw(prompt, allow_fallback=True, **({"free_only": True} if FREE_ONLY else {}))
    except Exception:
        logger.exception("Trivia judge call failed")
        return None
    word = reply.strip().upper()
    if word.startswith("YES"):
        return True
    if word.startswith("CHAT"):
        return CHAT
    return False


def _question_block(question: Question) -> str:
    return (
        f"Question: {question.question}\n"
        f"Answer key: {question.answer}\n"
        + (f"Also accepted: {' | '.join(question.aliases)}\n" if question.aliases else "")
    )


def _judge(guess: str, question: Question) -> bool | None:
    """One cheap LLM call that reads the player's whole message and rules on it."""
    return _ask_judge(
        "You are a fair trivia judge. Decide if the player's message correctly answers the question.\n\n"
        + _question_block(question)
        + f"Player's message: {guess}\n\n"
        + _JUDGE_RULES
    )


def _appeal_judge(guess: str, question: Question, reason: str) -> bool | None:
    """Second look when a player disputes a ruling."""
    return _ask_judge(
        "You are the appeals judge for a trivia game. A player's answer was ruled wrong and they are "
        "appealing. Look again carefully, using your own knowledge of the subject, and decide if their "
        "answer should count.\n\n"
        + _question_block(question)
        + f"Player's answer: {guess}\n"
        + (f"Player's appeal: {reason}\n" if reason else "")
        + "\n"
        + _JUDGE_RULES
    )


def _limited_judge(round_id: int):
    def judge(guess: str, question: Question) -> bool | None:
        used = _judge_calls.get(round_id, 0)
        if used >= MAX_JUDGE_CALLS_PER_ROUND:
            return None
        _judge_calls[round_id] = used + 1
        return _judge(guess, question)
    return judge


def _session(channel_id: int, author, request_text: str = "", allow_new_question: bool = True) -> ToolSession:
    live = bank().active_round(channel_id)
    return ToolSession(
        bank=bank(),
        channel_id=channel_id,
        speaker_id=getattr(author, "id", None),
        speaker_name=getattr(author, "display_name", None) or (str(author) if author else None),
        judge=None if LLM_MODE == "off" else (_limited_judge(live.id) if live else _judge),
        allow_new_question=allow_new_question,
        request_text="" if is_placeholder(request_text) else request_text,
        appeal_judge=None if LLM_MODE == "off" else _appeal_judge,
        judge_all=LLM_MODE == "full",
        last_subject=_channel_subject(channel_id),
        reuse_subject=not wants_random(request_text),
    )


_FAKE_CARD = re.compile(r"(?:🎯\s*)?\*{0,2}TRIVIA\*{0,2}\s*·", re.I)
_FAKE_HINT = re.compile(r"(💡\s*)?\**hint\s*\d\s*/\s*\d\**\s*:.*$", re.I | re.M)
_PROMISE = re.compile(
    r"\b(brand[- ]new|fresh|new|another|next)\s+(sci-fi\s+|\w+\s+)?(one|question|round)\b[^.!?\n]{0,40}"
    r"\b(coming (right )?(up|at)|on the way|hot off)|"
    r"\bquestion'?s?\s+(is\s+)?(up|on the board)\b|\bcoming (right )?(up|at ya|your way)\b",
    re.I,
)

# Returned instead of text when the right response is just a ❌ reaction on the player's message.
REACT_WRONG = "\x00trivia:react-wrong"
REACT_LIMIT = "\x00trivia:react-limit"  # out of guesses on this question
REACTIONS = {REACT_WRONG: "❌", REACT_LIMIT: "⛔"}


def as_text(response: str) -> str:
    """For replies that can't be a reaction (slash commands, terminal)."""
    if response == REACT_WRONG:
        return "❌ Not quite!"
    if response == REACT_LIMIT:
        return "⛔ You're out of guesses on this one."
    return response
# Each channel keeps the subject someone last asked for ("LOTR") so "another" / "QUESTION" stays on it
# until someone names a new subject or asks for random.
_CHANNEL_SUBJECT: dict[int, tuple[str | None, float]] = {}
SUBJECT_MEMORY_SECONDS = 15 * 60


def _channel_subject(channel_id: int) -> str | None:
    subject, at = _CHANNEL_SUBJECT.get(channel_id, (None, 0.0))
    return subject if time.time() - at < SUBJECT_MEMORY_SECONDS else None
_CODE_ONLY_LINE = re.compile(r"^\s*(📊|📚|🏷️|💡|📢|✅|⚖️|🚩|>|\*?First correct answer)", re.M)


def _clean_host_text(text: str) -> str:
    """Bob's words only: drop any question card, table, hint, or answer line the model typed itself."""
    text = lore_module.strip_lore_tags(text)[0] if text else ""
    text = _FAKE_CARD.split(text)[0]
    text = re.sub(r"```.*?(```|$)", "", text, flags=re.S)
    # Tool instructions must never be read out to players.
    if re.search(r"\b(tell the player|don'?t swap in|suggest another topic|do not call)\b", text, re.I):
        return ""
    text = _FAKE_HINT.sub("", text)
    text = re.sub(r"`[^`\n]*`", "", text)  # inline code is how hints/answers get displayed; Bob never needs it
    if text.rstrip().endswith(("…", "...")):
        # Cut a reply that trailed off back to its last finished sentence.
        cut = max(text.rfind(p) for p in (".", "!", "?") if p in text.rstrip(" .…")) if any(
            p in text.rstrip(" .…") for p in ".!?") else -1
        if cut > 0:
            text = text[:cut + 1]
    text = "\n".join(line for line in text.splitlines() if not _CODE_ONLY_LINE.match(line))
    return text.strip()


class TriviaReply(str):
    """A reply that is plain text for every existing caller, plus the question card it posted (if any).

    The text still contains the card's plain-text form, so anything that can't show an embed
    (terminal, no Embed Links permission) keeps working unchanged.
    """
    card: trivia_tools.Card | None = None
    won_round_id: int | None = None  # a correct answer ended this round: the reply gets a Next button


def _won(session: ToolSession) -> int | None:
    """Round id of a correct answer this turn, unless the turn also posted a new question."""
    if session.card is not None:
        return None
    won = [r.round_id for r in session.results if r.outcome == "correct"]
    return won[-1] if won else None


def _compose(text: str, blocks: list[str], card: trivia_tools.Card | None = None,
             won_round_id: int | None = None) -> TriviaReply:
    text = _clean_host_text(text)
    reply = TriviaReply("\n\n".join(part for part in (text, *blocks) if part))
    reply.card = card
    reply.won_round_id = won_round_id
    return reply


async def _flavor(personality: Personality, event: str, canned_key) -> str:
    """One plain LLM call so Bob reacts in character. Falls back to a canned line."""
    if canned_key == "win":
        return trivia_lines.win_line(event)  # wins are always canned (no model call)
    if not MODEL_TALKS:
        if canned_key == "win":
            if "streak" in event:
                return random.choice(_CANNED["streak"])
            if "stole" in event:
                return random.choice(_CANNED["steal"])
        return random.choice(_CANNED.get(canned_key) or _CANNED[None])
    prompt = (
        "TRIVIA EVENT (react in character, 1-2 short sentences; do not restate the question, "
        "hints, or answers, they are already displayed):\n" + event
    )
    try:
        text = await asyncio.to_thread(ask_llm, prompt, personality, None, **({"free_only": True} if FREE_ONLY else {}))
        if text.strip():
            return text
    except BudgetExhausted:
        logger.info("Trivia flavor skipped: budget unavailable")
    except Exception:
        logger.exception("Trivia flavor call failed")
    return random.choice(_CANNED.get(canned_key) or _CANNED[None])


def _recent_round(channel_id: int) -> bool:
    ended = bank().last_round_ended_at(channel_id)
    return ended is not None and time.time() - ended < RECENT_ROUND_SECONDS


async def respond(
    raw_prompt: str,
    llm_prompt: str,
    personality: Personality,
    context,
    channel_id: int,
    author,
) -> str:
    """Bob's reply to a message addressed to him in a trivia channel."""
    if raw_prompt.startswith("[replying to ") and '"]\n' in raw_prompt:
        raw_prompt = raw_prompt.split('"]\n', 1)[1]
    placeholder = is_placeholder(raw_prompt)
    # A game is "active" if a question is live or one ended recently: then "next" means a new question.
    is_live = bank().active_round(channel_id) is not None
    recent = _recent_round(channel_id) or is_live
    # While a question is live, a bare name like "Mario Brothers" is a guess, not a topic request.
    intent = detect_intent(raw_prompt, recent, live=is_live)
    no_new_question = placeholder or blocks_new_question(raw_prompt)
    session = _session(channel_id, author, raw_prompt, not no_new_question)
    live = session.bank.active_round(channel_id)

    # 1. A guess at a live (or just-closed) question is graded first. Wrong guesses get a ❌ reaction,
    #    not a whole Bob speech; only correct answers and real conversation reach the LLM.
    just_closed = live is None and bool(session.bank.recently_closed(channel_id, LATE_ANSWER_SECONDS))
    if (live is not None or just_closed) and intent is None and not placeholder:
        result = await asyncio.to_thread(session.run, "check_answer", {"answer": raw_prompt})
        if result.get("correct"):
            event = _win_event(session, raw_prompt)
            return _compose(await _flavor(personality, event, "win"), session.blocks, session.card, _won(session))
        if result.get("limited"):
            return REACT_LIMIT
        if result.get("attempt"):
            return REACT_WRONG
        # Not an answer (banter, complaints): let Bob chat, without re-grading the same text.
        session = _session(channel_id, author, raw_prompt, not no_new_question)
        llm_prompt += (
            "\n[Game note: this message is not an answer attempt. Do not call check_answer. "
            "Do not reveal or hint at the answer, and don't say the round is over.]"
        )

    # 2. A new-question request while someone else's question is live: answer with code, not the model,
    #    which tends to hype a question that isn't coming.
    if intent == "get_question" and session.allow_new_question and session.question_is_queued():
        return _queued_reply(session)

    # Cheap mode: no model for talking. Code routes the request and Bob uses canned lines.
    if not MODEL_TALKS:
        session.run_fallback(raw_prompt, recent)
        _remember_subject(channel_id, session)
        _explain_missing(session)
        if session.queued:
            return _queued_reply(session)
        key = _last_call(session) if session.calls else "chat"
        if key == "check_answer":
            key = "chat"
        return _compose(random.choice(_CANNED.get(key) or _CANNED[None]), session.blocks, session.card, _won(session))

    # 3. Agent loop with tools.
    try:
        text = await asyncio.to_thread(
            ask_llm_with_tools,
            llm_prompt,
            personality,
            context,
            TOOL_SCHEMAS,
            session.run,
            HOST_RULES + _game_state(channel_id),
            **({"free_only": True} if FREE_ONLY else {}),
        )
    except BudgetExhausted:
        logger.info("Trivia host: LLM unavailable, using deterministic routing")
        session.run_fallback(raw_prompt, recent)
        return _compose(random.choice(_CANNED.get(_last_call(session)) or _CANNED[None]), session.blocks, session.card, _won(session))
    except ToolsUnsupported:
        text = None
    except Exception:
        logger.exception("Trivia tool loop failed; falling back to regex routing")
        text = None

    if text is None:
        session.run_fallback(raw_prompt, recent)
        _remember_subject(channel_id, session)
        _explain_missing(session)
        if not session.calls:
            # Not a game request: just talk.
            if FREE_ONLY:  # the free model just failed; don't hit it again
                return _compose(random.choice(_CANNED["chat"]), [])
            return _compose(await asyncio.to_thread(ask_llm, llm_prompt, personality, context), [])
        if FREE_ONLY:
            return _compose(random.choice(_CANNED.get(_last_call(session)) or _CANNED[None]), session.blocks, session.card, _won(session))
        return _compose(await _flavor(personality, session.event_summary(), _last_call(session)), session.blocks, session.card, _won(session))

    if session.queued:
        return _queued_reply(session)  # the model's words about a "new question" can't be trusted here

    # 4. Safety nets: clear requests the model skipped are handled by code.
    for wanted in ("appeal", "flag_question", "reveal_answer", "question_stats", "give_hint",
                   "leaderboard", "my_score"):
        if intent == wanted and wanted not in session.calls:
            logger.info("Trivia host: model skipped %s; running it deterministically", wanted)
            session.run_fallback(raw_prompt, recent)
            # The model's words were about NOT doing this (e.g. "no live question"), so they can't stay.
            text = random.choice(_CANNED.get(wanted) or _CANNED[None])

    wants_question = intent == "get_question" or (intent == "reveal_answer" and wants_next_question(raw_prompt))
    if wants_question and not session.posted_question and session.allow_new_question:
        logger.info("Trivia host: model skipped get_question; posting one deterministically")
        session.run("get_question", extract_question_args(raw_prompt))

    # Bob said a question is coming but none exists: make his words true.
    if (
        not session.posted_question
        and session.allow_new_question
        and not session.missing_subject
        and not any(b.startswith("⏳") for b in session.blocks)
        and session.bank.active_round(channel_id) is None
        and _PROMISE.search(_clean_host_text(text))
    ):
        logger.info("Trivia host: Bob promised a question without posting one; posting it")
        session.run("get_question", extract_question_args(raw_prompt))

    # The model invents its own trivia in prose ("Who's the King of Pop...?") that doesn't match the
    # real card. Whenever a game action ran, Bob's words come from code, not the model.
    game_calls = [c for c in session.calls if c in _CARD_ACTIONS]
    if game_calls and session.blocks:
        text = random.choice(_CANNED.get(game_calls[-1]) or _CANNED[None])
    elif _QUIZ_PROSE.search(text or ""):
        logger.info("Trivia host: model wrote its own quiz question in chat; replaced")
        text = random.choice(_CANNED["chat"])

    _remember_subject(channel_id, session)
    _explain_missing(session)
    return _compose(text, session.blocks, session.card, _won(session))


_CARD_ACTIONS = ("get_question", "give_hint", "reveal_answer")
_QUIZ_PROSE = re.compile(
    r"first correct|buzzer|takes the crown|next question|here'?s (your|the) (next )?question|"
    r"\b(who|what|which|name the|can you name)\b[^?]{8,}\?",
    re.IGNORECASE,
)


_QUEUED_LINES = [
    "Whoa, whoa, WHOA, we've still got a live one on the board, folks!",
    "Hold your horses, contestant! The board's still lit!",
    "Easy, tiger! One question at a time on this show!",
    "Not so fast! Somebody's question is still up there!",
]


def _game_state(channel_id: int) -> str:
    """Tell the model the real board state every turn so it never claims there's no question."""
    live = bank().active_round(channel_id)
    if live is None:
        return "\n== GAME STATE ==\nNo question is live right now.\n"
    return (
        "\n== GAME STATE ==\nA question IS live right now (answer hidden from you): "
        f"\"{live.question.question}\" ({live.hints_used}/{trivia_tools.MAX_HINTS} hints used).\n"
    )


def _queued_reply(session: ToolSession) -> str:
    return _compose(random.choice(_QUEUED_LINES), [QUEUED_NOTICE])


def _remember_subject(channel_id: int, session: ToolSession) -> None:
    if session.posted_question:
        _CHANNEL_SUBJECT[channel_id] = (session.chosen_subject, time.time())
    elif session.missing_subject:
        _CHANNEL_SUBJECT[channel_id] = (session.missing_subject, time.time())
    elif wants_random(session.request_text):
        _CHANNEL_SUBJECT.pop(channel_id, None)


def _explain_missing(session: ToolSession) -> None:
    """If the subject they asked for doesn't exist, say so on the board so Bob can't pretend otherwise."""
    if session.missing_subject and not session.posted_question:
        session.blocks.append(
            f"🔍 No questions about **{session.missing_subject}** yet. "
            "Pick another topic (`/trivia categories`) or say **random**."
        )


def _last_call(session: ToolSession):
    return session.calls[-1] if session.calls else None


async def answer_from_channel(channel_id: int, author, content: str) -> str | None:
    """Grade an un-addressed channel message during a live round. Returns Bob's reply if it won."""
    if not channel_enabled(channel_id):
        return None
    candidates = [r.question for r in bank().recently_closed(channel_id, LATE_ANSWER_SECONDS)]
    live = bank().active_round(channel_id)
    if live is not None:
        candidates.insert(0, live.question)
    if not candidates:
        return None
    guess = content.strip()
    if not guess or len(guess.split()) > MAX_ANSWER_WORDS:
        return None
    # Cheap pre-filter so ordinary chatter never reaches the judge thread.
    if all(grade(guess, q.accepted) is Verdict.WRONG for q in candidates):
        return None

    session = _session(channel_id, author)
    session.judge_all = False  # un-addressed chatter only reaches the judge when it mentions the answer
    result = await asyncio.to_thread(session.run, "check_answer", {"answer": guess})
    if not result.get("correct"):
        if result.get("limited"):
            return REACT_LIMIT
        return REACT_WRONG if result.get("attempt") else None
    personality = host_personality()
    event = _win_event(session, guess)
    flavor = await _flavor(personality, event, "win") if personality else trivia_lines.win_line()
    return _compose(flavor, session.blocks, session.card, _won(session))


async def run_slash(channel_id: int, author, tool: str, args: dict | None = None) -> str:
    """Slash commands: deterministic, zero LLM calls, always work."""
    session = _session(channel_id, author)
    result = await asyncio.to_thread(session.run, tool, args or {})
    if "error" in result and not session.blocks:
        extra = result.get("available_categories")
        msg = f"⚠️ {result['error']}"
        if extra:
            msg += "\nTry: " + ", ".join(extra)
        return msg
    return _compose(random.choice(_CANNED.get(tool) or _CANNED[None]), session.blocks, session.card, _won(session))


@dataclass
class Press:
    """What a Hint/Next button press did. `stale` means the question is already over."""
    stale: bool = False
    ended: bool = False                  # stale, but it was the latest question, so Next still works
    error: str | None = None
    hints_used: int = 0
    answer: str | None = None            # the card's answer (Hint: to build hints; Next: revealed)
    reply: TriviaReply | None = None     # Next: the new question (and any notices)


async def press(channel_id: int, author, action: str, round_id: int) -> Press:
    """Hint / Next buttons on a question card: deterministic, zero LLM calls."""
    live = bank().active_round(channel_id)
    if live is None:
        # The question was answered or skipped. Its card can still ask for the next one,
        # as long as it is the channel's latest round (nobody has moved on already).
        last = bank().last_round(channel_id)
        if last is not None and last[0].id == round_id:
            if action != "next":
                return Press(stale=True, ended=True)
            session = _session(channel_id, author)
            await asyncio.to_thread(session.run, "get_question")
            _remember_subject(channel_id, session)
            reply = _compose(random.choice(_CANNED["get_question"]), session.blocks, session.card, _won(session))
            return Press(reply=reply)
        return Press(stale=True)
    if live.id != round_id:
        return Press(stale=True)
    session = _session(channel_id, author)
    if action == "hint":
        result = await asyncio.to_thread(session.run, "give_hint")
        if "error" in result:
            return Press(error=result["error"], hints_used=live.hints_used, answer=live.question.answer)
        return Press(hints_used=result["hint_level"], answer=live.question.answer)
    if action == "next":
        # Closing the old round first means the "someone else's question is still live" rule can't block it.
        closed = await asyncio.to_thread(session.run, "reveal_answer")
        if "error" in closed:
            return Press(stale=True)
        session.blocks.clear()  # the answer is shown on the old card
        await asyncio.to_thread(session.run, "get_question")
        _remember_subject(channel_id, session)
        reply = _compose(random.choice(_CANNED["get_question"]), session.blocks, session.card, _won(session))
        return Press(answer=closed["answer"], reply=reply)
    return Press(error="Unknown button.")



# ---------------------------------------------------------------- owner tools (no LLM)
def is_admin(user) -> bool:
    """Server managers, or users listed in [trivia] admin_user_ids."""
    if getattr(user, "id", None) in ADMIN_USER_IDS:
        return True
    perms = getattr(user, "guild_permissions", None)
    return bool(perms and (perms.manage_guild or perms.administrator))


def stats_text(subject: str | None, group_by: str) -> str:
    selection = bank().resolve(subject) if subject else None
    if subject and selection is None:
        return f"⚠️ No questions about '{subject}'."
    label = selection.label if selection else "All"
    return format_table(f"{label} questions by {group_by}", group_by.capitalize(), bank().stats(selection, group_by))


def browse_text(subject: str | None, page: int = 1, per_page: int = 15) -> str:
    """Questions WITH answers. Only ever sent privately to admins."""
    selection = bank().resolve(subject) if subject else None
    if subject and selection is None:
        return f"No questions about '{subject}'."
    page = max(1, page)
    questions, total = bank().list_questions(selection, offset=(page - 1) * per_page, limit=per_page)
    pages = max(1, -(-total // per_page))
    label = selection.label if selection else "All questions"
    lines = [f"**{label}**: {total} questions, page {page}/{pages}"]
    for q in questions:
        tags = " · ".join(x for x in (q.category, q.difficulty) if x)
        alias = f" (also: {', '.join(q.aliases)})" if q.aliases else ""
        lines.append(f"`#{q.id}` [{tags}] {q.question} → **{q.answer}**{alias}")
    if page < pages:
        lines.append(f"*Next: `/trivia browse` with page {page + 1}*")
    return "\n".join(lines)


def flagged_text() -> str:
    items = bank().flagged()
    if not items:
        return "No flagged questions. 🎉"
    lines = ["**Flagged questions** (out of rotation, newest first). Restore with `/trivia restore <id>`."]
    for q, who, reason, _ in items:
        lines.append(f"`#{q.id}` {q.question} → **{q.answer}** · flagged by {who}" + (f": \"{reason}\"" if reason else ""))
    return "\n".join(lines)


def restore_text(question_id: int) -> str:
    return f"Restored question #{question_id}." if bank().restore_question(question_id) else f"No question #{question_id}."
