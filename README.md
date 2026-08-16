# Tricksters Rest

A multi-personality Discord bot. Users call characters by name: `@Tricksters Goblin what's in the cellar?`. Unknown name or no name picks a character at random.

The active character set is defined by `[[personality.characters]]` entries in
`bot_config.toml`; names and aliases are loaded at startup.

For the module map, startup flow, dependency rules, runtime-file policy, tests,
and safe Git rollback procedure, see [ARCHITECTURE_CONTEXT.md](ARCHITECTURE_CONTEXT.md).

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
OPENROUTER_API_KEY=...  # only required when [llm.fallback] is enabled
```

3. Copy `bot_config.example.toml` to `bot_config.toml` and configure channels, characters, and spend limits.

4. Add personality files to `personalities/`:
   - `<name>.txt` — system prompt (required)
   - `<name>_lore.toml` — trigger-based lore cards (optional)

## Run

```powershell
python bot.py
```

For a local terminal conversation using the same composition root and character
registry, run `python chat.py [character]`.

## Discord usage

```
@Tricksters Goblin <message>     # call a specific character
@Tricksters Vix <message>        # configured aliases route to the same character
@Tricksters <message>            # random character
/ask Goblin <message>            # slash command
/chaos                           # random chaos chamber post
/chaos Goblin                    # chaos chamber, specific character
/help                            # usage info
/whereami                        # debug: channel ID and allowlist status
/points                          # current weekly house standings
/point-history [house] [limit]   # recent point changes
/points-why <house>              # explain a house's current total
/houses                          # complete current house roster
```

Give one personality multiple call names with `aliases = ["AlternateName"]`
in its `[[personality.characters]]` configuration. Each alias also registers
as a slash command on the next bot start.

## Hogwarts roster and discipline

`house_roster.toml` is the sole source of verified Discord identities and house
assignments. Draco, Snape, and Dumbledore all receive that roster as authoritative
application context; their personality lore files do not duplicate it. Draco's
copy is read-only. Snape and Dumbledore can apply serious misconduct deductions
through the real `house_points.sqlite3` event ledger: 100 points for general
misconduct, 200 for abuse directed at a teacher, and 300 for extreme or repeated
misconduct. A member is expelled when cumulative unreversed deductions reach the
configured `expulsion_threshold` (500 by default). Expulsions persist in the same
database and expelled members are removed from the active roster shown to the
characters.

Use optional `prior_points_lost` on a roster member for authoritative deductions
that predate the current event database. These count toward expulsion without
altering the current weekly standings.

## Terminal commands

The bot accepts commands from stdin while running.

```
/help                                      list all commands
/llm on|off|status                         toggle or inspect LLM
/budget                                    show current spend vs limits
/points                                    show current weekly standings
/points help                               show house-point terminal commands
/points history [house] [limit]            show point history
/points change <member_id> <+/-N> <reason> record a point change
/points reverse <event_id> <reason>        reverse a point event
/house <member_id>                         show a member's verified house

/lore <char> list                          list loaded lore cards

<channel_id> /chaos [char]                 trigger chaos post
<channel_id> /lore <char> find [-m N]      scan channel for new lore (default N=150)
<channel_id> /count [N]                    count messages in channel
<channel_id> /dump [N]                     write recent messages under lore_scrapes/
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

An optional secondary provider can keep replies working when the primary cannot
connect, times out, returns a rate/credit error, returns a provider 5xx error, or
reaches the bot's configured primary spend cap:

```toml
[llm.fallback]
enabled = true
provider = "openrouter"
api_format = "openai"
base_url = "https://openrouter.ai/api/v1"
model = "openrouter/free"
key_env = "OPENROUTER_API_KEY"
timeout_seconds = 45
```

Authentication and ordinary bad-request errors do not automatically fail over.
Agent turns are not replayed after a tool has already changed external state.

## Tests

The supported suite uses the standard library only:

```powershell
.\.venv311\Scripts\python.exe -m unittest discover -s tests -v
```

Additional compile, import-side-effect, and composition smoke checks are listed
in [ARCHITECTURE_CONTEXT.md](ARCHITECTURE_CONTEXT.md#validation).
