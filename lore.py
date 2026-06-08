import json
import logging
import re
import time as _time
import uuid
from pathlib import Path

from config import LoreCard

logger = logging.getLogger("discord_ask_bot.lore")

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_INBOX_PATH = Path(__file__).resolve().parent / "lore_inbox.json"
_SCRAPES_DIR = Path(__file__).resolve().parent / "lore_scrapes"

# ---------------------------------------------------------------------------
# Lore capture instruction injected into every LLM call
# ---------------------------------------------------------------------------

LORE_CAPTURE_INSTRUCTION = (
    "LORE CAPTURE — read every time:\n"
    "After writing your response, ask yourself: did this exchange reveal a name, place, "
    "event, relationship, or recurring detail worth remembering — something specific that "
    "is NOT already in your lore scroll?\n"
    "If yes, append exactly one tag at the very end of your response (after all other text):\n"
    '<lore title="Short Title" triggers="proper noun, another trigger" content="Factual 1-3 sentence summary."/>\n'
    "If no new specific information appeared, do NOT emit a tag.\n"
    "Rules: title = short proper noun or phrase. "
    "Triggers = specific proper nouns or multi-word phrases only, no common words, max 4. "
    "Content = factual, third-person, 1-3 sentences. "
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
    lines = ["Lore scroll (established tavern facts — do not contradict):"]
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
        f"ACTIVE SPEAKER — {card.title}:\n"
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
# Lore tag capture — strip <lore .../> from LLM output, queue proposals
# ---------------------------------------------------------------------------

def _extract_lore_attr(tag_body: str, attr: str) -> str:
    """Extract a named attribute value from a lore tag body (order-independent)."""
    m = re.search(rf'\b{attr}=["\']([^"\']*)["\']', tag_body, re.IGNORECASE | re.DOTALL)
    return m.group(1).strip() if m else ""


_LORE_TAG_RE = re.compile(
    r'<lore\b([^>]*?)/?>', re.IGNORECASE | re.DOTALL
)


def strip_and_queue(response: str, personality_name: str) -> str:
    """Strip <lore/> tags from an LLM response, queue any found as inbox proposals."""
    proposals: list[dict] = []

    def handle_match(m: re.Match) -> str:
        tag_body = m.group(1)
        title = _extract_lore_attr(tag_body, "title")
        triggers_raw = _extract_lore_attr(tag_body, "triggers")
        content = _extract_lore_attr(tag_body, "content")
        if title and content:
            triggers = [t.strip() for t in triggers_raw.split(",") if t.strip()]
            proposals.append({"operation": "CREATE", "title": title, "triggers": triggers, "content": content})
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
        added = queue_proposals(proposals, personality_name)
        logger.info("Lore capture %s: %d tag(s) found, %d new queued", personality_name, len(proposals), added)

    return cleaned


# ---------------------------------------------------------------------------
# Inbox persistence
# ---------------------------------------------------------------------------

def load_inbox() -> list[dict]:
    if not _INBOX_PATH.exists():
        return []
    try:
        with _INBOX_PATH.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        logger.warning("Failed to load lore inbox — returning empty")
        return []


def save_inbox(proposals: list[dict]) -> None:
    with _INBOX_PATH.open("w", encoding="utf-8") as f:
        json.dump(proposals, f, indent=2, ensure_ascii=False)


def queue_proposals(proposals: list[dict], personality_name: str) -> int:
    """Add proposals to inbox, deduplicating by (operation, title). Returns count added."""
    inbox = load_inbox()
    existing_keys = {(p.get("operation", "CREATE"), p.get("title", "").lower()) for p in inbox}
    added = 0
    for prop in proposals:
        key = (prop.get("operation", "CREATE"), prop.get("title", "").lower())
        if key in existing_keys:
            continue
        entry = dict(prop)
        entry["id"] = str(uuid.uuid4())[:8]
        entry["personality"] = personality_name
        inbox.append(entry)
        existing_keys.add(key)
        added += 1
    if added:
        save_inbox(inbox)
    return added


def get_inbox_for_personality(personality_name: str) -> list[dict]:
    return [p for p in load_inbox() if p.get("personality", "").lower() == personality_name.lower()]


def format_inbox_for_display(proposals: list[dict]) -> str:
    if not proposals:
        return "(empty)"
    lines = []
    for p in proposals:
        triggers = ", ".join(p.get("triggers", [])[:3])
        snippet = str(p.get("content", ""))[:100]
        if len(p.get("content", "")) > 100:
            snippet += "…"
        lines.append(f"  [{p['id']}] {p['title']!r}  triggers: {triggers}")
        lines.append(f"       {snippet}")
    return "\n".join(lines)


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

def _write_card_to_toml(path: Path, title: str, triggers: list[str], content: str) -> None:
    triggers_str = ", ".join(f'"{t}"' for t in triggers)
    content_escaped = content.replace('"""', '""\\"')
    card_text = f'\n[[cards]]\ntitle = "{title}"\ntriggers = [{triggers_str}]\ncontent = """{content_escaped}"""\n'
    with path.open("a", encoding="utf-8") as f:
        f.write(card_text)


# ---------------------------------------------------------------------------
# Accept / reject
# ---------------------------------------------------------------------------

def accept_proposal(proposal_id: str, personality_name: str, override_triggers: list[str] | None = None) -> str:
    from config import settings, PERSONALITIES_DIR
    inbox = load_inbox()
    proposal = next(
        (p for p in inbox if p.get("id") == proposal_id and p.get("personality", "").lower() == personality_name.lower()),
        None,
    )
    if proposal is None:
        return f"No proposal {proposal_id!r} for {personality_name}"

    pers = next((p for p in settings.personalities if p.name.lower() == personality_name.lower()), None)
    if pers is None:
        return f"Personality {personality_name!r} not found"
    if not pers.lore_cards_file:
        return f"{personality_name} has no lore_cards_file configured — cannot write card"

    lore_path = PERSONALITIES_DIR / pers.lore_cards_file
    personality_names = {p.name.lower() for p in settings.personalities}

    raw_triggers = override_triggers if override_triggers is not None else proposal.get("triggers", [])
    triggers = _validate_triggers(raw_triggers, personality_names)
    if not triggers:
        triggers = [proposal["title"].lower()[:40]]

    _write_card_to_toml(lore_path, proposal["title"], triggers, proposal["content"])
    inbox = [p for p in inbox if p.get("id") != proposal_id]
    save_inbox(inbox)
    return f"Accepted [{proposal_id}] {proposal['title']!r} → {pers.lore_cards_file}  (restart bot to load)"


def accept_all_proposals(personality_name: str) -> str:
    pending = get_inbox_for_personality(personality_name)
    if not pending:
        return f"No pending proposals for {personality_name}"
    results = [accept_proposal(p["id"], personality_name) for p in pending]
    return "\n".join(results)


def reject_proposal(proposal_id: str, personality_name: str) -> str:
    inbox = load_inbox()
    proposal = next(
        (p for p in inbox if p.get("id") == proposal_id and p.get("personality", "").lower() == personality_name.lower()),
        None,
    )
    if proposal is None:
        return f"No proposal {proposal_id!r} for {personality_name}"
    inbox = [p for p in inbox if p.get("id") != proposal_id]
    save_inbox(inbox)
    return f"Rejected [{proposal_id}] {proposal['title']!r}"


def reject_all_proposals(personality_name: str) -> str:
    inbox = load_inbox()
    before = len(inbox)
    inbox = [p for p in inbox if p.get("personality", "").lower() != personality_name.lower()]
    if len(inbox) == before:
        return f"No pending proposals for {personality_name}"
    save_inbox(inbox)
    return f"Rejected {before - len(inbox)} proposal(s) for {personality_name}"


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


def parse_extraction_response(response: str) -> list[dict]:
    results = []
    for m in _LORE_TAG_RE.finditer(response):
        tag_body = m.group(1)
        title = _extract_lore_attr(tag_body, "title")
        triggers_raw = _extract_lore_attr(tag_body, "triggers")
        content = _extract_lore_attr(tag_body, "content")
        if title and content:
            triggers = [t.strip() for t in triggers_raw.split(",") if t.strip()]
            results.append({"operation": "CREATE", "title": title, "triggers": triggers, "content": content})
    return results
