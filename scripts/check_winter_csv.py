"""Checks the winter trivia CSVs in trivia_data/ before they go live.

Usage: python scripts/check_winter_csv.py [path ...]   (default: trivia_data/winter_*.csv)

Reports rows with the wrong column count, missing fields, odd difficulty values, long answers,
answers repeated inside the question, duplicate questions (ignoring case and punctuation) and
a count per subcategory and difficulty. Exits 1 if anything is wrong.
"""
from __future__ import annotations

import csv
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HEADER = ["question", "answer", "aliases", "category", "subcategory", "difficulty"]


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def main(paths: list[Path]) -> int:
    problems: list[str] = []
    seen: dict[str, str] = {}
    subs, diffs, total = Counter(), Counter(), 0
    for path in paths:
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        if rows[0] != HEADER:
            problems.append(f"{path.name}: header is {rows[0]}")
        for n, row in enumerate(rows[1:], 2):
            where = f"{path.name}:{n}"
            if len(row) != 6:
                problems.append(f"{where}: {len(row)} columns: {row[:2]}")
                continue
            q, a, aliases, cat, sub, diff = [c.strip() for c in row]
            if not (q and a and cat and sub):
                problems.append(f"{where}: blank field")
            if cat != "Winter & Holidays":
                problems.append(f"{where}: category {cat!r}")
            if diff not in ("easy", "medium", "hard"):
                problems.append(f"{where}: difficulty {diff!r}")
            if len(a.split()) > 6:
                problems.append(f"{where}: long answer {a!r}")
            if not q.rstrip("'\"").endswith(("?", ".")):
                problems.append(f"{where}: question doesn't end in ? or .: {q[:50]!r}")
            if len(norm(a)) > 3 and norm(a) in norm(q):
                problems.append(f"{where}: answer {a!r} appears in the question")
            if re.search(r"hmm|,skip|\?\?|TODO", q + a, re.I):
                problems.append(f"{where}: leftover drafting text: {q[:50]!r}")
            key = norm(q)
            if key in seen:
                problems.append(f"{where}: duplicate of {seen[key]}")
            seen[key] = where
            total += 1
            subs[sub] += 1
            diffs[diff] += 1
    for line in problems:
        print(line)
    print(f"\n{total} questions, {len(problems)} problem(s)")
    for sub, count in sorted(subs.items()):
        print(f"  {count:4d}  {sub}")
    print("  difficulty:", dict(diffs))
    return 1 if problems else 0


if __name__ == "__main__":
    args = [Path(a) for a in sys.argv[1:]] or sorted((ROOT / "trivia_data").glob("winter_*.csv"))
    sys.exit(main(args))
