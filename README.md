# Tricksters Rest

A multi-personality Discord bot. Users call characters by name: `@Tricksters Goblin what's in the cellar?`. Unknown name or no name picks a character at random.

Current characters: **Krog**, **Goblin**, **Vixara**.

## Setup

1. Create a Python 3.11 virtual environment and install dependencies:

```powershell
python -m pip install -r requirements.txt
```

2. Copy `.env.example` to `.env` and fill in credentials:

```env
DISCORD_TOKEN=...
DISCORD_GUILD_ID=...
DEEPSEEK_API_KEY=...
```

3. Copy `bot_config.example.toml` to `bot_config.toml` and configure channels, characters, and spend limits.

4. Add personality files to `personalities/`:
   - `<name>.txt` — system prompt (required)
   - `<name>_lore.toml` — trigger-based lore cards (optional)

## Run

```powershell
python bot.py
```

## Discord usage

```
@Tricksters Goblin <message>     # call a specific character
@Tricksters <message>            # random character
/ask Goblin <message>            # slash command
/chaos                           # random chaos chamber post
/chaos Goblin                    # chaos chamber, specific character
/help                            # usage info
/whereami                        # debug: channel ID and allowlist status
```

## Terminal commands

The bot accepts commands from stdin while running.

```
/help                                      list all commands
/llm on|off|status                         toggle or inspect LLM
/budget                                    show current spend vs limits

/lore <char> list                          list loaded lore cards
/lore <char> inbox                         show pending captured proposals
/lore <char> accept all                    accept all proposals
/lore <char> accept <id> [triggers=t1,t2]  accept one, optional trigger override
/lore <char> reject all
/lore <char> reject <id>

<channel_id> /chaos [char]                 trigger chaos post
<channel_id> /lore <char> find [-m N]      scan channel for new lore (default N=150)
<channel_id> /count [N]                    count messages in channel
<channel_id> /preview <char> <prompt>      test prompt, print only
<channel_id> /send <char> <prompt>         run prompt and post to Discord
```

## Provider

Default configuration uses DeepSeek's Anthropic-compatible endpoint:

```toml
[llm]
provider = "deepseek"
api_format = "anthropic"
base_url = "https://api.deepseek.com/anthropic"
model = "deepseek-v4-flash"
```

Use `api_format = "openai"` with `https://api.deepseek.com` for the OpenAI-compatible endpoint instead.
