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

## Trivia with Bob

Bob is an over-the-top game show host who runs channel-wide trivia. Talk to him naturally:

```
@Tricksters Bob hit me with some history trivia
@Tricksters Bob give me a hint
@Tricksters Bob I give up
@Tricksters Bob what categories you got?
```

Once a question is live, anyone in the channel can just type an answer (no mention needed).
First correct answer wins. There's no timer: a question stays open until someone gets it,
someone gives up, or someone asks for a new one.

Slash commands do the same things without using the LLM, so they work even when it's down:

```
/trivia question [category] [difficulty]
/trivia hint
/trivia skip
/trivia categories
```

How it works:
- Questions come only from the question bank (`trivia.sqlite3`). Bob never invents them, and the
  LLM never sees the answer while a question is live.
- Answers are graded by code (case, punctuation, articles, small typos). Close calls like
  "Lincoln" for "Abraham Lincoln" get one short LLM judge call. Numbers must match exactly.
- Every finished round is recorded in the `rounds` table (winner, question, category,
  difficulty, hints used). A points system can be added later by subscribing to
  `trivia_tools.ROUND_END_LISTENERS` and scoring from that table, including past rounds.

Loading questions:

```powershell
python scripts/import_trivia.py path\to\questions.csv
```

CSV columns: `question`, `answer`, `category` (required), plus optional `aliases`
(other accepted answers separated by `|`), `subcategory`, `difficulty` (easy/medium/hard),
and `source`. Duplicates are skipped, so re-importing is safe. Easiest way: drop the CSV into `trivia_data/`
and restart the bot. New or changed files there are imported automatically on startup.

Topics ("sub categories"): questions are auto-tagged with topics like Harry Potter, Dragon Ball,
Marvel, Pokémon, NFL or Recent Pop Culture (2020s) from their text (see `trivia_topics.py`).
Players can ask for a topic by name ("a DBZ question"), and anything else is matched against
question text. `/trivia categories [category]` lists categories, popular topics, or the topics
inside one category.

Config lives in the `[trivia]` section of `bot_config.toml`.

### Points

| Event | Points |
|---|---|
| Correct answer | 10 |
| Each hint used before the win | -3 (never below 4) |
| Steal: winning a question someone else asked for | +3 |
| Streak: consecutive wins, nobody else winning in between | +2 per extra win, max +6 |
| Streak breaker: ending someone's streak of 3+ | +3 |

Late answers and upheld appeals score normally. Reveals and skips don't break streaks.
Each player gets 3 wrong guesses per question; after that their guesses get a ⛔ and are ignored.

`/trivia leaderboard [this week | all time]`, `/trivia me`, or ask Bob ("who's winning?",
"what's my score?"). The weekly board resets Monday at midnight (`week_reset_utc_offset`).
Scores are rebuilt from round history whenever the rules in `trivia_points.py` change.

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

Paid DeepSeek first, free OpenRouter as backup (`DEEPSEEK_API_KEY` and `OPENROUTER_API_KEY` in `.env`):

```toml
[llm]
provider = "deepseek"
api_format = "openai"
base_url = "https://api.deepseek.com"
model = "deepseek-flash"
thinking = "disabled"

[llm.fallback]
enabled = true
provider = "openrouter"
model = "google/gemma-4-31b-it:free"
fallback_models = ["google/gemma-4-26b-a4b-it:free", "openrouter/free"]
key_env = "OPENROUTER_API_KEY"
use_for_lore = false
```

- DeepSeek answers until `[budget]` limits are hit (rolling last hour / last 24 hours), then the
  free model takes over until spend drops back under the limit. DeepSeek errors also fall back.
- Only DeepSeek spend counts toward the budget. Costs use DeepSeek's published peak/off-peak
  rates (see `budget.py`).
- Lore extraction stays on DeepSeek only unless `use_for_lore = true`, so it can't burn the
  free tier's daily request limit.
- `/llm status` in the terminal shows which model is active right now.
