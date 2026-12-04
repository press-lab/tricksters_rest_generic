"""Trivia question bank and round history (SQLite).

Every finished round is recorded with who won, which question, its category and
difficulty, and how many hints were used. A future points system can score from
this table (including retroactively) without changing the game loop.
"""
from __future__ import annotations

import csv
import random
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path

from trivia_grading import normalize
import trivia_topics

DIFFICULTIES = ("easy", "medium", "hard")
WINTER_CATEGORY = "Winter & Holidays"
DORMANT = 2  # `active` value for parked questions: hidden from every normal query (those ask for active = 1)
RECYCLE_GUARD = 20  # recycled questions must not be among the last 20 asked
REQUIRED_COLUMNS = ("question", "answer", "category")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY,
    question TEXT NOT NULL,
    question_key TEXT NOT NULL UNIQUE,
    answer TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    subcategory TEXT NOT NULL DEFAULT '',
    difficulty TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_questions_category ON questions(category);

CREATE TABLE IF NOT EXISTS rounds (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    question_id INTEGER NOT NULL REFERENCES questions(id),
    started_by_id INTEGER,
    started_by_name TEXT,
    started_at REAL NOT NULL,
    hints_used INTEGER NOT NULL DEFAULT 0,
    ended_at REAL,
    outcome TEXT,              -- correct | revealed | replaced
    winner_id INTEGER,
    winner_name TEXT,
    winning_text TEXT
);
CREATE INDEX IF NOT EXISTS idx_rounds_channel ON rounds(channel_id, ended_at);

CREATE TABLE IF NOT EXISTS question_topics (
    question_id INTEGER NOT NULL REFERENCES questions(id),
    topic TEXT NOT NULL,
    PRIMARY KEY (question_id, topic)
);
CREATE INDEX IF NOT EXISTS idx_question_topics_topic ON question_topics(topic);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- Every graded guess. Used for appeals now, and available to a future points system.
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY,
    round_id INTEGER NOT NULL REFERENCES rounds(id),
    user_id INTEGER,
    user_name TEXT,
    text TEXT NOT NULL,
    correct INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_round ON attempts(round_id, user_id);

-- Questions players reported as wrong or unfair. Flagged questions leave the rotation.
CREATE TABLE IF NOT EXISTS question_flags (
    id INTEGER PRIMARY KEY,
    question_id INTEGER NOT NULL REFERENCES questions(id),
    user_id INTEGER,
    user_name TEXT,
    reason TEXT,
    created_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class Question:
    id: int
    question: str
    answer: str
    aliases: tuple[str, ...]
    category: str
    subcategory: str
    difficulty: str

    @property
    def accepted(self) -> list[str]:
        return [self.answer, *self.aliases]


@dataclass(frozen=True)
class Round:
    id: int
    channel_id: int
    question: Question
    hints_used: int
    started_at: float
    started_by_id: int | None = None


@dataclass(frozen=True)
class RoundResult:
    round_id: int
    channel_id: int
    question: Question
    outcome: str
    winner_id: int | None
    winner_name: str | None
    winning_text: str | None
    hints_used: int
    started_at: float
    ended_at: float


@dataclass(frozen=True)
class Selection:
    """What a player asked for, resolved against the bank."""
    kind: str      # category | topic | search
    label: str     # shown to players, e.g. "Harry Potter"
    clause: str    # SQL filter on alias q
    params: tuple


@dataclass
class ImportReport:
    inserted: int = 0
    duplicates: int = 0
    invalid: int = 0


class TriviaBank:
    def __init__(self, db_path: Path | str, no_repeat_window: int = 500):
        self.db_path = str(db_path)
        # Channels that get only winter questions (the December dry run). Everywhere else, winter
        # questions are parked (active = DORMANT) so they never show up.
        self.winter_channels: frozenset[int] = frozenset()
        # Returns True while every channel should be winter-only (December, when switched on).
        self.winter_everywhere = lambda: False
        # A question can't come back until this many other questions have been asked (any channel).
        self.no_repeat_window = no_repeat_window
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
        self.ensure_topics()

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    # ---------------------------------------------------------------- topics
    def ensure_topics(self) -> None:
        """Re-tag every question when the topic list changes (or on first run)."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'topics_version'").fetchone()
            if row and row[0] == trivia_topics.TOPICS_VERSION:
                return
            conn.execute("DELETE FROM question_topics")
            rows = conn.execute("SELECT id, question, answer, subcategory FROM questions").fetchall()
            conn.executemany(
                "INSERT OR IGNORE INTO question_topics (question_id, topic) VALUES (?, ?)",
                [(r["id"], t) for r in rows for t in trivia_topics.tag(r["question"], r["answer"], r["subcategory"])],
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('topics_version', ?)",
                (trivia_topics.TOPICS_VERSION,),
            )

    def topics(self, category: str | None = None, min_count: int = 3, named_only: bool = False) -> list[tuple[str, int]]:
        """Topic tags with question counts. named_only skips plain subcategories like "Movies"."""
        sql = (
            "SELECT t.topic, COUNT(*) AS n FROM question_topics t JOIN questions q ON q.id = t.question_id "
            "WHERE q.active = 1 " + ("AND q.category = ? " if category else "") +
            "GROUP BY t.topic HAVING n >= ? ORDER BY n DESC, t.topic"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (*([category] if category else []), min_count)).fetchall()
        return [(r["topic"], r["n"]) for r in rows if not named_only or r["topic"] in trivia_topics.TOPICS]

    def resolve(self, wanted: str) -> Selection | None:
        """Turn "history", "Harry Potter", "DBZ" or "Avatar the last airbender" into a question filter."""
        wanted = (wanted or "").strip()
        wanted_n = normalize(wanted)
        if not wanted_n:
            return None
        categories = {normalize(c): c for c, _ in self.categories()}
        if wanted_n in categories:
            return self._category(categories[wanted_n])
        alias = trivia_topics.CATEGORY_ALIASES.get(wanted_n)
        if alias and normalize(alias) in categories:
            return self._category(categories[normalize(alias)])
        topic = trivia_topics.find_topic(wanted)
        if topic == trivia_topics.RECENT_TOPIC:
            # "recent movies" -> the 2020s Movies subcategory, not all recent questions.
            for word in wanted_n.split():
                sub = self._recent_subcategory(word)
                if sub:
                    return Selection("topic", sub, "q.subcategory = ?", (sub,))
        if topic and self._count("q.id IN (SELECT question_id FROM question_topics WHERE topic = ?)", (topic,)):
            return Selection("topic", topic, "q.id IN (SELECT question_id FROM question_topics WHERE topic = ?)", (topic,))
        category = self.match_category(wanted)
        if category:
            return self._category(category)
        # Free-text search, dropping trailing words: "dragon ball z" -> "dragon ball".
        words = [w for w in wanted_n.split() if w not in {"the", "a", "an", "some", "about", "questions", "question"}]
        min_words = min(2, len(words))  # "dragon ball z" -> "dragon ball", but never down to just "avatar"
        while len(words) >= min_words and words and len(" ".join(words)) >= 4:
            phrase = " ".join(words)
            clause = "(LOWER(q.question) LIKE ? OR LOWER(q.answer) LIKE ? OR LOWER(q.subcategory) LIKE ?)"
            params = (f"%{phrase}%",) * 3
            if self._count(clause, params):
                return Selection("search", phrase.title(), clause, params)
            words = words[:-1]
        return None

    def stats(self, selection: Selection | None, group_by: str = "difficulty") -> list[tuple[str, int]]:
        where = "q.active = 1" + (f" AND {selection.clause}" if selection else "")
        params = selection.params if selection else ()
        if group_by == "topic":
            sql = (f"SELECT t.topic AS k, COUNT(*) AS n FROM questions q JOIN question_topics t ON t.question_id = q.id "
                   f"WHERE {where} GROUP BY t.topic ORDER BY n DESC, k")
        else:
            column = "q.category" if group_by == "category" else "q.difficulty"
            sql = f"SELECT {column} AS k, COUNT(*) AS n FROM questions q WHERE {where} GROUP BY k ORDER BY n DESC, k"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        order = {"easy": 0, "medium": 1, "hard": 2}
        result = [(r["k"] or "unrated", r["n"]) for r in rows]
        if group_by == "difficulty":
            result.sort(key=lambda kv: order.get(kv[0], 3))
        return result

    def list_questions(self, selection: Selection | None, offset: int = 0, limit: int = 15,
                       include_inactive: bool = False) -> tuple[list[Question], int]:
        where = ("1 = 1" if include_inactive else "q.active = 1") + (f" AND {selection.clause}" if selection else "")
        params = selection.params if selection else ()
        with self._connect() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM questions q WHERE {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT q.* FROM questions q WHERE {where} ORDER BY q.category, q.id LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [_question(r) for r in rows], total

    def flagged(self, limit: int = 25) -> list[tuple[Question, str, str, float]]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT q.*, f.user_name AS flagged_by, f.reason AS flag_reason, f.created_at AS flagged_at
                   FROM question_flags f JOIN questions q ON q.id = f.question_id
                   WHERE q.active = 0 ORDER BY f.created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [(_question(r), r["flagged_by"] or "?", r["flag_reason"] or "", r["flagged_at"]) for r in rows]

    def restore_question(self, question_id: int) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute(
                "UPDATE questions SET active = CASE WHEN category = ? THEN ? ELSE 1 END WHERE id = ?",
                (WINTER_CATEGORY, DORMANT, question_id),
            ).rowcount > 0

    # ---------------------------------------------------------------- winter (December dry run)
    def is_winter_channel(self, channel_id: int | None) -> bool:
        """Winter-only trivia here: a test channel, or any channel while December is live."""
        return channel_id in self.winter_channels or self.winter_everywhere()

    def park_winter(self) -> int:
        """Hide every winter question from normal play (only winter channels can draw them)."""
        with self._lock, self._connect() as conn:
            return conn.execute(
                "UPDATE questions SET active = ? WHERE category = ? AND active = 1", (DORMANT, WINTER_CATEGORY)
            ).rowcount

    def winter_count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM questions WHERE active = ?", (DORMANT,)).fetchone()[0]

    def _recent_subcategory(self, word: str) -> str | None:
        prefix = trivia_topics.RECENT_SUBCATEGORY_PREFIX
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT subcategory FROM questions WHERE subcategory LIKE ?", (f"{prefix}%",)
            ).fetchall()
        singular = word.rstrip("s")
        for r in rows:
            sub_words = normalize(r["subcategory"]).split()[1:]
            if any(w.rstrip("s") == singular for w in sub_words):
                return r["subcategory"]
        return None

    def _category(self, category: str) -> Selection:
        return Selection("category", category, "q.category = ?", (category,))

    def _count(self, clause: str, params: tuple) -> int:
        with self._connect() as conn:
            return conn.execute(f"SELECT COUNT(*) FROM questions q WHERE q.active = 1 AND {clause}", params).fetchone()[0]

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    # ------------------------------------------------------------------ bank
    def question_count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM questions WHERE active = 1").fetchone()[0]

    def import_csv(self, path: Path | str, default_source: str = "") -> ImportReport:
        report = ImportReport()
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            headers = {h.strip().lower() for h in (reader.fieldnames or [])}
            missing = [c for c in REQUIRED_COLUMNS if c not in headers]
            if missing:
                raise ValueError(f"CSV is missing required column(s): {', '.join(missing)}")
            rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in row.items()} for row in reader]

        now = time.time()
        with self._lock, self._connect() as conn:
            for row in rows:
                question, answer, category = row.get("question", ""), row.get("answer", ""), row.get("category", "")
                if not (question and answer and category):
                    report.invalid += 1
                    continue
                difficulty = row.get("difficulty", "").lower()
                if difficulty not in DIFFICULTIES:
                    difficulty = ""
                aliases = "|".join(a.strip() for a in row.get("aliases", "").split("|") if a.strip())
                subcategory = row.get("subcategory", "")
                cur = conn.execute(
                    """INSERT OR IGNORE INTO questions
                       (question, question_key, answer, aliases, category, subcategory, difficulty, source, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        question, normalize(question), answer, aliases, category,
                        subcategory, difficulty,
                        row.get("source", "") or default_source, now,
                    ),
                )
                if cur.rowcount:
                    report.inserted += 1
                    conn.executemany(
                        "INSERT OR IGNORE INTO question_topics (question_id, topic) VALUES (?, ?)",
                        [(cur.lastrowid, t) for t in trivia_topics.tag(question, answer, subcategory)],
                    )
                else:
                    report.duplicates += 1
        return report

    def categories(self) -> list[tuple[str, int]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS n FROM questions WHERE active = 1 "
                "GROUP BY category ORDER BY n DESC, category"
            ).fetchall()
        return [(r["category"], r["n"]) for r in rows]

    def match_category(self, wanted: str) -> str | None:
        """Map loose user wording ('movies', 'science stuff') onto a real category."""
        wanted_n = normalize(wanted)
        if not wanted_n:
            return None
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT category, subcategory FROM questions WHERE active = 1"
            ).fetchall()
        names: dict[str, str] = {}
        for r in rows:
            names.setdefault(normalize(r["category"]), r["category"])
            if r["subcategory"]:
                names.setdefault(normalize(r["subcategory"]), r["category"])
        if wanted_n in names:
            return names[wanted_n]
        for key, category in names.items():
            if wanted_n in key or key in wanted_n:
                return category
        wanted_words = set(wanted_n.split())
        for key, category in names.items():
            if wanted_words & {w for w in key.split() if len(w) > 3}:
                return category
        close = get_close_matches(wanted_n, list(names), n=1, cutoff=0.7)
        return names[close[0]] if close else None

    def pick_question(
        self,
        channel_id: int,
        category: str | None = None,
        difficulty: str | None = None,
        selection: Selection | None = None,
    ) -> Question | None:
        """
        Random question not among the last `no_repeat_window` asked; least-recently asked if all are.
        Random picks (no subject) also avoid the previous question's category and topics, so the
        channel doesn't get two restaurant questions in a row.
        """
        if self.is_winter_channel(channel_id):
            return self._pick_winter(channel_id, difficulty)
        where, params = ["q.active = 1"], []
        if category:
            where.append("q.category = ?")
            params.append(category)
        if selection is not None:
            where.append(selection.clause)
            params.extend(selection.params)
        if difficulty in DIFFICULTIES:
            where.append("q.difficulty = ?")
            params.append(difficulty)

        if category is None and selection is None:
            avoid = self._variety_clause(channel_id)
            if avoid is not None:
                q = self._pick(where + [avoid[0]], params + avoid[1])
                if q is not None:
                    return q
        return self._pick(where, params)

    def _pick_winter(self, channel_id: int, difficulty: str | None) -> Question | None:
        """A winter question, whatever was asked for. Avoids the previous question's subtopic."""
        where, params = ["q.active = ?"], [DORMANT]
        if difficulty in DIFFICULTIES:
            where.append("q.difficulty = ?")
            params.append(difficulty)
        last = self.last_round(channel_id)
        if last is not None and last[0].question.subcategory:
            q = self._pick(where + ["q.subcategory != ?"], params + [last[0].question.subcategory])
            if q is not None:
                return q
        return self._pick(where, params)

    def _variety_clause(self, channel_id: int) -> tuple[str, list] | None:
        last = self.last_round(channel_id)
        if last is None:
            return None
        q = last[0].question
        with self._connect() as conn:
            topics = [r[0] for r in conn.execute(
                "SELECT topic FROM question_topics WHERE question_id = ?", (q.id,)).fetchall()
                if r[0] in trivia_topics.TOPICS]
        clause = "q.category != ?"
        params: list = [q.category]
        if topics:
            marks = ", ".join("?" for _ in topics)
            clause += f" AND q.id NOT IN (SELECT question_id FROM question_topics WHERE topic IN ({marks}))"
            params += topics
        return clause, params

    def _pick(self, where: list[str], params: list) -> Question | None:
        clause = " AND ".join(where)
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT q.* FROM questions q WHERE {clause}
                    AND q.id NOT IN (
                        SELECT question_id FROM rounds ORDER BY started_at DESC, id DESC LIMIT ?
                    )
                    ORDER BY RANDOM() LIMIT 1""",
                (*params, self.no_repeat_window),
            ).fetchone()
            if row is None:
                # Everything matching was asked recently: reuse the ones asked longest ago, but never
                # one from the last few rounds (a 1-question topic shouldn't repeat back to back).
                rows = conn.execute(
                    f"""SELECT q.*, MAX(r.started_at) AS last_asked FROM questions q
                        JOIN rounds r ON r.question_id = q.id
                        WHERE {clause} AND q.id NOT IN (
                            SELECT question_id FROM rounds ORDER BY started_at DESC, id DESC LIMIT ?
                        )
                        GROUP BY q.id ORDER BY last_asked LIMIT 10""",
                    (*params, RECYCLE_GUARD),
                ).fetchall()
                row = random.choice(rows) if rows else None
        return _question(row) if row else None

    # ---------------------------------------------------------------- rounds
    def active_round(self, channel_id: int) -> Round | None:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT r.id AS round_id, r.channel_id, r.hints_used, r.started_at, r.started_by_id, q.*
                   FROM rounds r JOIN questions q ON q.id = r.question_id
                   WHERE r.channel_id = ? AND r.ended_at IS NULL
                   ORDER BY r.started_at DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
        if row is None:
            return None
        return Round(
            id=row["round_id"],
            channel_id=row["channel_id"],
            question=_question(row),
            hints_used=row["hints_used"],
            started_at=row["started_at"],
            started_by_id=row["started_by_id"],
        )

    def recently_closed(self, channel_id: int, within_seconds: float) -> list[Round]:
        """Rounds skipped or revealed moments ago with no winner: late answers to them still count."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT r.id AS round_id, r.channel_id, r.hints_used, r.started_at, r.started_by_id, q.*
                   FROM rounds r JOIN questions q ON q.id = r.question_id
                   WHERE r.channel_id = ? AND r.outcome IN ('replaced', 'revealed') AND r.ended_at >= ?
                   ORDER BY r.ended_at DESC""",
                (channel_id, time.time() - within_seconds),
            ).fetchall()
        return [Round(id=r["round_id"], channel_id=r["channel_id"], question=_question(r),
                      hints_used=r["hints_used"], started_at=r["started_at"], started_by_id=r["started_by_id"])
                for r in rows]

    def start_round(self, channel_id: int, question: Question, started_by_id=None, started_by_name=None) -> Round:
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO rounds (channel_id, question_id, started_by_id, started_by_name, started_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (channel_id, question.id, started_by_id, started_by_name, now),
            )
            round_id = cur.lastrowid
        return Round(id=round_id, channel_id=channel_id, question=question, hints_used=0, started_at=now,
                     started_by_id=started_by_id)

    def last_round_ended_at(self, channel_id: int) -> float | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(ended_at) FROM rounds WHERE channel_id = ? AND ended_at IS NOT NULL",
                (channel_id,),
            ).fetchone()
        return row[0] if row else None

    def record_attempt(self, round_id: int, user_id, user_name, text: str, correct: bool) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO attempts (round_id, user_id, user_name, text, correct, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (round_id, user_id, user_name, text, int(correct), time.time()),
            )

    def last_round(self, channel_id: int) -> tuple[Round, str | None] | None:
        """Most recent round in the channel (live or finished) and how it ended."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT r.id AS round_id, r.channel_id, r.hints_used, r.started_at, r.outcome, q.*
                   FROM rounds r JOIN questions q ON q.id = r.question_id
                   WHERE r.channel_id = ? ORDER BY r.started_at DESC, r.id DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
        if row is None:
            return None
        rnd = Round(id=row["round_id"], channel_id=row["channel_id"], question=_question(row),
                    hints_used=row["hints_used"], started_at=row["started_at"])
        return rnd, row["outcome"]

    def wrong_attempts(self, round_id: int, user_id) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM attempts WHERE round_id = ? AND user_id IS ? AND correct = 0",
                (round_id, user_id),
            ).fetchone()[0]

    def last_wrong_attempt(self, round_id: int, user_id) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT text FROM attempts WHERE round_id = ? AND user_id IS ? AND correct = 0 "
                "ORDER BY created_at DESC LIMIT 1",
                (round_id, user_id),
            ).fetchone()
        return row[0] if row else None

    def overturn(self, rnd: Round, winner_id, winner_name, winning_text: str) -> RoundResult | None:
        """Award a finished round after a successful appeal. Never overrides an existing winner."""
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """UPDATE rounds SET outcome = 'correct', winner_id = ?, winner_name = ?, winning_text = ?,
                          ended_at = COALESCE(ended_at, ?)
                   WHERE id = ? AND (outcome IS NULL OR outcome IN ('revealed', 'replaced'))""",
                (winner_id, winner_name, winning_text, now, rnd.id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT hints_used, ended_at FROM rounds WHERE id = ?", (rnd.id,)).fetchone()
        return RoundResult(
            round_id=rnd.id, channel_id=rnd.channel_id, question=rnd.question, outcome="correct",
            winner_id=winner_id, winner_name=winner_name, winning_text=winning_text,
            hints_used=row[0], started_at=rnd.started_at, ended_at=row[1],
        )

    def flag_question(self, question_id: int, user_id, user_name, reason: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO question_flags (question_id, user_id, user_name, reason, created_at) VALUES (?, ?, ?, ?, ?)",
                (question_id, user_id, user_name, reason, time.time()),
            )
            conn.execute("UPDATE questions SET active = 0 WHERE id = ?", (question_id,))

    def add_hint(self, round_id: int) -> int:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE rounds SET hints_used = hints_used + 1 WHERE id = ?", (round_id,))
            return conn.execute("SELECT hints_used FROM rounds WHERE id = ?", (round_id,)).fetchone()[0]

    def end_round(
        self,
        rnd: Round,
        outcome: str,
        winner_id: int | None = None,
        winner_name: str | None = None,
        winning_text: str | None = None,
    ) -> RoundResult | None:
        """Close a round. Returns None if someone else already closed it (first answer wins)."""
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """UPDATE rounds SET ended_at = ?, outcome = ?, winner_id = ?, winner_name = ?, winning_text = ?
                   WHERE id = ? AND ended_at IS NULL""",
                (now, outcome, winner_id, winner_name, winning_text, rnd.id),
            )
            if cur.rowcount == 0:
                return None
            hints = conn.execute("SELECT hints_used FROM rounds WHERE id = ?", (rnd.id,)).fetchone()[0]
        return RoundResult(
            round_id=rnd.id,
            channel_id=rnd.channel_id,
            question=rnd.question,
            outcome=outcome,
            winner_id=winner_id,
            winner_name=winner_name,
            winning_text=winning_text,
            hints_used=hints,
            started_at=rnd.started_at,
            ended_at=now,
        )


def _question(row: sqlite3.Row) -> Question:
    return Question(
        id=row["id"],
        question=row["question"],
        answer=row["answer"],
        aliases=tuple(a for a in row["aliases"].split("|") if a),
        category=row["category"],
        subcategory=row["subcategory"],
        difficulty=row["difficulty"],
    )
