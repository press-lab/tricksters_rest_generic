"""Load trivia questions from CSV into the bot's question bank.

Usage:
    python scripts/import_trivia.py path/to/questions.csv [more.csv ...] [--source NAME] [--db PATH]

CSV columns (header row required, order doesn't matter):
    question     required
    answer       required  canonical answer shown when revealed
    category     required  e.g. History, Film & TV
    aliases      optional  other accepted answers, separated by |  (e.g. "JFK|Kennedy")
    subcategory  optional
    difficulty   optional  easy | medium | hard
    source       optional  where the question came from

Duplicate questions (same text ignoring case/punctuation) are skipped, so
re-running an import is safe. The bot does not need to be stopped.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from trivia_bank import TriviaBank  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv_files", nargs="+", type=Path)
    parser.add_argument("--source", default="", help="Source label for rows without a source column")
    parser.add_argument("--db", type=Path, default=ROOT / "trivia.sqlite3")
    args = parser.parse_args()

    bank = TriviaBank(args.db)
    for path in args.csv_files:
        report = bank.import_csv(path, default_source=args.source or path.stem)
        print(f"{path.name}: {report.inserted} added, {report.duplicates} duplicates, {report.invalid} invalid rows")

    print(f"\nBank now has {bank.question_count()} questions:")
    for category, count in bank.categories():
        print(f"  {category}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
