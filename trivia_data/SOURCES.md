# Trivia question sources

`trivia_5000.csv` combines two open datasets, filtered for free-text answering
(no multiple-choice-only or true/false questions, no "which of these...", no
time-sensitive wording, short crisp answers) and balanced across categories.

| Source | Rows | License |
|---|---|---|
| [Open Trivia DB](https://opentdb.com/), via the [OTDB-Source](https://github.com/QuartzWarrior/OTDB-Source) GitHub mirror | ~2,740 | CC BY-SA 4.0 |
| [OpenTriviaQA](https://github.com/uberspot/OpenTriviaQA) | ~2,260 | CC BY-SA 4.0 |

The `source` column on each row says which dataset it came from. OpenTriviaQA rows are
rougher (some obscure questions, some typos, apostrophes missing); drop them by source if
they cause trouble.

Both datasets are CC BY-SA 4.0: if you share this file publicly, credit the sources above
and share it under the same license.
