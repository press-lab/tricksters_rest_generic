from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
import time
import uuid
from typing import Callable, Protocol

from tomlkit import aot, document, dumps, parse, table

from config import LoreCard, Personality


logger = logging.getLogger("discord_ask_bot.lore")

_BASE_DIR = Path(__file__).resolve().parent
_AUDIT_PATH = _BASE_DIR / "lore_audit.jsonl"
_BACKUPS_DIR = _BASE_DIR / "lore_backups"
_THREAD_LOCK = threading.RLock()

_MAX_TITLE_LENGTH = 80
_MAX_TRIGGER_LENGTH = 80
_MAX_CONTENT_LENGTH = 1200
_MAX_EVIDENCE_LENGTH = 400
_LOCK_TIMEOUT_SECONDS = 10.0

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9'_-]*", re.IGNORECASE)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_UNCERTAIN_RE = re.compile(
    r"\b(maybe|perhaps|possibly|probably|might|could be|i think|i guess|"
    r"not sure|do not know|don't know|no idea|rumou?r)\b",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"\b(no|not|never|isn't|aren't|wasn't|weren't|doesn't|didn't|don't|cannot|can't)\b",
    re.IGNORECASE,
)
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "but", "by", "can",
    "did", "do", "does", "for", "from", "had", "has", "have", "he", "her",
    "hers", "him", "his", "i", "if", "in", "is", "it", "its", "me", "my",
    "not", "of", "on", "or", "our", "she", "that", "the", "their", "them",
    "they", "this", "to", "was", "we", "were", "will", "with", "you", "your",
})
_PARAPHRASE_TOKENS = frozenset({
    "claims", "confirmed", "confirms", "known", "likes", "preference",
    "prefers", "said", "says", "stated", "states", "told", "treats", "wants",
})
_COMMON_TRIGGERS = frozenset({
    "back", "blood", "bone", "curse", "dark", "deal", "door", "eyes", "face",
    "fire", "force", "gold", "good", "hand", "iron", "kind", "land", "light",
    "magic", "mark", "most", "move", "much", "name", "night", "only", "part",
    "people", "person", "place", "plan", "power", "road", "room", "same",
    "shadow", "sign", "silver", "stone", "storm", "task", "thing", "time",
    "turn", "type", "voice", "wall", "water", "wind", "witch", "wood", "work",
    "world", "year",
})


class LoreRegistry(Protocol):
    @property
    def personalities(self) -> tuple[Personality, ...]: ...

    def find(self, name: str) -> Personality | None: ...

    def update_lore_cards(
        self,
        personality_name: str,
        lore_cards: tuple[LoreCard, ...],
    ) -> Personality: ...


@dataclass(frozen=True)
class LoreEvidence:
    text: str
    message_id: int | None = None
    channel_id: int | None = None
    author_id: int | None = None
    author_name: str | None = None


@dataclass(frozen=True)
class LoreSource:
    kind: str
    items: tuple[LoreEvidence, ...]

    @classmethod
    def single(
        cls,
        kind: str,
        text: str,
        *,
        message_id: int | None = None,
        channel_id: int | None = None,
        author_id: int | None = None,
        author_name: str | None = None,
    ) -> "LoreSource":
        return cls(
            kind=kind,
            items=(
                LoreEvidence(
                    text=text,
                    message_id=message_id,
                    channel_id=channel_id,
                    author_id=author_id,
                    author_name=author_name,
                ),
            ),
        )


@dataclass(frozen=True)
class LoreDecision:
    accepted: bool
    reason: str
    proposal: dict
    evidence: LoreEvidence | None = None


def _normalize_space(value: str) -> str:
    return " ".join(value.split()).strip()


def _normalize_evidence_quote(value: str) -> str:
    value = _normalize_space(value)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    return value


def _normalize_key(value: str) -> str:
    return " ".join(_TOKEN_RE.findall(value.lower()))


def _tokens(value: str) -> set[str]:
    result: set[str] = set()
    for raw_token in _TOKEN_RE.findall(value.lower()):
        token = raw_token[:-2] if raw_token.endswith("'s") else raw_token
        if len(token) > 1 and token not in _STOPWORDS:
            result.add(token)
    return result


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _plain(value):
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if hasattr(value, "unwrap"):
        return _plain(value.unwrap())
    return value


def _card_dict(card) -> dict:
    return {
        "title": str(card.get("title", "")).strip(),
        "triggers": [
            str(trigger).strip().lower()
            for trigger in card.get("triggers", [])
            if str(trigger).strip()
        ],
        "content": str(card.get("content", "")).strip(),
        "speaker_only": bool(card.get("speaker_only", False)),
    }


def _sanitize_triggers(
    triggers: list[str],
    personality_names: set[str],
    fallback_title: str,
) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw_trigger in triggers:
        trigger = _normalize_space(str(raw_trigger)).lower()
        if not trigger or trigger in seen or len(trigger) > _MAX_TRIGGER_LENGTH:
            continue
        if (
            trigger in personality_names
            or trigger.isdigit()
            or " " in trigger
            or trigger not in _COMMON_TRIGGERS
        ):
            result.append(trigger)
            seen.add(trigger)
        if len(result) == 4:
            break
    if not result:
        fallback = _normalize_space(fallback_title).lower()[:_MAX_TRIGGER_LENGTH]
        if fallback:
            result.append(fallback)
    return result


def _select_evidence(proposal: dict, source: LoreSource | None) -> tuple[LoreEvidence | None, str | None]:
    if source is None or not source.items:
        return None, "missing_human_source"
    if source.kind not in {
        "discord_message",
        "slash_command",
        "terminal",
        "channel_scan",
        "chaos_comment",
    }:
        return None, "untrusted_source_kind"

    source_message_id = proposal.get("source_message_id")
    if source_message_id not in {None, ""}:
        try:
            wanted = int(source_message_id)
        except (TypeError, ValueError):
            return None, "invalid_source_message_id"
        for item in source.items:
            if item.message_id == wanted:
                return item, None
        return None, "source_message_not_found"

    if len(source.items) == 1:
        return source.items[0], None
    return None, "source_message_id_required"


def validate_proposal(
    proposal: dict,
    personality_name: str,
    source: LoreSource | None,
) -> LoreDecision:
    normalized = dict(proposal)
    title = _normalize_space(str(normalized.get("title", "")))
    content = _normalize_space(str(normalized.get("content", "")))
    evidence_quote = _normalize_evidence_quote(str(normalized.get("evidence", "")))
    operation = str(normalized.get("operation", "CREATE")).upper()
    triggers = [
        _normalize_space(str(trigger))
        for trigger in normalized.get("triggers", [])
        if _normalize_space(str(trigger))
    ]

    normalized.update({
        "title": title,
        "content": content,
        "evidence": evidence_quote,
        "operation": operation,
        "triggers": triggers,
        "speaker_only": bool(normalized.get("speaker_only", False)),
    })

    evidence, source_error = _select_evidence(normalized, source)
    if source_error:
        return LoreDecision(False, source_error, normalized)
    if operation not in {"CREATE", "UPDATE"}:
        return LoreDecision(False, "invalid_operation", normalized, evidence)
    if source is not None and source.kind == "chaos_comment":
        if operation != "CREATE":
            return LoreDecision(False, "chaos_update_not_allowed", normalized, evidence)
        if normalized["speaker_only"]:
            return LoreDecision(False, "chaos_speaker_profile_not_allowed", normalized, evidence)
    if not title or len(title) > _MAX_TITLE_LENGTH or "\n" in title or _CONTROL_RE.search(title):
        return LoreDecision(False, "invalid_title", normalized, evidence)
    if not content or len(content) > _MAX_CONTENT_LENGTH or _CONTROL_RE.search(content):
        return LoreDecision(False, "invalid_content", normalized, evidence)
    if "<lore" in content.lower():
        return LoreDecision(False, "nested_lore_tag", normalized, evidence)
    if not evidence_quote or len(evidence_quote) > _MAX_EVIDENCE_LENGTH:
        return LoreDecision(False, "missing_or_long_evidence", normalized, evidence)
    if len(triggers) > 8 or any(len(trigger) > _MAX_TRIGGER_LENGTH for trigger in triggers):
        return LoreDecision(False, "invalid_triggers", normalized, evidence)

    source_text = _normalize_space(evidence.text)
    if evidence_quote.casefold() not in source_text.casefold():
        return LoreDecision(False, "evidence_not_in_source", normalized, evidence)
    if _UNCERTAIN_RE.search(evidence_quote):
        return LoreDecision(False, "speculative_evidence", normalized, evidence)
    if bool(_NEGATION_RE.search(evidence_quote)) != bool(_NEGATION_RE.search(content)):
        return LoreDecision(False, "negation_mismatch", normalized, evidence)

    supported_text = " ".join(filter(None, [
        evidence_quote,
        evidence.author_name or "",
        str(evidence.author_id or ""),
        personality_name,
    ]))
    proposal_tokens = _tokens(f"{title} {content} {' '.join(triggers)}")
    content_tokens = _tokens(content)
    supported_tokens = _tokens(supported_text)
    overlap = proposal_tokens & supported_tokens
    required_overlap = 1 if len(proposal_tokens) <= 4 else 2
    coverage = len(overlap) / max(len(proposal_tokens), 1)
    if len(overlap) < required_overlap or coverage < 0.40:
        return LoreDecision(False, "content_not_grounded_in_evidence", normalized, evidence)
    unsupported_content = (
        content_tokens - supported_tokens - _PARAPHRASE_TOKENS
    )
    if unsupported_content:
        return LoreDecision(False, "content_not_grounded_in_evidence", normalized, evidence)

    source_numbers = set(re.findall(r"\b\d+\b", supported_text))
    proposal_numbers = set(re.findall(r"\b\d+\b", f"{title} {content} {' '.join(triggers)}"))
    if proposal_numbers - source_numbers:
        return LoreDecision(False, "unsupported_numeric_fact", normalized, evidence)

    if normalized["speaker_only"]:
        author_id = str(evidence.author_id or "")
        if not author_id or author_id not in triggers:
            return LoreDecision(False, "speaker_profile_missing_author_id", normalized, evidence)

    return LoreDecision(True, "grounded", normalized, evidence)


def _card_match_score(card: dict, proposal: dict) -> float:
    if bool(card.get("speaker_only")) != bool(proposal.get("speaker_only")):
        return 0.0

    old_title = _normalize_key(str(card.get("title", "")))
    new_title = _normalize_key(str(proposal.get("title", "")))
    if not old_title or not new_title:
        return 0.0
    if old_title == new_title:
        return 1.0

    title_ratio = SequenceMatcher(None, old_title, new_title).ratio()
    title_jaccard = _jaccard(_tokens(old_title), _tokens(new_title))
    old_triggers = set(str(item).lower() for item in card.get("triggers", []))
    new_triggers = set(str(item).lower() for item in proposal.get("triggers", []))
    trigger_overlap = old_triggers & new_triggers
    content_jaccard = _jaccard(
        _tokens(str(card.get("content", ""))),
        _tokens(str(proposal.get("content", ""))),
    )

    numeric_overlap = {item for item in trigger_overlap if item.isdigit()}
    if numeric_overlap:
        return 0.98
    if title_ratio >= 0.88 or title_jaccard >= 0.67:
        return max(title_ratio, title_jaccard)
    if len(trigger_overlap) >= 2 and content_jaccard >= 0.20:
        return 0.82 + min(content_jaccard, 0.15)
    return 0.0


def _find_matching_card(cards, proposal: dict) -> tuple[int | None, str | None]:
    title_key = _normalize_key(proposal["title"])
    exact = [
        index
        for index, card in enumerate(cards)
        if _normalize_key(str(card.get("title", ""))) == title_key
        and bool(card.get("speaker_only", False)) == bool(proposal.get("speaker_only", False))
    ]
    if exact:
        return exact[0], None
    if proposal["operation"] == "UPDATE":
        return None, "update_target_not_found"

    scored = sorted(
        (
            (_card_match_score(_card_dict(card), proposal), index)
            for index, card in enumerate(cards)
        ),
        reverse=True,
    )
    scored = [(score, index) for score, index in scored if score >= 0.82]
    if not scored:
        return None, None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.05:
        return None, "ambiguous_duplicate_match"
    return scored[0][1], None


def _source_can_update_existing(
    source: LoreSource | None,
    evidence: LoreEvidence | None,
    trusted_update_user_ids: frozenset[int],
) -> bool:
    if source is not None and source.kind == "terminal":
        return True
    return bool(evidence and evidence.author_id in trusted_update_user_ids)


def _merge_content(existing: str, incoming: str) -> tuple[str | None, str]:
    existing = existing.strip()
    incoming = incoming.strip()
    if not incoming:
        return existing, "unchanged"
    if not existing:
        return incoming, "updated"

    old_sentences = [sentence.strip() for sentence in _SENTENCE_RE.split(existing) if sentence.strip()]
    new_sentences = [sentence.strip() for sentence in _SENTENCE_RE.split(incoming) if sentence.strip()]
    additions: list[str] = []
    for sentence in new_sentences:
        normalized = _normalize_key(sentence)
        duplicate = any(
            SequenceMatcher(None, normalized, _normalize_key(old)).ratio() >= 0.86
            or _jaccard(_tokens(sentence), _tokens(old)) >= 0.78
            for old in old_sentences + additions
        )
        if not duplicate:
            additions.append(sentence)

    if not additions:
        return existing, "unchanged"
    merged = "\n".join([existing] + additions)
    if len(merged) > _MAX_CONTENT_LENGTH:
        return None, "card_content_limit"
    return merged, "updated"


@contextmanager
def _process_file_lock(lock_path: Path, timeout: float = _LOCK_TIMEOUT_SECONDS):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    acquired = False
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for lore lock: {lock_path}")
                time.sleep(0.05)
        yield
    finally:
        try:
            if acquired:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _load_document(path: Path):
    if path.exists():
        text = path.read_text(encoding="utf-8")
        doc = parse(text)
    else:
        text = None
        doc = document()
    cards = doc.get("cards")
    if cards is None:
        cards = aot()
        doc.add("cards", cards)
    if not isinstance(cards, list):
        raise ValueError(f"{path.name}: cards must be an array of tables")
    return text, doc, cards


def _backup_existing(
    path: Path,
    personality_name: str,
    backups_dir: Path = _BACKUPS_DIR,
) -> Path | None:
    if not path.exists():
        return None
    safe_name = re.sub(r"[^a-z0-9_-]+", "_", personality_name.lower()).strip("_") or "unknown"
    destination_dir = backups_dir / safe_name
    destination_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    destination = destination_dir / f"{stamp}-{uuid.uuid4().hex[:8]}-{path.name}"
    shutil.copy2(path, destination)
    return destination


def _atomic_write(path: Path, text: str) -> None:
    parse(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _restore_text(path: Path, previous_text: str | None) -> None:
    if previous_text is None:
        if path.exists():
            path.unlink()
        return
    _atomic_write(path, previous_text)


def _source_record(source: LoreSource | None, evidence: LoreEvidence | None) -> dict:
    if source is None:
        return {}
    record = {
        "kind": source.kind,
        "message_count": len(source.items),
    }
    if evidence is not None:
        excerpt = _normalize_space(evidence.text)[:500]
        record.update({
            "message_id": evidence.message_id,
            "channel_id": evidence.channel_id,
            "author_id": evidence.author_id,
            "author_name": evidence.author_name,
            "excerpt": excerpt,
            "sha256": hashlib.sha256(evidence.text.encode("utf-8")).hexdigest(),
        })
    return record


def _append_audit_event(
    event: dict,
    audit_path: Path = _AUDIT_PATH,
) -> None:
    event = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **event,
    }
    lock_path = audit_path.with_suffix(audit_path.suffix + ".lock")
    with _process_file_lock(lock_path):
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def _audit_rejection(
    personality_name: str,
    decision: LoreDecision,
    source: LoreSource | None,
    audit_path: Path = _AUDIT_PATH,
) -> None:
    try:
        _append_audit_event({
            "status": "rejected",
            "personality": personality_name,
            "reason": decision.reason,
            "proposal": _plain(decision.proposal),
            "source": _source_record(source, decision.evidence),
        }, audit_path)
    except Exception:
        logger.exception("Failed to audit rejected lore for %s", personality_name)


def _apply_proposal(
    cards,
    proposal: dict,
    *,
    allow_existing_update: bool,
) -> tuple[str, dict | None, dict | None, str | None]:
    match_index, match_error = _find_matching_card(cards, proposal)
    if match_error:
        return "rejected", None, None, match_error

    triggers = proposal["triggers"]
    if match_index is None:
        entry = table()
        entry.add("title", proposal["title"])
        entry.add("triggers", triggers)
        if proposal.get("speaker_only"):
            entry.add("speaker_only", True)
        entry.add("content", proposal["content"])
        cards.append(entry)
        return "created", None, _card_dict(entry), None

    card = cards[match_index]
    before = _card_dict(card)
    if not allow_existing_update:
        return "rejected", before, None, "update_not_authorized"

    if proposal["operation"] == "UPDATE":
        new_content = proposal["content"]
        content_result = "updated" if new_content != before["content"] else "unchanged"
    else:
        new_content, content_result = _merge_content(before["content"], proposal["content"])
        if new_content is None:
            return "rejected", before, None, content_result

    merged_triggers = list(dict.fromkeys(before["triggers"] + triggers))
    if len(merged_triggers) > 4:
        merged_triggers = merged_triggers[:4]
    new_speaker_only = before["speaker_only"] or bool(proposal.get("speaker_only"))

    if (
        content_result == "unchanged"
        and merged_triggers == before["triggers"]
        and new_speaker_only == before["speaker_only"]
    ):
        return "unchanged", before, before, None

    card["content"] = new_content
    card["triggers"] = merged_triggers
    if new_speaker_only:
        card["speaker_only"] = True
    return "updated", before, _card_dict(card), None


class LoreStore:
    """Persist lore and publish reloads through an explicit registry boundary."""

    def __init__(
        self,
        registry: LoreRegistry,
        *,
        personalities_dir: Path,
        trusted_update_user_ids: frozenset[int] = frozenset(),
        lore_loader: Callable[[str], tuple[LoreCard, ...]],
        audit_path: Path | None = None,
        backups_dir: Path | None = None,
    ) -> None:
        self.registry = registry
        self.personalities_dir = personalities_dir
        self.trusted_update_user_ids = trusted_update_user_ids
        self.lore_loader = lore_loader
        root = personalities_dir.parent
        self.audit_path = audit_path or root / "lore_audit.jsonl"
        self.backups_dir = backups_dir or root / "lore_backups"

    def store_proposals(
        self,
        proposals: list[dict],
        personality_name: str,
        source: LoreSource | None,
    ) -> int:
        """Validate and transactionally upsert source-grounded proposals."""
        personality = self.registry.find(personality_name)
        if personality is None:
            raise ValueError(f"Personality {personality_name!r} not found")
        if not personality.lore_cards_file:
            raise ValueError(
                f"{personality_name} has no lore_cards_file configured"
            )

        lore_path = self.personalities_dir / personality.lore_cards_file
        lock_path = lore_path.with_suffix(lore_path.suffix + ".lock")
        personality_names = {
            item.name.lower() for item in self.registry.personalities
        }
        stored = 0

        with _THREAD_LOCK, _process_file_lock(lock_path):
            for raw_proposal in proposals:
                decision = validate_proposal(
                    raw_proposal,
                    personality_name,
                    source,
                )
                if not decision.accepted:
                    _audit_rejection(
                        personality_name,
                        decision,
                        source,
                        self.audit_path,
                    )
                    logger.warning(
                        "Lore %s rejected: %s",
                        personality_name,
                        decision.reason,
                    )
                    continue

                previous_text, doc, cards = _load_document(lore_path)
                proposal = dict(decision.proposal)
                proposal["triggers"] = _sanitize_triggers(
                    proposal.get("triggers", []),
                    personality_names,
                    proposal["title"],
                )
                operation = proposal["operation"]
                if operation == "UPDATE":
                    proposal["title"] = _normalize_space(proposal["title"])

                result, before, after, apply_error = _apply_proposal(
                    cards,
                    proposal,
                    allow_existing_update=_source_can_update_existing(
                        source,
                        decision.evidence,
                        self.trusted_update_user_ids,
                    ),
                )
                if apply_error:
                    rejected = LoreDecision(
                        False,
                        apply_error,
                        proposal,
                        decision.evidence,
                    )
                    _audit_rejection(
                        personality_name,
                        rejected,
                        source,
                        self.audit_path,
                    )
                    logger.warning(
                        "Lore %s rejected: %s",
                        personality_name,
                        apply_error,
                    )
                    continue
                if result == "unchanged":
                    _append_audit_event(
                        {
                            "status": "unchanged",
                            "personality": personality_name,
                            "operation": operation,
                            "proposal": _plain(proposal),
                            "before": before,
                            "after": after,
                            "source": _source_record(source, decision.evidence),
                        },
                        self.audit_path,
                    )
                    continue

                backup_path = _backup_existing(
                    lore_path,
                    personality_name,
                    self.backups_dir,
                )
                new_text = dumps(doc)
                try:
                    _atomic_write(lore_path, new_text)
                    reloaded = self.lore_loader(personality.lore_cards_file)
                    _append_audit_event(
                        {
                            "status": "accepted",
                            "personality": personality_name,
                            "operation": operation,
                            "result": result,
                            "proposal": _plain(proposal),
                            "before": before,
                            "after": after,
                            "backup": (
                                str(backup_path) if backup_path else None
                            ),
                            "source": _source_record(source, decision.evidence),
                        },
                        self.audit_path,
                    )
                    self.registry.update_lore_cards(
                        personality.name,
                        reloaded,
                    )
                except Exception:
                    _restore_text(lore_path, previous_text)
                    logger.exception(
                        "Lore transaction rolled back for %s",
                        personality_name,
                    )
                    raise

                stored += 1
                logger.info(
                    "Lore %s: %s %r in %s",
                    personality_name,
                    result,
                    after["title"] if after else proposal["title"],
                    personality.lore_cards_file,
                )

        return stored
