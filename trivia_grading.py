"""Deterministic answer grading for trivia.

Pure functions, no I/O. The LLM is only consulted (by the caller) when this
module returns CLOSE, so most answers are graded for free and consistently.
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from enum import Enum

CORRECT_RATIO = 0.85      # typo tolerance for answers of 4+ characters
CLOSE_RATIO = 0.65        # below this is simply wrong
MAX_EXTRA_WORDS = 3       # "is it paris" ok; a long chat sentence is not an answer

_ARTICLES = {"the", "a", "an"}
_FILLER_PREFIXES = (
    "is it", "it's", "its", "it is", "i think", "i think it's", "i think its",
    "maybe", "my answer is", "answer", "final answer", "was it", "it was", "how about",
    "what about", "i'll say", "ill say", "i'll go with", "ill go with", "i'm going with",
    "im going with", "going with", "i guess", "i'd say", "id say", "pretty sure it's",
    "pretty sure its", "pretty sure", "has to be", "gotta be", "must be", "probably",
    "bob", "ok", "okay", "um", "uh", "hmm", "is the answer", "the answer is", "answer is",
)
_TRAILING_FILLER = ("right", "maybe", "i think", "lol", "probably", "bob", "please", "pls")
_NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
    "thirteen": "13", "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20", "thirty": "30", "forty": "40",
    "fifty": "50", "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90",
    "hundred": "100", "thousand": "1000", "first": "1", "second": "2", "third": "3",
}
_SYNONYMS = {"saint": "st", "mount": "mt", "doctor": "dr", "mister": "mr", "versus": "vs",
             "and": "and", "usa": "united states", "us": "united states", "uk": "united kingdom"}


class Verdict(str, Enum):
    CORRECT = "correct"
    CLOSE = "close"
    WRONG = "wrong"


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"_", " ", text)
    text = re.sub(r"(\d),(\d)", r"\1\2", text)
    words = [_NUMBER_WORDS.get(w, w) for w in text.split()]
    words = [_SYNONYMS.get(w, w) for w in words]
    # light plural folding so "beatle" == "beatles", "dinosaurs" == "dinosaur"
    words = [w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w for w in words]
    text = " ".join(words)
    words = text.split()
    while words and words[0] in _ARTICLES:
        words = words[1:]
    return " ".join(words)


def _strip_filler(text: str) -> str:
    changed = True
    while changed:  # peel stacked filler: "um i think it's paris"
        changed = False
        for prefix in sorted(_FILLER_PREFIXES, key=len, reverse=True):
            if text.startswith(prefix + " "):
                text, changed = text[len(prefix) + 1:], True
                break
        for suffix in _TRAILING_FILLER:
            if text.endswith(" " + suffix):
                text, changed = text[: -len(suffix) - 1], True
                break
    words = text.split()
    while words and words[0] in _ARTICLES:
        words = words[1:]
    return " ".join(words)


def _contains_phrase(haystack: str, needle: str) -> bool:
    return re.search(rf"(?:^|\s){re.escape(needle)}(?:\s|$)", haystack) is not None


JUDGE_THRESHOLD = 0.85   # confidence at/above this is accepted without the model


def assess(guess: str, accepted: list[str]) -> tuple[Verdict, float]:
    """
    (verdict, confidence that the guess is right, 0..1). CORRECT means confidence >= JUDGE_THRESHOLD;
    CLOSE means "unsure, ask the model"; WRONG means confidently wrong.
    """
    raw_guess = normalize(guess)
    if not raw_guess:
        return Verdict.WRONG, 0.0
    g = _strip_filler(raw_guess)
    best = 0.0
    for answer in accepted:
        a = normalize(answer)
        if not a:
            continue
        if g == a or raw_guess == a:
            return Verdict.CORRECT, 1.0
        a_words = a.split()
        if _contains_phrase(raw_guess, a):
            if len(g.split()) <= len(a_words) + MAX_EXTRA_WORDS:
                return Verdict.CORRECT, 0.95
            best = max(best, 0.75)  # answer buried in a long sentence: let the model read it
            continue
        if any(ch.isdigit() for ch in a) or len(a) <= 3:
            continue  # numbers and tiny answers must match exactly
        ratio = SequenceMatcher(None, g, a).ratio()
        # same words, different order / spacing: "mccartney paul", "spider man" vs "spiderman"
        if sorted(g.split()) == sorted(a_words) or g.replace(" ", "") == a.replace(" ", ""):
            ratio = max(ratio, 0.97)
        best = max(best, ratio if ratio >= CLOSE_RATIO else 0.0)
        long_words = [w for w in a_words if len(w) >= 4]
        g_words = g.split()
        if long_words and len(g_words) <= len(a_words) + MAX_EXTRA_WORDS and any(w in g_words for w in long_words):
            best = max(best, 0.7)  # partial name: "lincoln" for "abraham lincoln"
    if best >= JUDGE_THRESHOLD:
        return Verdict.CORRECT, best
    if best >= CLOSE_RATIO:
        return Verdict.CLOSE, best
    return Verdict.WRONG, best


def grade(guess: str, accepted: list[str]) -> Verdict:
    return assess(guess, accepted)[0]


def hint_for(answer: str, level: int) -> str:
    """Progressive hint. Level 1 is vague, level 3 is generous."""
    words = answer.split()
    if level <= 1:
        word_part = f"{len(words)} words" if len(words) > 1 else "one word"
        return f"{word_part}, starts with '{answer[0].upper()}'"
    if level == 2:
        return " ".join(w[0] + "_" * (len(w) - 1) for w in words)
    return " ".join(
        "".join(ch if i % 2 == 0 or not ch.isalnum() else "_" for i, ch in enumerate(w))
        for w in words
    )
