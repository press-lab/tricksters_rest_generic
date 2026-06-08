import json
import logging
import re
import threading
from html import unescape
from pathlib import Path

from config import LoreCard

logger = logging.getLogger("discord_ask_bot.lore")

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_SCRAPES_DIR = Path(__file__).resolve().parent / "lore_scrapes"
_LORE_WRITE_LOCK = threading.RLock()

# ---------------------------------------------------------------------------
# Lore capture instruction injected into every LLM call
# ---------------------------------------------------------------------------

LORE_CAPTURE_INSTRUCTION = (
    "LORE CAPTURE — read every time:\n"
    "After writing your response, ask yourself: did the human user explicitly provide "
    "a name, place, event, relationship, preference, correction, or recurring detail "
    "worth remembering? Capture only information supplied or confirmed by humans in "
    "this exchange. Do not capture claims you invented, jokes you made, speculation, "
    "or roleplay unless the human confirms it as true.\n"
    "If yes, append exactly one XML-style tag at the very end of your response "
    "(after all other text):\n"
    '<lore operation="CREATE" title="Short Title" triggers="proper noun, another trigger" '
    'content="Factual 1-3 sentence summary."/>\n'
    "If correcting or adding to an existing lore card shown in context, use "
    'operation="UPDATE" and title="Exact Existing Title". For UPDATE, content '
    "must be the complete replacement summary for that card, not only the changed sentence.\n"
    "If no new specific information appeared, do NOT emit a tag.\n"
    "Rules: title = short proper noun or phrase. "
    "Triggers = specific proper nouns or multi-word phrases only, no common words, max 4. "
    "Content = factual, third-person, 1-3 sentences. Escape quotes as &quot; and ampersands as &amp;. "
    "The tag is stripped before the user sees the response — do not mention it."
)

# ---------------------------------------------------------------------------
# Meta-question detection
# ---------------------------------------------------------------------------

_LORE_META_RE = re.compile(
    r"\b("
    r"what do you (know|remember|recall)"
    r"|you (have|got) memories"
    r"|have memories"
    r"|you remember (things|stuff|everything|anything)"
    r"|you (know|remember) things"
    r"|your (memories|lore|ledger|knowledge|scroll|records|files|notes|intel|dossier)"
    r"|tell me (what you know|about your lore|about your memories)"
    r"|what('s| is) in your (ledger|scroll|memory|lore)"
    r"|do you remember"
    r"|what have you (heard|learned|recorded|filed)"
    r"|share (your lore|what you know|your memories|your knowledge)"
    r"|open (the ledger|the scroll|the lore)"
    r")\b",
    re.IGNORECASE,
)


def is_lore_meta_question(text: str) -> bool:
    return bool(_LORE_META_RE.search(text))


# ---------------------------------------------------------------------------
# Trigger matching
# ---------------------------------------------------------------------------

def _matches_trigger(text: str, pattern: str) -> bool:
    pattern = re.sub(r"^\W+|\W+$", "", pattern)
    if not pattern:
        return False
    try:
        return bool(re.search(rf"\b{re.escape(pattern)}\b", text, re.IGNORECASE))
    except re.error:
        return pattern.lower() in text.lower()


def get_triggered_cards(text: str, cards: tuple[LoreCard, ...]) -> list[LoreCard]:
    triggered = []
    for card in cards:
        if card.speaker_only:
            continue
        # Numeric triggers are Discord user IDs. They identify the current
        # author, but must not activate from an older message in the channel.
        triggers = tuple(t for t in card.triggers if not t.isdigit())
        if not triggers:
            triggers = (card.title.lower(),)
        if any(_matches_trigger(text, t) for t in triggers):
            triggered.append(card)
    return triggered


def get_speaker_card(user_id: int, cards: tuple[LoreCard, ...]) -> LoreCard | None:
    uid = str(user_id)
    for card in cards:
        if any(trigger.isdigit() and trigger == uid for trigger in card.triggers):
            return card
    return None


# ---------------------------------------------------------------------------
# Context formatting (trigger injection)
# ---------------------------------------------------------------------------

def format_lore_for_context(cards: list[LoreCard]) -> str:
    lines = [
        "AUTHORITATIVE RELEVANT LORE — answer the current question from these facts:",
        "These established facts override any conflicting claim or mistake in recent "
        "conversation history. Do not repeat an earlier answer that contradicts them.",
    ]
    for card in cards:
        lines.append(f"\n{card.title}:\n{card.content}")
    return "\n".join(lines)


def format_lore_for_recall(cards: tuple[LoreCard, ...]) -> str:
    lines = [
        "The user is asking about your memories or knowledge. "
        "These are things you actually know — speak from them specifically and in your own voice:"
    ]
    for card in cards:
        lines.append(f"\n{card.title}:\n{card.content}")
    return "\n".join(lines)


def format_lore_for_speaker(card: LoreCard) -> str:
    return (
        f"AUTHORITATIVE ACTIVE SPEAKER — {card.title}:\n"
        f"{card.content}"
    )


def build_lore_context(
    full_text: str,
    prompt: str | None,
    current_author_id: int | None,
    cards: tuple[LoreCard, ...],
    personality_name: str,
) -> str | None:
    if not cards:
        return None

    if prompt and is_lore_meta_question(prompt):
        recall_cards = tuple(card for card in cards if not card.speaker_only)
        sections: list[str] = []
        if current_author_id is not None:
            speaker_profile = get_speaker_card(current_author_id, cards)
            if speaker_profile:
                sections.append(format_lore_for_speaker(speaker_profile))
        if recall_cards:
            sections.append(format_lore_for_recall(recall_cards))
        logger.info(
            "Lore meta-question — injecting %d recall card(s) for %s",
            len(recall_cards),
            personality_name,
        )
        return "\n\n".join(sections) or None

    triggered = get_triggered_cards(full_text, cards)

    speaker_profile: LoreCard | None = None
    if current_author_id is not None:
        speaker_profile = get_speaker_card(current_author_id, cards)
        if speaker_profile and speaker_profile not in triggered:
            logger.info("Speaker profile injected for %s: %s", personality_name, speaker_profile.title)
            triggered = [speaker_profile] + triggered

    if not triggered:
        return None

    logger.info("Lore triggered for %s: %s", personality_name, [c.title for c in triggered])

    sections: list[str] = []
    world_cards = [c for c in triggered if c is not speaker_profile]
    if speaker_profile and speaker_profile in triggered:
        sections.append(format_lore_for_speaker(speaker_profile))
    if world_cards:
        sections.append(format_lore_for_context(world_cards))
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Lore tag capture — strip <lore .../> from LLM output and store cards
# ---------------------------------------------------------------------------

def _extract_lore_attr(tag_body: str, attr: str) -> str:
    """Extract a named attribute value from a lore tag body (order-independent)."""
    m = re.search(
        rf'\b{attr}\s*=\s*(["\'])(.*?)\1',
        tag_body,
        re.IGNORECASE | re.DOTALL,
    )
    return unescape(m.group(2)).strip() if m else ""


def _extract_lore_bool(tag_body: str, attr: str) -> bool:
    return _extract_lore_attr(tag_body, attr).lower() in {"1", "true", "yes"}


def _proposal_from_lore_tag(tag_body: str, default_speaker_only: bool = False) -> dict | None:
    title = _extract_lore_attr(tag_body, "title")
    triggers_raw = _extract_lore_attr(tag_body, "triggers")
    content = _extract_lore_attr(tag_body, "content")
    if not title or not content:
        return None

    operation = _extract_lore_attr(tag_body, "operation").upper() or "CREATE"
    if operation not in {"CREATE", "UPDATE"}:
        operation = "CREATE"
    triggers = [t.strip() for t in triggers_raw.split(",") if t.strip()]
    speaker_only = default_speaker_only or _extract_lore_bool(tag_body, "speaker_only")
    return {
        "operation": operation,
        "title": title,
        "triggers": triggers,
        "content": content,
        "speaker_only": speaker_only,
    }


_LORE_TAG_RE = re.compile(
    r'<lore\b((?:"[^"]*"|\'[^\']*\'|[^>])*)/?>', re.IGNORECASE | re.DOTALL
)


def strip_and_store(response: str, personality_name: str) -> str:
    """Strip <lore/> tags and immediately store any valid lore they contain."""
    proposals: list[dict] = []

    def handle_match(m: re.Match) -> str:
        proposal = _proposal_from_lore_tag(m.group(1))
        if proposal:
            proposals.append(proposal)
        return ""

    # Pass 1: extract well-formed tags
    cleaned = _LORE_TAG_RE.sub(handle_match, response)
    # Pass 2: strip any remaining <lore ...> (malformed/unclosed) to end of string
    cleaned = re.sub(r"<lore\b.*", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    # Pass 3: strip [LORE CAPTURE] markers
    cleaned = re.sub(r"\[LORE CAPTURE\].*", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    # Pass 4: strip <thought>/<memory> tags
    cleaned = re.sub(r"<(?:thought|memory)\b[^>]*>.*?</(?:thought|memory)>", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<(?:thought|memory)\b[^/]*/?>", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip()

    if proposals:
        try:
            stored = store_proposals(proposals, personality_name)
            logger.info(
                "Lore capture %s: %d tag(s) found, %d card(s) stored",
                personality_name,
                len(proposals),
                stored,
            )
        except Exception:
            logger.exception("Lore capture %s: failed to store lore", personality_name)

    return cleaned


# ---------------------------------------------------------------------------
# Trigger validation
# ---------------------------------------------------------------------------

_COMMON_WORDS = frozenset({
    "magic", "curse", "storm", "night", "witch", "fire", "water", "light", "dark",
    "shadow", "blood", "bone", "stone", "iron", "gold", "silver", "wood", "wind",
    "time", "place", "thing", "person", "people", "world", "land", "road", "door",
    "room", "wall", "hand", "face", "eyes", "voice", "power", "force", "sign",
    "mark", "work", "task", "plan", "deal", "move", "turn", "part", "kind", "type",
    "name", "year", "good", "back", "even", "most", "much", "only", "same", "like",
})


def _validate_triggers(triggers: list[str], personality_names: set[str]) -> list[str]:
    result = []
    seen: set[str] = set()
    for t in triggers:
        t = t.strip().lower()
        if not t or t in seen:
            continue
        # Allow known character names even if single-word
        if t in personality_names:
            result.append(t)
            seen.add(t)
            continue
        # Allow numeric IDs
        if any(c.isdigit() for c in t):
            result.append(t)
            seen.add(t)
            continue
        # Single-word common words are skipped
        if " " not in t and t in _COMMON_WORDS:
            continue
        result.append(t)
        seen.add(t)
    return result[:4]


# ---------------------------------------------------------------------------
# TOML write-back
# ---------------------------------------------------------------------------

def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _read_card_dicts(path: Path) -> list[dict]:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    if not path.exists():
        return []
    with path.open("rb") as f:
        data = tomllib.load(f)
    return [dict(card) for card in data.get("cards", [])]


def _write_card_dicts(path: Path, cards: list[dict]) -> None:
    lines = [f"# {path.stem.replace('_', ' ').title()} cards\n"]
    for card in cards:
        triggers = [str(t).strip().lower() for t in card.get("triggers", []) if str(t).strip()]
        lines.extend([
            "[[cards]]",
            f"title = {_toml_string(str(card['title']))}",
            "triggers = [" + ", ".join(_toml_string(t) for t in triggers) + "]",
        ])
        if bool(card.get("speaker_only", False)):
            lines.append("speaker_only = true")
        lines.append(f"content = {_toml_string(str(card['content']).strip())}")
        lines.append("")
    temporary = path.with_suffix(".tmp")
    temporary.write_text("\n".join(lines), encoding="utf-8")
    temporary.replace(path)


def _upsert_card_in_toml(path: Path, proposal: dict, triggers: list[str]) -> str:
    cards = _read_card_dicts(path)
    title = str(proposal["title"])
    title_key = title.lower()
    content = str(proposal["content"]).strip()
    operation = str(proposal.get("operation", "CREATE")).upper()

    for card in cards:
        if str(card.get("title", "")).lower() == title_key:
            changed = False
            existing_content = str(card.get("content", "")).strip()
            if operation == "UPDATE" and content != existing_content:
                card["content"] = content
                changed = True
            elif operation != "UPDATE" and content and content not in existing_content:
                card["content"] = f"{existing_content}\n{content}" if existing_content else content
                changed = True
            existing_triggers = [str(t).strip().lower() for t in card.get("triggers", []) if str(t).strip()]
            merged = list(dict.fromkeys(existing_triggers + triggers))
            if merged != existing_triggers:
                card["triggers"] = merged
                changed = True
            if proposal.get("speaker_only") and not card.get("speaker_only"):
                card["speaker_only"] = True
                changed = True
            if not changed:
                return "unchanged"
            _write_card_dicts(path, cards)
            return "updated"

    cards.append({
        "title": title,
        "triggers": triggers,
        "content": content,
        "speaker_only": bool(proposal.get("speaker_only", False)),
    })
    _write_card_dicts(path, cards)
    return "created" if operation == "CREATE" else "created from update"


# ---------------------------------------------------------------------------
# Immediate storage
# ---------------------------------------------------------------------------

def store_proposals(proposals: list[dict], personality_name: str) -> int:
    """Upsert valid proposals directly into a personality's live lore file."""
    from config import settings, PERSONALITIES_DIR
    with _LORE_WRITE_LOCK:
        pers = next((p for p in settings.personalities if p.name.lower() == personality_name.lower()), None)
        if pers is None:
            raise ValueError(f"Personality {personality_name!r} not found")
        if not pers.lore_cards_file:
            raise ValueError(f"{personality_name} has no lore_cards_file configured")

        lore_path = PERSONALITIES_DIR / pers.lore_cards_file
        personality_names = {p.name.lower() for p in settings.personalities}
        existing_titles = {
            str(card.get("title", "")).lower(): str(card.get("title", ""))
            for card in _read_card_dicts(lore_path)
        }
        stored = 0

        for raw_proposal in proposals:
            title = str(raw_proposal.get("title", "")).strip()
            content = str(raw_proposal.get("content", "")).strip()
            if not title or not content:
                continue

            proposal = dict(raw_proposal)
            proposal["title"] = existing_titles.get(title.lower(), title)
            proposal["content"] = content
            operation = str(proposal.get("operation", "CREATE")).upper()
            proposal["operation"] = operation if operation in {"CREATE", "UPDATE"} else "CREATE"
            triggers = _validate_triggers(proposal.get("triggers", []), personality_names)
            if not triggers:
                triggers = [proposal["title"].lower()[:40]]

            result = _upsert_card_in_toml(lore_path, proposal, triggers)
            if result != "unchanged":
                stored += 1
                existing_titles[proposal["title"].lower()] = proposal["title"]
                logger.info(
                    "Lore %s: %s %r in %s",
                    personality_name,
                    result,
                    proposal["title"],
                    pers.lore_cards_file,
                )

        if stored:
            from config import load_lore_cards
            object.__setattr__(pers, "lore_cards", load_lore_cards(pers.lore_cards_file))
        return stored


# ---------------------------------------------------------------------------
# Lore extraction prompts for /lore find
# ---------------------------------------------------------------------------

def build_world_extraction_prompt(messages_text: str, existing_cards: tuple) -> str:
    existing = "\n".join(f"- {c.title}" for c in existing_cards) or "none"
    return (
        "Extract world lore from this Discord chat history. "
        "Find named entities worth remembering: NPCs, patrons, places, objects, organizations, recurring bits. "
        "Skip anything already in the existing lore list.\n\n"
        f"Existing lore (skip these):\n{existing}\n\n"
        "Output one card per line, no other text:\n"
        '<lore title="Title" triggers="trigger, trigger" content="What is known."/>\n\n'
        f"Chat history:\n{messages_text}"
    )


def build_user_profile_prompt(messages_text: str, existing_cards: tuple) -> str:
    existing = "\n".join(f"- {c.title}" for c in existing_cards) or "none"
    return (
        "Build user profiles from this Discord chat history. "
        "For each distinct non-bot user who appears meaningfully, create a profile card. "
        "Include their Discord user ID as a trigger (the digits from 'id:XXXXXXX' in the text). "
        "Content: personality, tone, recurring behaviors, 2-4 sentences.\n\n"
        f"Existing profiles (skip these):\n{existing}\n\n"
        "Output one card per line, no other text:\n"
        '<lore title="DisplayName" triggers="display name, 1234567890" content="Profile."/>\n\n'
        f"Chat history:\n{messages_text}"
    )


def parse_extraction_response(response: str, default_speaker_only: bool = False) -> list[dict]:
    results = []
    for m in _LORE_TAG_RE.finditer(response):
        proposal = _proposal_from_lore_tag(m.group(1), default_speaker_only=default_speaker_only)
        if proposal:
            results.append(proposal)
    return results
