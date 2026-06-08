# Architecture

## File overview

| File | Role |
|------|------|
| `bot.py` | Discord client, slash commands, mention handler, chaos chamber loop, terminal command loop, lore scan |
| `config.py` | Loads `.env` and `bot_config.toml`, produces `Settings` and `Personality` dataclasses |
| `llm.py` | Sends messages to DeepSeek via Anthropic or OpenAI client, tracks spend |
| `lore.py` | Trigger matching, lore capture pipeline, inbox persistence, card write-back, extraction prompts |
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

Every LLM call includes a hidden instruction to emit `<lore title="..." triggers="..." content="..."/>` tags at the end of the response when genuinely new information is encountered. After each LLM response:

1. `strip_and_queue()` in `lore.py` extracts any well-formed tags using a strict regex.
2. Additional passes strip malformed/unclosed tags, `[LORE CAPTURE]` markers, and `<thought>`/`<memory>` tags.
3. Valid proposals are queued to `lore_inbox.json` with a short unique ID and personality attribution.
4. The keeper reviews via terminal commands (`/lore <char> inbox`, `/lore <char> accept`).
5. Accepted proposals are appended to the character's `_lore.toml` file. The bot requires a restart to load the new cards.

## Lore find

`<channel_id> /lore <char> find [-m N]` runs two LLM passes over recent channel history:
- **World pass**: extracts named entities (NPCs, places, objects, recurring bits).
- **Profile pass**: extracts user behavior profiles keyed by display name and Discord ID.

Results are queued to the same inbox. Raw message history is saved to `lore_scrapes/` as a timestamped text file.

## Overused-bit filter

After the initial LLM response, a regex pattern list checks for recurring stale jokes (fake organization names, paperwork/ledger references, etc.). On a hit: one rewrite is requested. If the rewrite still hits the filter, offending sentences are stripped manually. If nothing remains, a neutral fallback line is returned.

## Spend tracking

`budget.py` persists timestamped spend entries to `budget_state.json`. Before each LLM call, hourly and daily totals are checked against configured limits. `BudgetExhausted` is a hard stop — no fallback model. Per-personality exhausted messages are used if configured; the global fallback list is used otherwise.

## Configuration

All runtime settings live in `bot_config.toml`. Characters are declared as `[[personality.characters]]` entries referencing their `.txt` and optional `_lore.toml` files. Chaos chamber channels, spend limits, response style, allowed channel IDs, and deterministic responses are all configured there.
