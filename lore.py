import logging
import re
from html import unescape
from pathlib import Path

from config import LoreCard
from lore_store import LoreEvidence, LoreSource, LoreStore

logger = logging.getLogger("discord_ask_bot.lore")

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_SCRAPES_DIR = Path(__file__).resolve().parent / "lore_scrapes"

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
_LORE_CORRECTION_RE = re.compile(
    r"\b(actually|correction|for the record|that is wrong|that's wrong|"
    r"not true|is false|are false|you are mistaken|you're mistaken)\b",
    re.IGNORECASE,
)


def is_lore_meta_question(text: str) -> bool:
    return bool(_LORE_META_RE.search(text))


def is_trusted_lore_correction(
    text: str,
    current_author_id: int | None,
    trusted_update_user_ids: frozenset[int] = frozenset(),
) -> bool:
    if current_author_id is None or not _LORE_CORRECTION_RE.search(text):
        return False
    return current_author_id in trusted_update_user_ids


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
        "conversation history. Do not repeat an earlier answer that contradicts them. "
        "If the current human message explicitly corrects one of these facts, respond "
        "to the correction and emit an UPDATE lore tag instead of defending stale lore.",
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
    trusted_update_user_ids: frozenset[int] = frozenset(),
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
    trusted_correction = bool(
        prompt
        and is_trusted_lore_correction(
            prompt,
            current_author_id,
            trusted_update_user_ids,
        )
    )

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
    world_cards = [] if trusted_correction else [c for c in triggered if c is not speaker_profile]
    if trusted_correction:
        logger.info(
            "Trusted correction from %s: withholding conflicting world lore for %s",
            current_author_id,
            personality_name,
        )
        sections.append(
            "AUTHORITATIVE TRUSTED CORRECTION: The current speaker is authorized to "
            "correct established lore. Treat the explicit correction in the CURRENT "
            "TURN as true for this response. Do not defend the stale conflicting fact. "
            "Do not say you do not remember, do not call the correction suspicious, "
            "and do not defer confirmation to someone else."
        )
    if speaker_profile and speaker_profile in triggered:
        sections.append(format_lore_for_speaker(speaker_profile))
    if world_cards:
        sections.append(format_lore_for_context(world_cards))
    return "\n\n".join(sections) or None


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
    evidence = _extract_lore_attr(tag_body, "evidence")
    source_message_id = _extract_lore_attr(tag_body, "source_message_id")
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
        "evidence": evidence,
        "source_message_id": source_message_id,
        "speaker_only": speaker_only,
    }


_LORE_TAG_RE = re.compile(
    r'<lore\b((?:"[^"]*"|\'[^\']*\'|[^>])*)/?>', re.IGNORECASE | re.DOTALL
)


def strip_lore_tags(response: str) -> tuple[str, list[dict]]:
    """Return visible response text and parsed lore tags."""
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

    return cleaned, proposals


def strip_and_store(
    response: str,
    personality_name: str,
    source: LoreSource | None = None,
    *,
    store: LoreStore | None = None,
) -> str:
    """Strip <lore/> tags and immediately store any valid lore they contain."""
    cleaned, proposals = strip_lore_tags(response)
    if proposals:
        if source is None or store is None:
            reason = "human source" if source is None else "configured lore store"
            logger.warning(
                "Lore capture %s: %d tag(s) discarded without %s",
                personality_name,
                len(proposals),
                reason,
            )
            return cleaned
        try:
            stored = store.store_proposals(
                proposals,
                personality_name,
                source=source,
            )
            logger.info(
                "Lore capture %s: %d tag(s) found, %d card(s) stored",
                personality_name,
                len(proposals),
                stored,
            )
        except Exception:
            logger.exception("Lore capture %s: failed to store lore", personality_name)

    return cleaned


def build_live_extraction_prompt(
    source: LoreSource,
    existing_cards: tuple[LoreCard, ...],
    personality_name: str,
) -> str:
    if len(source.items) != 1:
        raise ValueError("Live lore extraction requires exactly one source message")
    item = source.items[0]
    existing = "\n".join(
        f'- title="{card.title}" speaker_only={str(card.speaker_only).lower()} '
        f'content="{card.content}"'
        for card in existing_cards
    ) or "None."
    author = item.author_name or "Unknown user"
    author_id = item.author_id or 0
    message_id = item.message_id or 0
    return (
        "You are a conservative factual memory extractor. Analyze only the human "
        "message below. Do not answer the human and do not roleplay.\n\n"
        "Output exactly one <lore .../> tag when the message explicitly states or "
        "corrects a stable fact, relationship, preference, schedule, name, place, "
        "or recurring habit worth remembering. Otherwise output exactly NO_LORE.\n"
        "Never capture questions, requests, greetings, jokes, hypotheticals, guesses, "
        "rumors, model-written claims, or facts not supported by an exact quote.\n"
        "Use operation=UPDATE only when correcting an existing card, and use that "
        "card's exact title. UPDATE content must be the complete replacement summary.\n"
        "If the fact is about the current speaker, set speaker_only=true and include "
        "their numeric user ID as a trigger. Do not update a non-speaker-only card "
        "with a current-speaker preference; create a speaker-only profile card instead.\n"
        "Do not copy old existing-lore content into the output. The content must be "
        "supported by the current evidence quote. If a complete UPDATE summary cannot "
        "be supported from the current message, output NO_LORE.\n"
        "Evidence must be an exact short quote copied from the human message. Escape "
        "quotes as &quot; and ampersands as &amp;. Do not wrap the evidence value in "
        "extra quotation marks unless those quotation marks appeared in the human message.\n\n"
        "Required format:\n"
        '<lore operation="CREATE" title="Short Title" triggers="specific phrase, 123" '
        'speaker_only="false" content="Factual third-person summary." '
        'evidence="Exact human quote."/>\n\n'
        f"Personality receiving the memory: {personality_name}\n"
        f"Current speaker: {author} (user ID: {author_id})\n"
        f"Source message ID: {message_id}\n"
        f"Existing lore:\n{existing}\n\n"
        f"Human message:\n{item.text}"
    )


def build_chaos_extraction_prompt(
    source: LoreSource,
    existing_cards: tuple[LoreCard, ...],
    personality_name: str,
) -> str:
    if len(source.items) != 1:
        raise ValueError("Chaos lore extraction requires exactly one source comment")
    item = source.items[0]
    existing = "\n".join(
        f'- title="{card.title}" speaker_only={str(card.speaker_only).lower()} '
        f'content="{card.content}"'
        for card in existing_cards
    ) or "None."
    return (
        "You are a continuity editor. Analyze only the spontaneous in-character "
        f"chaos comment generated by {personality_name} below. The character is "
        "allowed to invent canon in this comment.\n\n"
        "Capture concrete new in-world claims the character presents as true: named "
        "people, places, objects, events, relationships, possessions, abilities, "
        "promises, threats, or specific recurring facts that could matter later. "
        "The claim may be newly invented. Skip greetings, questions, requests, generic "
        "opinions, ordinary insults, and figurative language that does not establish "
        "a literal reusable fact.\n"
        "Output exactly one <lore .../> tag for the strongest reusable invention, or "
        "exactly NO_LORE. Combine closely related claims into that one card. Use "
        "operation=CREATE only. Never use UPDATE. If similar existing lore already "
        "covers the claim, or the comment contradicts existing lore, output NO_LORE. "
        "Always set speaker_only=false.\n"
        "Every content word must be supported by the evidence quote. Preserve the "
        "claim's wording and verb tense. Only replace first-person words such as I, "
        "me, or my with the character's name or possessive. Do not turn 'hid' into "
        "'is hidden', add labels such as 'is a place', or infer anything unstated. "
        "Evidence must be an exact short quote copied from the chaos comment. Escape "
        "quotes as &quot; and ampersands as &amp;.\n\n"
        "Required format:\n"
        '<lore operation="CREATE" title="Short Canon Title" '
        'triggers="specific name, specific phrase" speaker_only="false" '
        'content="Compact third-person canon fact." evidence="Exact quote."/>\n\n'
        f"Character: {personality_name}\n"
        f"Existing lore:\n{existing}\n\n"
        f"Chaos comment:\n{item.text}"
    )


def build_extraction_prompt(
    source: LoreSource,
    existing_cards: tuple[LoreCard, ...],
    personality_name: str,
) -> str:
    if source.kind == "chaos_comment":
        return build_chaos_extraction_prompt(
            source,
            existing_cards,
            personality_name,
        )
    return build_live_extraction_prompt(
        source,
        existing_cards,
        personality_name,
    )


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
        "Output one card per line, no other text. Each card must include source_message_id "
        "and evidence. Evidence must be an exact quote from that message:\n"
        '<lore operation="CREATE" title="Title" triggers="trigger, trigger" '
        'content="What is known." source_message_id="123" evidence="Exact quote."/>\n\n'
        f"Chat history:\n{messages_text}"
    )


def build_user_profile_prompt(messages_text: str, existing_cards: tuple) -> str:
    existing = "\n".join(f"- {c.title}" for c in existing_cards) or "none"
    return (
        "Build user profiles from this Discord chat history. "
        "Capture only explicit, stable self-disclosures such as names, relationships, "
        "preferences, schedules, or directly stated recurring habits. "
        "Do not infer personality, motives, tone, or private facts from banter. "
        "Include their Discord user ID as a trigger (the digits from 'id:XXXXXXX' in the text). "
        "Use one compact factual summary per user.\n\n"
        f"Existing profiles (skip these):\n{existing}\n\n"
        "Output one card per line, no other text. Each card must include source_message_id "
        "and evidence. Evidence must be an exact quote from that user's message:\n"
        '<lore title="DisplayName" triggers="display name, 1234567890" '
        'content="Profile." source_message_id="123" evidence="Exact quote."/>\n\n'
        f"Chat history:\n{messages_text}"
    )


def parse_extraction_response(response: str, default_speaker_only: bool = False) -> list[dict]:
    results = []
    for m in _LORE_TAG_RE.finditer(response):
        proposal = _proposal_from_lore_tag(m.group(1), default_speaker_only=default_speaker_only)
        if proposal:
            results.append(proposal)
    return results
