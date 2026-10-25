# Daily guest routine

A brief for an AI agent (Claude, Codex, or similar) that writes the **daily guest** for the
Discord daily events. Read this whole file before writing a guest.

## What a guest is

Every day at 9am Pacific, each events channel gets one event (Rule of the day, The Visitor,
Hidden key, Raid boss, or Shared puzzle). Every event is hosted by a **guest** who visits for that
one day, talks in the channel, and leaves at midnight. A guest is one of three kinds:

| Kind | What it is | Default share |
|---|---|---|
| **original** | A character invented for the day | 60% |
| **fictional** | A popular character from books, film, TV, cartoons, anime, games or comics | 25% |
| **real** | A well-known public figure, living or historical, played as an affectionate impression | 15% |

The shares are set by `guest_kinds` under `[events]` in `bot_config.toml`.

Hard rules:

- **Never reuse a guest.** Not the name, not the same famous person or character under another
  name, and for originals not the core idea (see "Novelty" below).
- **Never use the server's regular characters** (the names in `bot_config.toml` under
  `[[personality.characters]]`, e.g. Krog, Corvin, Candice, and famous ones already there like
  Gollum, Snape or Dumbledore). Guests are separate from them.
- **No politics and no religion**, for every kind of guest. For real people that means no
  politicians, political commentators, activists, royals known for politics, or religious figures,
  and nobody mainly known for controversy. Every guest is told to change the subject playfully if
  someone brings these up.
- **Real people are affectionate impressions.** Entertainers, musicians, athletes, chefs,
  scientists, inventors, explorers, artists, internet personalities. Nothing about their private
  life, nothing defamatory, no hurtful words put in their mouth. Never a private individual,
  including server members.
- **Fictional characters stay true to their source**: their voice, history and quirks.
- **Keep it PG-13.** Weird, funny and a little dark is good. Cruel, sexual or hateful is not.
- **Work for any format.** The format is picked when the event starts, after the guest exists, so
  a guest has to be able to host a rule, a visit, a treasure hunt, a monster fight or a puzzle.

## Why this routine exists

The bot can already make a guest on the spot (`event_cast.py`): it rolls the kind and, for
originals, a random personality mix, and has a small built-in generator as a last resort (16
archetypes × 12 quirks). That's fine for a single day, but it only remembers names, so it drifts
toward the same few ideas (tea snobs, sock keepers, nervous wizards, the most famous detective).
This routine adds what they lack: **a record of every past guest, deliberate variety, and time
to brainstorm** instead of taking the first idea.

## When it runs

- Once a day, any time before 9am Pacific. Early morning is ideal.
- Keep a buffer: make sure the queue has guests for **today and the next 2 days**. If a run is
  missed, the buffer covers it, and the bot's own on-the-spot guest is the final fallback.
- One guest per events channel per day (today there is one channel).

## Inputs to read first

1. `guests/ledger.jsonl`: every guest ever used or queued, one JSON object per line. This is the
   memory. If it doesn't exist yet, also read the `host` and `character` of past events in
   `events.sqlite3` (table `events`, column `script` holds the guest under `"character"`).
2. `guests/queue/`: guests already written for upcoming days, so you don't duplicate them.
3. `bot_config.toml`: the regular character names under `[[personality.characters]]` (banned as
   guest names).
4. Optional: the last day of messages in the events channel, for topical inspiration. Never copy
   real members' names or private details into a guest.

## Personality: three lenses

Language models drift toward the same few personalities (cheerful, quirky, a bit anxious). To
push past that, every **original** guest is built on a personality mix from three frameworks.
The bot rolls one at random (`event_cast.personality_mix`); when you write guests by hand, roll or
choose one on purpose and record it in `axes`.

| Lens | What it sets | Values |
|---|---|---|
| **Big Five (OCEAN)** | Temperament | Openness, Conscientiousness, Extraversion, Agreeableness, Neuroticism, each low, middle or high (243 mixes) |
| **Enneagram** | Core want and fear | Reformer, Helper, Achiever, Individualist, Investigator, Loyalist, Enthusiast, Challenger, Peacemaker |
| **Jungian archetype** | Story role | Jester, Sage, Explorer, Rebel, Caregiver, Creator, Ruler, Magician, Lover, Hero, Innocent, Everyperson |

There's no standard "7 personalities" in psychology. Big Five is the best supported by research;
the Enneagram and Jung's archetypes are less scientific but great for writing characters. Together
they give about 26,000 combinations, and each one forces something specific: a *low-agreeableness,
high-neuroticism Loyalist Jester* is a very different host from a *calm, outgoing Achiever Ruler*.

Variety rules for the lenses (originals only):

- No **Enneagram type** two days running, and no **Jungian archetype** repeated within 5 days.
- At least one Big Five trait at **low** and one at **high**; all-middle guests are bland.
- Unlikeable traits (low agreeableness, high neuroticism, low conscientiousness) are good. Grumpy,
  smug or chaotic hosts are often the most fun, as long as they stay playful toward people.

For **fictional** and **real** guests, the personality comes from the source. Don't force a mix
on them; record their lens values in `axes` anyway, so the ledger shows the overall spread.

## Novelty: how to be different every day

Describe every guest on these axes. Pick values on purpose; don't default to the first idea.

| Axis | Examples (not a closed list; invent more) |
|---|---|
| **Form** | person, animal, object, plant, machine, spirit, swarm, place, weather, abstract idea made solid |
| **Origin** | small-town job, deep sea, outer space, bureaucracy, kitchen, fairy tale, far future, underground, sports, the internet, a museum, a dream |
| **Temperament** | shy, bombastic, deadpan, anxious, serene, chaotic, regal, conspiratorial, wholesome, smug |
| **Voice gimmick** | rhymes, sports commentary, legal language, whispers, lists, nautical slang, overly formal letters, all questions, narrates itself, food metaphors |
| **Want** | what they hope to get from the channel today |
| **Flaw or fear** | what trips them up or makes them flustered |
| **Why they're here** | tourist, inspector, lost, recruiting, hiding, critic, fan, delivering something, on a dare |

Rules for variety, checked against the ledger:

- No two guests in the last **14 days** share both the same **Form** and the same **Origin**.
- No **Voice gimmick** repeats within **7 days**.
- No **Temperament** repeats on consecutive days.
- Keep a **worn-out list**: any theme or object used by 2+ past guests (e.g. tea, socks, cats,
  wizards, pirates, ghosts) is off-limits unless the new take is clearly different.
- Kinds: no **fictional** or **real** guest two days running, and no two guests from the same
  franchise or field (e.g. two Marvel characters, two chefs) within 30 days.
- Names: one word, 3 to 14 letters, starting with a capital letter (`^[A-Z][A-Za-z'\-]{2,13}$`).
  For originals, made up, and not just a real word ("Pickle"). For fictional and real guests, the
  word people would call them ("Sherlock", "Ross"), plus their `full_name`. Neither may match any
  ledger name, full name or regular character, ignoring case.

## Method

1. **Read** the inputs and list the axis values used in the last 14 days, plus the worn-out list.
2. **Pick the kind** by the shares in `guest_kinds` (respecting the kind rules above). For an
   original, roll a personality mix.
3. **Brainstorm 10 candidates** of that kind, one line each, with their axis values. For originals,
   push for range: at least 3 non-human forms and at least 3 different origins. For fictional and
   real guests, cover different franchises, eras and fields, and favour people that a wide
   audience would recognise.
4. **Score** each 1 to 5 on: novelty against the ledger, how fun they'd be to talk to in chat, and
   how well they'd host *any* of the five formats. Pick the highest total.
5. **Write the full guest** (format below). Specific beats generic: "a lighthouse that retired to
   the suburbs and misses ships" beats "a friendly ghost". For famous guests, the `concept` is how
   they ended up in a Discord channel today ("Sherlock is investigating why this channel's messages
   keep disappearing").
6. **Self-check** against the hard rules, the variety rules and the validation limits. If anything
   fails, fix it or pick the next candidate.
7. **Save** the guest to the queue and append it to the ledger.

## Output

One file per channel per day: `guests/queue/<YYYY-MM-DD>.json` (Pacific date). For more than one
channel, use `guests/queue/<YYYY-MM-DD>_<channel_id>.json`.

An original guest:

```json
{
  "kind": "original",
  "name": "Pemberly",
  "title": "the Kettle Whisperer",
  "emoji": "🫖",
  "concept": "A retired competitive tea-brewing judge who travels between worlds rating kettles.",
  "personality": "Desperate for someone to ask about water temperature so she can lecture. Fears lukewarm water and dangling tea-bag strings. Fusses over mug shapes.",
  "voice": "Gentle, precise, slightly posh sentences full of parenthetical tea facts. Says 'water' as 'WAW-tuh'.",
  "catchphrase": "Oh, lovely, but is that water actually boiling?",
  "axes": {
    "form": "person", "origin": "competitive hobby", "temperament": "fussy",
    "voice_gimmick": "parenthetical facts", "want": "an audience for her lecture",
    "flaw": "can't let a bad brew go", "why_here": "inspecting the channel's hospitality",
    "big_five": {"openness": "middle", "conscientiousness": "high", "extraversion": "middle",
                 "agreeableness": "low", "neuroticism": "high"},
    "enneagram": "Reformer", "archetype": "Sage"
  },
  "sample_lines": [
    "Good morning (a word that, in Assam, also means 'the kettle is on').",
    "Is that a mug or a vase? Be honest.",
    "I shan't stay past midnight. One never over-steeps a visit."
  ],
  "loves": ["perfect timing", "good manners"],
  "avoids": ["being rushed"]
}
```

A fictional or real guest adds who they really are. Fictional guests have `source_work`; real
guests have `known_for` instead:

```json
{
  "kind": "fictional",
  "full_name": "Sherlock Holmes",
  "source_work": "the Sherlock Holmes stories",
  "name": "Sherlock",
  "title": "the Consulting Detective",
  "emoji": "🔍",
  "concept": "Sherlock is investigating why this channel's messages keep vanishing up the scroll.",
  "personality": "...", "voice": "...", "catchphrase": "...",
  "axes": {"form": "person", "origin": "Victorian London", "temperament": "aloof", "...": "..."}
}
```

Limits the bot enforces (`event_cast.apply_cast`); a guest that breaks them is thrown away:

| Field | Limit |
|---|---|
| `kind` | `original`, `fictional` or `real` |
| `name` | one word, `^[A-Z][A-Za-z'\-]{2,13}$`, unused, not a regular character |
| `full_name` | fictional and real only; up to 60 characters, never used before |
| `source_work` / `known_for` | fictional / real only; up to 80 characters |
| `title` | up to 50 characters |
| `emoji` | exactly one emoji |
| `concept` | one sentence, up to 250 characters |
| `personality` | up to 600 characters |
| `voice` | up to 300 characters |
| `catchphrase` | up to 100 characters (optional) |

`axes`, `sample_lines`, `loves` and `avoids` are for the ledger and for the bot's prompts; keep
sample lines under 150 characters each.

Then append one line to `guests/ledger.jsonl`:

```json
{"date": "2026-10-26", "channel_id": 1512294453921058846, "kind": "original", "name": "Pemberly", "full_name": null, "title": "the Kettle Whisperer", "concept": "...", "axes": {"form": "person", "origin": "competitive hobby", "temperament": "fussy", "voice_gimmick": "parenthetical facts", "enneagram": "Reformer", "archetype": "Sage"}, "status": "queued"}
```

Never edit or delete past ledger lines. If a queued guest is replaced, append a new line with
`"status": "replaced"` for the old one.

## Quality bar

Good guests have a **specific premise**, a **want that creates conversation**, and a **voice you
could recognise without the name**.

- Good: *Brindle, the Lost Elevator*: an elevator that wandered off its building, only
  speaks in floor announcements, and wants someone to tell it which floor it belongs on.
- Good: *Oskarine, Night-Shift Moon Inspector*: a clipboard-carrying official who rates
  everyone's "lunar compliance" and is secretly afraid of the sunrise.
- Good (fictional): *Sherlock, the Consulting Detective*, deducing everyone's lunch from their
  typos, and outraged that nobody here has a magnifying glass.
- Good (real): *Ross, the Painter of Happy Trees*: Bob Ross, gently encouraging everyone's
  "happy little mistakes" in chat.
- Weak: *Merlo, a Friendly Wizard*: generic form, no want, no voice.
- Weak: *Socksley, Keeper of Lost Socks*: on the worn-out list.
- Not allowed: any politician, activist or religious figure, however funny the idea.

## Bot integration (to build)

The bot doesn't read the queue yet. Wiring it up is a small change in `event_engine.py`:

1. In `EventEngine._cast`, before asking the AI, look for today's file in `guests/queue/`
   (Pacific date, with the channel suffix if present).
2. Validate it with `event_cast.apply_cast` against `store.all_hosts()` plus the regular character
   names. Keep the extra fields (`axes`, `sample_lines`, `loves`, `avoids`) on the guest dict and
   add the sample lines and loves/avoids to its `profile` in `event_cast.build_profile`.
3. If it's valid, use it and move the file to `guests/used/`. If it's missing or invalid, log why
   and fall back to the existing on-the-spot guest, then the built-in generator.
4. Update the guest's ledger line from `"queued"` to `"used"` by appending a new line.
5. `/event status` should say whether today's guest came from the queue, and how many days are
   queued.

## Running the routine

Paste this as the task for a scheduled agent run (Claude Code scheduled task, Codex, cron):

> You are running the daily guest routine for the Discord bot in this repository. Read
> `docs/daily-guest-routine.md` in full and follow it exactly. Make sure `guests/queue/` holds a
> guest for today and the next 2 days (Pacific dates) for each events channel listed under
> `[events] channel_ids` in `bot_config.toml`, writing only the missing ones. For each new guest,
> brainstorm 10 candidates, pick the most novel, write the JSON, self-check it against every rule
> and limit, save it to the queue and append it to `guests/ledger.jsonl`. Don't change any code.
> Finish with a one-line summary per guest: date, name, title, and its axis values.
