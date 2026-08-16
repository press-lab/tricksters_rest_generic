"""One-off: pull lore since the last recorded run and update every personality.

Runs the world + user-profile extraction passes ONCE per channel (cheap), then
stores the resulting source-grounded proposals into each personality's own lore
file. store_proposals dedups per-file, so fan-out is safe.
"""
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import discord
sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

from application import Application, create_application
import lore as lore_module
from lore_store import LoreSource, LoreEvidence
from language_model import BudgetExhausted


application: Application

CHANNELS = [1512162994765824073, 1513315475403178105]
BATCH_SIZE = 300  # raw output is capped separately; larger batches reduce prompt overhead


def _load_excluded_user_ids() -> frozenset[int]:
    raw = os.getenv("LORE_EXCLUDED_USER_IDS", "")
    return frozenset(int(value.strip()) for value in raw.split(",") if value.strip())


EXCLUDED_USER_IDS = _load_excluded_user_ids()
REUSE_LATEST_SCRAPES = os.getenv("LORE_REUSE_LATEST_SCRAPES") == "1"

_SCRAPE_LINE_RE = re.compile(
    r"^\[message_id:(?P<message_id>\d+)\] (?P<author_name>.*?) "
    r"\(user_id:(?P<author_id>\d+)\): (?P<content>.*)$"
)

_LAST_RUN_FILE = Path(__file__).resolve().parent / "lore_scrapes" / "last_run.txt"

def _load_cutoff() -> datetime:
    """Use the last-run timestamp if available, otherwise fall back to 48h ago."""
    if _LAST_RUN_FILE.exists():
        line = _LAST_RUN_FILE.read_text(encoding="utf-8").split("(cutoff:")[0].strip()
        # line is the run time, but we want the cutoff from the previous run's end
        # so next run starts where the last one left off
        try:
            return datetime.strptime(line, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc) - timedelta(hours=48)

CUTOFF = _load_cutoff()

client: discord.Client


def build_batch_extraction_prompt(messages_text: str) -> str:
    return (
        "Extract reusable lore from this Discord chat history. Do not roleplay. "
        "Capture only explicit, stable facts supported by exact quotes.\n\n"
        "World lore: named entities worth remembering such as NPCs, patrons, places, "
        "objects, organizations, relationships, events, or recurring bits.\n"
        "User profiles: explicit stable self-disclosures such as names, relationships, "
        "preferences, schedules, or directly stated recurring habits. Do not infer "
        "personality, motives, tone, or private facts from banter.\n\n"
        "Output one <lore .../> card per line, or output exactly NO_LORE if there "
        "are no grounded cards. Each card must include source_message_id and evidence. "
        "Evidence must be an exact quote from that source message.\n"
        "For user profile cards, set speaker_only=\"true\" and include the Discord "
        "user ID as a trigger using the digits from '(user_id:XXXX)' in the text. "
        "For world lore cards, set speaker_only=\"false\".\n\n"
        "Formats:\n"
        '<lore operation="CREATE" title="World Title" triggers="trigger, trigger" '
        'speaker_only="false" content="What is known." source_message_id="123" '
        'evidence="Exact quote."/>\n'
        '<lore operation="CREATE" title="DisplayName" triggers="display name, 1234567890" '
        'speaker_only="true" content="Profile." source_message_id="123" '
        'evidence="Exact quote."/>\n\n'
        f"Chat history:\n{messages_text}"
    )


def parse_extraction_response_safe(response: str) -> list[dict]:
    """Parse lore tags in linear time, including `>` characters inside quotes."""
    proposals: list[dict] = []
    lower = response.lower()
    position = 0
    while True:
        start = lower.find("<lore", position)
        if start < 0:
            break
        boundary = start + len("<lore")
        if boundary < len(response) and response[boundary] not in " \t\r\n/>":
            position = boundary
            continue
        quote = None
        index = boundary
        while index < len(response):
            char = response[index]
            if quote is not None:
                if char == quote:
                    quote = None
            elif char in {'"', "'"}:
                quote = char
            elif char == ">":
                body = response[boundary:index]
                proposal = lore_module._proposal_from_lore_tag(body)
                if proposal is not None:
                    proposals.append(proposal)
                position = index + 1
                break
            index += 1
        else:
            break
    return proposals


def _extract_batch(
    batch: list[str],
    label: str,
    cache_dir: Path,
) -> tuple[list[dict], bool]:
    prompt = build_batch_extraction_prompt("\n".join(batch))
    cache_key = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    cache_path = cache_dir / f"{cache_key}.json"
    if cache_path.exists():
        try:
            batch_proposals = json.loads(cache_path.read_text(encoding="utf-8"))
            print(f"    batch {label}: {len(batch_proposals)} proposal(s) (cached)")
            return batch_proposals, True
        except (OSError, ValueError, TypeError):
            cache_path.unlink(missing_ok=True)
    try:
        r = application.llm.ask_raw(prompt)
        batch_proposals = parse_extraction_response_safe(r)
        temp_path = cache_path.with_suffix(".tmp")
        temp_path.write_text(
            json.dumps(batch_proposals, ensure_ascii=False),
            encoding="utf-8",
        )
        temp_path.replace(cache_path)
        return batch_proposals, True
    except BudgetExhausted:
        raise
    except Exception as e:
        if len(batch) <= 50:
            print(f"    batch {label} failed at minimum split: {e}")
            return [], False
        midpoint = len(batch) // 2
        print(f"    batch {label} failed ({e}); retrying as smaller splits")
        left, left_complete = _extract_batch(batch[:midpoint], f"{label}a", cache_dir)
        right, right_complete = _extract_batch(batch[midpoint:], f"{label}b", cache_dir)
        return left + right, left_complete and right_complete


def extract_for_channel(message_lines: list[str], source: LoreSource) -> tuple[list[dict], bool]:
    proposals: list[dict] = []
    complete = True
    batches = [message_lines[i:i + BATCH_SIZE] for i in range(0, len(message_lines), BATCH_SIZE)]
    cache_dir = lore_module._SCRAPES_DIR / "batch_cache"
    cache_dir.mkdir(exist_ok=True)
    print(f"    {len(message_lines)} message(s) in {len(batches)} batch(es)")

    for n, batch in enumerate(batches, 1):
        try:
            batch_proposals, batch_complete = _extract_batch(batch, str(n), cache_dir)
        except BudgetExhausted as e:
            print(f"    batch {n} skipped (budget): {e}")
            complete = False
            break
        complete = complete and batch_complete

        world = sum(1 for proposal in batch_proposals if not proposal.get("speaker_only"))
        profiles = sum(1 for proposal in batch_proposals if proposal.get("speaker_only"))
        print(f"    batch {n}: {world} world + {profiles} profile")
        proposals.extend(batch_proposals)

    return proposals, complete


async def on_ready():
    print(f"Logged in as {client.user}; cutoff {CUTOFF.isoformat()}")
    if EXCLUDED_USER_IDS:
        print(f"Excluding user ID(s): {', '.join(map(str, sorted(EXCLUDED_USER_IDS)))}")
    lore_module._SCRAPES_DIR.mkdir(exist_ok=True)

    # channel_id -> (proposals, source)
    per_channel: list[tuple[int, list[dict], LoreSource]] = []
    all_complete = True

    for cid in CHANNELS:
        ch = client.get_channel(cid) or await client.fetch_channel(cid)
        messages: list[str] = []
        evidence: list[LoreEvidence] = []
        excluded_count = 0
        saved_scrape = None
        if REUSE_LATEST_SCRAPES:
            saved_scrape = max(
                lore_module._SCRAPES_DIR.glob(f"lore48h_*_{cid}.txt"),
                key=lambda path: path.stat().st_mtime,
                default=None,
            )
        if saved_scrape is not None:
            for line in saved_scrape.read_text(encoding="utf-8").splitlines():
                match = _SCRAPE_LINE_RE.fullmatch(line)
                if match is None:
                    raise ValueError(f"Invalid saved scrape line in {saved_scrape}: {line[:120]!r}")
                author_id = int(match.group("author_id"))
                if author_id in EXCLUDED_USER_IDS:
                    raise ValueError(f"Excluded user found in saved scrape {saved_scrape}")
                messages.append(line)
                evidence.append(LoreEvidence(
                    text=match.group("content"),
                    message_id=int(match.group("message_id")),
                    channel_id=cid,
                    author_id=author_id,
                    author_name=match.group("author_name"),
                ))
            print(f"\nReusing filtered scrape {saved_scrape.name}")
        else:
            async for msg in ch.history(limit=None, after=CUTOFF, oldest_first=True):
                if msg.author.bot:
                    continue
                referenced = getattr(getattr(msg, "reference", None), "resolved", None)
                referenced_author_id = getattr(getattr(referenced, "author", None), "id", None)
                mentions_excluded_user = any(
                    user.id in EXCLUDED_USER_IDS for user in getattr(msg, "mentions", ())
                )
                if (
                    msg.author.id in EXCLUDED_USER_IDS
                    or mentions_excluded_user
                    or referenced_author_id in EXCLUDED_USER_IDS
                ):
                    excluded_count += 1
                    continue
                content = " ".join(msg.content.split())
                if not content:
                    continue
                messages.append(
                    f"[message_id:{msg.id}] {msg.author.display_name} "
                    f"(user_id:{msg.author.id}): {content}"
                )
                evidence.append(LoreEvidence(
                    text=content,
                    message_id=msg.id,
                    channel_id=cid,
                    author_id=msg.author.id,
                    author_name=msg.author.display_name,
                ))

        print(
            f"\nChannel {cid}: {len(messages)} human message(s) "
            f"({excluded_count} excluded)"
        )
        if not messages:
            continue

        # Save fresh scrapes for the record. Reused scrapes are already durable.
        if saved_scrape is None:
            scrape = lore_module._SCRAPES_DIR / f"lore48h_{int(time.time())}_{cid}.txt"
            scrape.write_text("\n".join(messages), encoding="utf-8")

        source = LoreSource(kind="channel_scan", items=tuple(evidence))
        proposals, complete = await asyncio.to_thread(extract_for_channel, messages, source)
        all_complete = all_complete and complete
        per_channel.append((cid, proposals, source))

    # Fan out every channel's proposals into every personality's lore file.
    print("\n=== Storing into personalities ===")
    for p in application.personalities.personalities:
        if not p.lore_cards_file:
            print(f"{p.name}: SKIP (no lore_cards_file)")
            continue
        total = 0
        for cid, proposals, source in per_channel:
            if not proposals:
                continue
            try:
                total += await asyncio.to_thread(
                    application.lore_store.store_proposals,
                    proposals,
                    p.name,
                    source,
                )
            except Exception as e:
                print(f"  {p.name} (chan {cid}) store failed: {e}")
                all_complete = False
        print(f"{p.name}: {total} new/updated card(s)")

    # Write human-readable timestamp so we know when the last pull ran
    ts_file = Path(__file__).resolve().parent / "lore_scrapes" / "last_run.txt"
    if all_complete:
        ts_file.write_text(
            f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')} "
            f"(cutoff: {CUTOFF.strftime('%Y-%m-%d %H:%M:%S UTC')})\n",
            encoding="utf-8",
        )
        print(f"\nTimestamp written to {ts_file}")
    else:
        print(f"\nRun incomplete; timestamp not written to {ts_file}")

    await client.close()


if __name__ == "__main__":
    application = create_application()
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    client.event(on_ready)
    client.run(application.settings.discord_token)
