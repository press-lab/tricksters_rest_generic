# Krog

Krog is a Discord tavern bot powered by DeepSeek. He is blunt, suspicious, devoted to soup, and dramatically affectionate toward one configured user.

## Setup

1. Create a Python 3.11 virtual environment.
2. Install dependencies:

```powershell
python -m pip install -r requirements.txt
```

3. Copy `.env.example` to `.env` and provide the Discord and DeepSeek credentials.
4. Copy `bot_config.example.toml` to `bot_config.toml`.
5. Set Discord channel IDs and the beloved identity:

```toml
[personality]
beloved_name = "BirdyRae"
beloved_user_id = 123456789012345678
```

The Discord user ID is authoritative. A matching display name alone does not trigger Krog's affectionate behavior, which makes it safe to substitute a test user.

## Run

```powershell
python bot.py
```

Krog responds to `/ask`, direct Discord mentions, and the configured chaos chamber. The bot keeps recent channel context but has no persistent lore or brain subsystem.

## Provider

The default configuration uses DeepSeek's Anthropic-compatible endpoint:

```toml
[llm]
provider = "deepseek"
api_format = "anthropic"
base_url = "https://api.deepseek.com/anthropic"
```

Use `api_format = "openai"` with `https://api.deepseek.com` to use the OpenAI-compatible endpoint instead.
