# Architecture

## Runtime

- `bot.py` owns Discord commands, mention handling, recent channel context, timed chaos posts, and terminal controls.
- `config.py` loads `.env` and `bot_config.toml`, validates provider settings, substitutes the configured beloved name, and adds exact Discord ID matching instructions.
- `llm.py` adapts the shared message format to DeepSeek's Anthropic- or OpenAI-compatible API.
- `budget.py` enforces hourly and daily spending limits.
- `deterministic.py` handles simple configured responses without an API call.
- `errors.py` maps provider failures to user-facing messages.

## Context

Recent channel messages are sent as user and assistant turns. Human turns include display name and Discord user ID. The current speaker is also identified in a system message so Krog can reliably distinguish the configured beloved from other users.

There is no persistent memory subsystem. No user profiles, extracted facts, private thoughts, or chat scrapes are stored.

## Configuration

Krog's personality lives in `[personality].system_prompt`. `{beloved_name}` is replaced at startup. `beloved_user_id` is used as the authoritative identity check.
