# Architecture

The canonical operational architecture, dependency map, runtime-file policy,
validation commands, and Git rollback instructions live in
[ARCHITECTURE_CONTEXT.md](ARCHITECTURE_CONTEXT.md).

## Boundary summary

- `bot.py` is a thin executable. `application.py` is the only production
  composition root.
- `discord_adapter.py`, `terminal_admin.py`, and `chat.py` are adapters.
- `personality_registry.py` owns Discord-neutral character routing and live
  immutable personality snapshots.
- `conversation.py` owns typed context construction and response
  orchestration.
- `language_model.py` owns explicitly constructed provider clients, budget
  checks, fallback, and tool-call safety.
- `house_point_tools.py` is the authorization/execution boundary around the
  business and persistence rules in `house_points.py`.
- `lore_store.py` owns transactional lore persistence and publishes reloads
  through `PersonalityRegistry`; frozen personalities are replaced, never
  mutated.

The intended direction is adapters → application services → business/persistence
modules. Business and orchestration modules do not import Discord.

## Response flow

1. The selected name or alias resolves through `PersonalityRegistry`.
2. The Discord adapter translates the current author, mentions, and recent
   history into neutral identity/history dataclasses.
3. `ContextBuilder` produces an immutable `ConversationContext` with current
   identity, compacted turns, triggered lore, and verified roster identity.
4. `HousePointToolService` adds only authority and tools permitted for the
   selected character and current real Discord turn.
5. `ConversationService` invokes `LLMService`, performs response cleanup and
   repair, strips hidden tags, and runs the separate lore extraction call.
6. The Discord adapter applies the deterministic character label and sends safe
   chunks.

## Lore flow

Live replies and lore extraction remain separate provider calls. Proposals must
be source-grounded and pass `lore_store.py` validation. Accepted changes are
locked, backed up, atomically written, audited, parsed, and then published as a
new frozen personality value in the registry. Chaos output may create new canon
but cannot replace established cards.

## Provider flow

`LLMService` owns primary/fallback clients and decides whether a failure is safe
to fail over. Authentication and ordinary bad requests remain visible.
Connection, timeout, rate/credit, selected retryable status, provider 5xx, empty
response, and local primary-budget conditions may use the configured fallback.
Once an LLM tool has produced a side effect, that turn is not replayed.
