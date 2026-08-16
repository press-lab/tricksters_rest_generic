# Architecture context

This file is the operational map for the cleaned application boundaries. The
repository intentionally uses plain factories, dataclasses, and protocols; it
does not use a dependency-injection framework, ORM, event bus, or plugin system.

## Module map

| Module | Responsibility |
| --- | --- |
| `bot.py` | Seven-line executable entrypoint. It starts the composition root and contains no bot behavior. |
| `application.py` | Composition root. Loads settings and constructs the live personality registry, LLM service, lore store, house-point tracker/tool service, conversation service, and Discord client. |
| `config.py` | Frozen configuration dataclasses and explicit TOML/environment loaders. Importing this module does not load production configuration. |
| `personality_registry.py` | Discord-neutral name/alias routing, random/default selection, response labels, and atomic replacement of live personality snapshots after lore reloads. |
| `conversation.py` | Typed identities, history messages, turns, immutable `ConversationContext`, context assembly, response cleanup/repair, error handling, and lore-capture orchestration. |
| `language_model.py` | Instance-owned provider clients, prompt/message construction, budget checks, native tool-call loop, and safe primary/fallback behavior. |
| `llm.py` | Compatibility exports for the explicit `LLMService`; it constructs no clients. |
| `discord_adapter.py` | Discord client factory, events, slash commands, mention handling, chaos scheduling, Discord history translation, and Discord-specific admin operations. |
| `terminal_admin.py` | Terminal command parser and administrator workflows. Discord operations are supplied through the `AdminOperations` protocol. |
| `house_points.py` | House roster, SQLite ledger, weekly periods, reversals, discipline, expulsion, and formatting business logic. |
| `house_point_tools.py` | Character authorization, LLM tool schemas, current-speaker discipline guard, and execution wiring around `HousePointTracker`. |
| `lore.py` | Lore trigger matching, visible-tag stripping, and extraction prompt/parsing logic. Trusted-correction IDs are explicit inputs. |
| `lore_store.py` | Lore validation, locking, backups, audit writes, transactional TOML updates, and registry reload publication through `LoreStore`. |
| `budget.py` | Runtime spend accounting in `budget_state.json`. |
| `deterministic.py` | Pure configured pattern-response matching. |
| `errors.py` | Provider error classification with explicitly supplied user-facing messages. |
| `chat.py` | Terminal chat adapter built from the same application and personality registry; it does not import the Discord adapter. |

## Dependency direction

Dependencies point inward from adapters to application services:

```text
bot.py
  -> application.py
       -> config.py
       -> personality_registry.py
       -> language_model.py -> budget.py
       -> house_point_tools.py -> house_points.py
       -> lore_store.py -> lore.py/config.py
       -> conversation.py -> language_model/lore/house-point tools
  -> discord_adapter.py -> application services

chat.py -> application services
terminal_admin.py -> Application + AdminOperations protocol
```

`conversation.py`, `personality_registry.py`, `language_model.py`, lore
storage, and house-point authorization do not import Discord. The Discord
adapter translates Discord objects into `UserIdentity` and `HistoryMessage`
instances before calling application services.

## Composition and startup

Running `python bot.py` performs this sequence:

1. `application.run_discord()` calls `create_application()`.
2. `load_settings()` reads `.env`, `bot_config.toml`, personality prompts,
   and lore TOML only at this explicit startup boundary.
3. `PersonalityRegistry` owns the live immutable personality snapshot.
4. `HousePointTracker` and `HousePointToolService` are created when enabled.
5. `LLMService` constructs the configured primary client and optional fallback
   client.
6. `LoreStore`, `ContextBuilder`, and `ConversationService` receive their
   dependencies explicitly.
7. `create_discord_bot(application)` creates the Discord client and registers
   events and commands.
8. The entrypoint calls `client.run()`.

Importing `bot`, `config`, `llm`, or `discord_adapter` does not load
production settings, create provider clients, create a Discord client, or open
the house-point database.

## Discord and terminal adapters

`discord_adapter.py` owns Discord behavior: slash commands, mention routing,
reply continuity, message splitting, allowed mentions, chaos posts, the weekly
house announcement, and conversion of Discord history into neutral records.

`terminal_admin.py` owns parsing and dispatch for stdin commands. It can query
or mutate the point ledger, inspect loaded lore, control LLM enablement, and
request channel-scoped operations. Discord-specific count/dump/send/find/chaos
work is implemented by `DiscordAdminOperations` behind the protocol.

`chat.py` is a separate terminal conversation adapter. It uses
`PersonalityRegistry`, `ConversationContext`, and `LLMService` directly and
has no dependency on `bot.py` or `discord_adapter.py`.

## Conversation and context flow

For a Discord reply:

1. The adapter resolves the selected personality through
   `PersonalityRegistry`.
2. `DiscordHistorySource` converts recent Discord messages and mentions to
   typed neutral records.
3. `ContextBuilder` creates an immutable `ConversationContext` containing
   current-speaker identity, compacted turns, triggered lore, and any verified
   roster identity.
4. `HousePointToolService.authorize()` adds only the authority prompt, schemas,
   and executor allowed for that character and real Discord turn.
5. `ConversationService` constructs the explicit current-turn prompt, invokes
   `LLMService`, filters stale bits, repairs incomplete output once, strips
   hidden lore tags, and runs the separate lore extraction call.
6. The Discord adapter applies the router-owned character label and sends
   message chunks.

## Personality and lore reload ownership

`PersonalityRegistry` is the sole owner of the live personality tuple.
`Personality` remains frozen. `LoreStore` never calls
`object.__setattr__` and never imports global settings.

An accepted lore write follows this transaction:

1. Validate the proposal and source against the explicitly configured trusted
   IDs.
2. Lock, back up, and atomically write the personality's lore TOML.
3. Parse the new cards and append the audit event.
4. Ask the registry to replace that personality with a new frozen dataclass
   containing the reloaded cards.
5. Restore the previous file if the write/reload/audit transaction fails.

Future routes resolve the current registry object. Dynamically registered slash
commands also re-resolve by canonical name before each response, so they do not
retain a stale pre-reload personality object.

## House-point authorization

`HousePointTracker` owns roster, ledger, reversal, weekly, discipline, and
expulsion rules. `house_point_tools.py` is the authorization boundary:

- Draco receives the authoritative roster as read-only context.
- Snape and Dumbledore receive authoritative context.
- Mutation tools are exposed only when both a current Discord user ID and
  current Discord message ID exist.
- Discipline can target only the verified author of the current message.
- Tool source keys include the Discord message, character, and tool-call
  identity so persistence remains idempotent and auditable.
- Terminal point mutations call the tracker through the separate administrator
  adapter, never through an LLM tool.

## LLM provider and fallback boundary

`LLMService` owns the primary and fallback SDK clients. Provider construction
occurs only in `create_application()`. It also owns the runtime on/off switch,
budget checks, provider message translation, usage recording, and the bounded
tool loop.

Fallback is allowed for connection/timeout/rate failures, configured credit
exhaustion signals, selected retryable status codes, provider 5xx responses,
empty responses, and the configured local primary spend cap. Authentication and
ordinary bad requests do not fail over. A tool turn is never replayed after a
tool side effect; `UnsafeAgentRetry` preserves at-most-once execution.

## Runtime and generated files

These files are local runtime state and must not be committed:

- credentials and local configuration: `.env`, `bot_config.toml`
- virtual environments and caches: `.venv*/`, `venv/`, `__pycache__/`,
  `.pytest_cache/`, `.ruff_cache/`, `.mypy_cache/`
- spend/relationship state: `budget_state.json`, `relationship_state.json`
- databases and sidecars: `*.sqlite`, `*.sqlite3`, `*.sqlite3-*`
- logs and redirected process output: `*.log`, `*.previous`,
  `bot_err*.txt*`, `bot_out*.txt*`, `bot_pid.txt`
- lore runtime material: `lore_audit.jsonl*`, `lore_backups/`,
  `lore_scrapes/`, `lore_inbox.json`, `lore_since_last_*.txt`,
  personality lock files
- ad-hoc backups/transcripts: `backups/`, `reynaud_leylin_general.txt`,
  and personality files named as original/copy duplicates

Ignored artifacts may remain in the checkout for local recovery or operations.
They are deliberately absent from Git and the pull request.

## Validation

The supported local checks require no pytest dependency:

```powershell
.\.venv311\Scripts\python.exe -m unittest discover -s tests -v
.\.venv311\Scripts\python.exe -m compileall -q -f -x "(\.venv|\.git|__pycache__)" .
git diff --check
```

Import-side-effect smoke:

```powershell
.\.venv311\Scripts\python.exe -c "import bot, config, llm, discord_adapter; assert not hasattr(config, 'settings'); assert not hasattr(discord_adapter, 'bot')"
```

Composition smoke (constructs local services and the command tree but does not
connect to Discord):

```powershell
.\.venv311\Scripts\python.exe -c "from application import create_application; from discord_adapter import create_discord_bot; app=create_application(); create_discord_bot(app)"
```

## Safe rollback and revert

The branch preserves two distinct boundaries:

- `5f3fdb8` — **Checkpoint existing product work**. This contains the
  legitimate pre-refactor source, configuration examples, personalities,
  house-point feature, scripts, documentation, and tests. It is the preservation
  boundary and should normally remain.
- `120104f` — **Refactor application boundaries**. This contains the
  architectural implementation and test migration.
- The commit containing this file and the architecture/README updates is a
  documentation-only refactor commit. Find its exact hash with
  `git log -1 --format=%H -- ARCHITECTURE_CONTEXT.md`.

To undo all refactor and documentation commits while preserving every
checkpointed feature, use a new rollback branch and Git reverts:

```powershell
git switch -c rollback/application-boundaries
git revert --no-commit 5f3fdb8..HEAD
git commit -m "Revert application boundary refactor"
.\.venv311\Scripts\python.exe -m unittest discover -s tests -v
```

The range excludes `5f3fdb8` itself and reverts every descendant commit in
newest-first order. Do not use `git reset --hard` or `git checkout --`.

To undo only the implementation commit for investigation:

```powershell
git revert 120104f
```

That leaves the documentation commit present and therefore temporarily
describes code that is no longer active; prefer the range revert for a coherent
rollback.

Only revert `5f3fdb8` if the explicit goal is to discard the preserved product
work as well. Review that large reverse diff before committing:

```powershell
git revert --no-commit 5f3fdb8
git diff --cached --stat
```
