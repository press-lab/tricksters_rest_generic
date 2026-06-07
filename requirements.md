# Requirements

- Run as a Discord bot with message-content intent.
- Respond to `/ask` and direct mentions in configured channels.
- Preserve short recent-channel context without persistent user memory.
- Use DeepSeek through either its Anthropic- or OpenAI-compatible endpoint.
- Enforce configurable hourly and daily spending limits.
- Keep Krog's personality in `bot_config.toml`.
- Identify Krog's beloved by configurable Discord user ID and display name.
- Allow the beloved identity to be replaced with a test user.
- Do not include lore extraction, lore storage, private brain storage, or associated commands.
- Keep responses short, simple, blunt, and non-abusive.
