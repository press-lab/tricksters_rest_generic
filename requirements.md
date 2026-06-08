# Requirements

## Core behavior

- Run as a single Discord bot serving multiple named personalities.
- Dispatch to a personality by matching the first word of the user's message against configured character names (case-insensitive).
- Fall back to random selection when no name is provided or the name is unrecognized.
- Respond to `/ask`, direct bot mentions, and the chaos chamber auto-post loop.
- Track last chaos personality per channel; exclude it from random selection to avoid repeats.
- Split responses exceeding 2000 characters across multiple Discord messages.

## Personality system

- Each personality is defined by a plain-text system prompt file and an optional TOML lore file.
- System prompts support `{beloved_name}` substitution at load time.
- Beloved identity is enforced by Discord user ID, not display name.
- Per-personality exhausted messages; global fallback list if none configured.

## Lore system

- Lore cards are stored per-personality in `<name>_lore.toml` files.
- Cards are matched at runtime against conversation text using word-boundary regex; injected only when triggered.
- Meta-questions ("what do you know/remember") inject all cards with recall framing.
- Speaker profile cards are matched by Discord user ID in triggers and framed as personal knowledge.
- LLM responses are silently instructed to emit `<lore .../>` tags for new information.
- Tags are stripped from responses before Discord delivery and queued to `lore_inbox.json`.
- The keeper reviews, accepts, or rejects proposals via terminal commands.
- Accepted cards are appended to the character's TOML file; bot restart loads them.
- Active lore extraction (`/lore <char> find`) scans channel history in two passes (world lore + user profiles) and queues results to the same inbox.

## Quality filters

- Detect overused recurring joke patterns in LLM responses; request one rewrite on a hit.
- If the rewrite still hits the filter, strip offending sentences.
- Sanitize prior messages in context by replacing overused patterns with `[stale bit]`.

## Spend controls

- Enforce configurable hourly and daily spend limits against persisted spend state.
- Hard stop on budget exhaustion — no fallback model.
- LLM can be toggled on/off at runtime via terminal command.

## Terminal administration

- All admin operations happen via stdin while the bot is running — no web panel.
- Lore commands are character-scoped: `/lore <char> list|inbox|accept|reject`.
- `/send` requires an explicit character name; no random fallback for terminal posts.
- `/chaos` accepts an optional character name from both terminal and Discord slash command.

## Channels

- Configurable allowed channel list; empty list means all channels.
- Chaos chamber configured as a separate list of channel entries with per-channel timing.
- Bot defers chaos posts if it has responded recently in the same channel.

## Not in scope

- Persistent user memory outside of lore cards.
- Brain/always-on opinion injection.
- Fallback LLM provider.
- Poetry heckle or jester comment subsystems.
