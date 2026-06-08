# Architecture

## File overview

| File | Role |
|------|------|
| `bot.py` | Discord client, slash commands, mention handler, chaos chamber loop, terminal command loop, lore scan |
| `config.py` | Loads `.env` and `bot_config.toml`, produces `Settings` and `Personality` dataclasses |
| `llm.py` | Sends messages to DeepSeek via Anthropic or OpenAI client, tracks spend |
| `lore.py` | Trigger matching, capture-tag parsing, extraction prompts |
| `lore_store.py` | Source validation, duplicate resolution, audit journal, backups, and TOML write-back |
| `budget.py` | Enforces hourly and daily spend limits against `budget_state.json` |
| `deterministic.py` | Pattern-matched static responses that bypass the LLM entirely |
| `errors.py` | Maps provider exceptions to user-facing messages |

## Multi-personality dispatch

The first word after the bot mention (or after `/ask`) is matched case-insensitively against configured character names. A match routes to that personality. No match or missing name falls back to random selection (or the configured default). The chaos chamber tracks the last personality used per channel and excludes it from random selection to avoid repeats.

## Personality definition

Each personality is defined by two optional files under `personalities/`:

- `<name>.txt` — system prompt loaded at startup. Supports `{beloved_name}` substitution. If a `beloved_user_id` is configured, an identity block is appended instructing the model to recognize that exact Discord ID.
- `<name>_lore.toml` — trigger-based lore cards. Each card has a title, a list of triggers (lowercase strings), and content. Cards are matched at runtime against the full conversation text and injected as a system message only when relevant.

## Context pipeline

For each response:
1. The current Discord author is resolved in Python. An authoritative identity block is placed first in the LLM message list.
2. Discord member mentions in the current message are converted from opaque `<@ID>` tokens to readable display names plus IDs.
3. Recent channel messages are fetched and formatted as user/assistant turns with display name and Discord ID.
4. Overused-bit patterns in prior messages are replaced with `[stale bit]` before injection.
5. Triggered lore cards are assembled into a system message. Numeric ID triggers are ignored during history matching.
6. If the speaker has a profile card (matched by exact Discord user ID), it is injected with active-speaker framing.
7. Cards marked `speaker_only = true` can activate only through that exact current-author ID match, never from a name in history.
8. If the user asks a meta-question ("what do you remember"), all non-speaker-only lore cards are injected with recall framing instead.
9. The final user turn uses an explicit `CURRENT TURN / Speaker / Message` structure rather than a dialogue-style label.

## Lore capture pipeline

Character responses and lore extraction are separate LLM calls. The character produces only the visible reply. A conservative factual extractor receives the current human source message and existing card list:

1. `build_live_extraction_prompt()` asks for one evidence-grounded `<lore .../>` tag or `NO_LORE`.
2. The extraction call uses the same runtime enable switch and hourly/daily budget guard as character responses.
3. `strip_lore_tags()` still removes accidental tags or hidden reasoning from visible character responses.
4. Each candidate must include an exact `evidence` quote from the human source message.
5. `lore_store.py` rejects candidates without a trusted source, exact evidence, schema validity, grounding overlap, or safe UPDATE target.
6. Accepted cards are written directly to the character's `_lore.toml` file under a cross-process file lock.
7. New grounded cards can be created by any human source. Modifying an existing card requires a user ID configured under `[lore].trusted_update_user_ids` or a local terminal source.
8. A matching title updates the existing card; near-duplicates merge into the existing card; ambiguous matches are rejected.
9. Before each write, the old lore file is backed up under `lore_backups/`.
10. Each accepted, unchanged, or rejected proposal is appended to `lore_audit.jsonl` with source metadata.
11. The personality's in-memory lore is reloaded immediately, so no bot restart is required.
12. Spontaneous chaos comments run through a separate continuity extractor. Concrete
    character inventions may create new canon, but chaos output cannot merge into or
    replace an established card.

## Lore find

`<channel_id> /lore <char> find [-m N]` runs two LLM passes over recent channel history:
- **World pass**: extracts named entities (NPCs, places, objects, recurring bits).
- **Profile pass**: extracts user behavior profiles keyed by display name and Discord ID.

Results are validated the same way as live captures. Each extraction must include `source_message_id` and an exact evidence quote from that message before it can write. Raw message history is saved to `lore_scrapes/` as a timestamped text file.

## Overused-bit filter

After the initial LLM response, a regex pattern list checks for recurring stale jokes (fake organization names, paperwork/ledger references, etc.). On a hit: one rewrite is requested. If the rewrite still hits the filter, offending sentences are stripped manually. If nothing remains, a neutral fallback line is returned.

## Spend tracking

`budget.py` persists timestamped spend entries to `budget_state.json`. Before each LLM call, hourly and daily totals are checked against configured limits. `BudgetExhausted` is a hard stop — no fallback model. Per-personality exhausted messages are used if configured; the global fallback list is used otherwise.

## Configuration

All runtime settings live in `bot_config.toml`. Characters are declared as `[[personality.characters]]` entries referencing their `.txt` and optional `_lore.toml` files. Chaos chamber channels, spend limits, response style, allowed channel IDs, and deterministic responses are all configured there.
