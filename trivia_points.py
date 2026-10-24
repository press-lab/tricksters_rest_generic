"""Trivia points, streaks, and leaderboards.

Scores are derived from the `rounds` table: every round with outcome 'correct' is worth points.
That makes the whole history rebuildable, so changing the rules (or a first run) just
recomputes everything from day one.

Rules (see SCORING below):
  * correct answer: 10
  * each hint used before the win: -3 (never below 4)
  * steal: winning a question someone else asked for: +3
  * streak: consecutive wins with nobody else winning in between: +2 per extra win, max +6
  * streak breaker: ending someone's streak of 3+: +3
Reveals and skips don't break streaks; only someone else winning does.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass

from trivia_bank import RoundResult, TriviaBank

SCORING = {
    "base": 10,
    "hint_penalty": 3,
    "floor": 4,
    "steal_bonus": 3,
    "streak_step": 2,
    "streak_cap": 6,
    "breaker_bonus": 3,
    "breaker_min_streak": 3,
}
SCORING_VERSION = hashlib.sha1(json.dumps(SCORING, sort_keys=True).encode()).hexdigest()[:12]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scores (
    round_id INTEGER PRIMARY KEY REFERENCES rounds(id),
    channel_id INTEGER,
    user_id INTEGER,
    user_name TEXT,
    points INTEGER NOT NULL,
    base INTEGER NOT NULL,
    hint_penalty INTEGER NOT NULL,
    steal_bonus INTEGER NOT NULL,
    streak_bonus INTEGER NOT NULL,
    breaker_bonus INTEGER NOT NULL,
    streak_len INTEGER NOT NULL,
    awarded_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scores_user ON scores(user_id, awarded_at);
CREATE INDEX IF NOT EXISTS idx_scores_time ON scores(awarded_at);
"""


@dataclass(frozen=True)
class Award:
    round_id: int
    user_id: int | None
    user_name: str | None
    points: int
    hint_penalty: int
    steal_bonus: int
    streak_bonus: int
    breaker_bonus: int
    streak_len: int

    def line(self) -> str:
        parts = []
        if self.hint_penalty:
            parts.append(f"hints -{self.hint_penalty}")
        if self.steal_bonus:
            parts.append(f"steal +{self.steal_bonus}")
        if self.streak_bonus:
            parts.append(f"streak x{self.streak_len} +{self.streak_bonus}")
        if self.breaker_bonus:
            parts.append(f"streak breaker +{self.breaker_bonus}")
        detail = f" ({', '.join(parts)})" if parts else ""
        return f"`+{self.points} pts{detail}`"


def score_round(
    winner_id,
    started_by_id,
    hints_used: int,
    previous_winner_id,
    previous_streak: int,
    rules: dict = SCORING,
) -> tuple[int, int, int, int, int, int]:
    """Pure scoring. Returns (points, hint_penalty, steal, streak_bonus, breaker, streak_len)."""
    base = rules["base"]
    hint_penalty = min(hints_used * rules["hint_penalty"], max(0, base - rules["floor"]))
    steal = rules["steal_bonus"] if started_by_id is not None and started_by_id != winner_id else 0
    same_winner = previous_winner_id is not None and previous_winner_id == winner_id
    streak_len = previous_streak + 1 if same_winner else 1
    streak_bonus = min(rules["streak_step"] * (streak_len - 1), rules["streak_cap"])
    breaker = (
        rules["breaker_bonus"]
        if not same_winner and previous_winner_id is not None and previous_streak >= rules["breaker_min_streak"]
        else 0
    )
    points = base - hint_penalty + steal + streak_bonus + breaker
    return points, hint_penalty, steal, streak_bonus, breaker, streak_len


class Points:
    def __init__(self, bank: TriviaBank, week_reset_utc_offset_hours: float = 0.0):
        self.bank = bank
        self.offset = week_reset_utc_offset_hours
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
        if self.bank.get_meta("scoring_version") != SCORING_VERSION:
            self.rebuild()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.bank.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    # ------------------------------------------------------------ awarding
    def _last_award(self, conn, before: float) -> tuple[int | None, int]:
        row = conn.execute(
            "SELECT user_id, streak_len FROM scores WHERE awarded_at <= ? ORDER BY awarded_at DESC, round_id DESC LIMIT 1",
            (before,),
        ).fetchone()
        return (row["user_id"], row["streak_len"]) if row else (None, 0)

    def _insert(self, conn, round_id, channel_id, user_id, user_name, started_by_id, hints_used, at) -> Award:
        prev_id, prev_streak = self._last_award(conn, at)
        points, hint_pen, steal, streak_bonus, breaker, streak_len = score_round(
            user_id, started_by_id, hints_used, prev_id, prev_streak,
        )
        conn.execute(
            """INSERT OR REPLACE INTO scores (round_id, channel_id, user_id, user_name, points, base, hint_penalty,
               steal_bonus, streak_bonus, breaker_bonus, streak_len, awarded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (round_id, channel_id, user_id, user_name, points, SCORING["base"], hint_pen, steal,
             streak_bonus, breaker, streak_len, at),
        )
        return Award(round_id, user_id, user_name, points, hint_pen, steal, streak_bonus, breaker, streak_len)

    def award(self, result: RoundResult) -> Award | None:
        """Round-end listener: score a win the moment it happens."""
        if result.outcome != "correct" or result.winner_id is None:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT started_by_id FROM rounds WHERE id = ?", (result.round_id,)).fetchone()
            started_by = row["started_by_id"] if row else None
            return self._insert(conn, result.round_id, result.channel_id, result.winner_id, result.winner_name,
                                started_by, result.hints_used, time.time())

    def award_for(self, round_id: int) -> Award | None:
        with self._connect() as conn:
            r = conn.execute("SELECT * FROM scores WHERE round_id = ?", (round_id,)).fetchone()
        if r is None:
            return None
        return Award(r["round_id"], r["user_id"], r["user_name"], r["points"], r["hint_penalty"],
                     r["steal_bonus"], r["streak_bonus"], r["breaker_bonus"], r["streak_len"])

    def rebuild(self) -> int:
        """Recompute every score from round history (first run, or after the rules change)."""
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM scores")
            rounds = conn.execute(
                """SELECT id, channel_id, winner_id, winner_name, started_by_id, hints_used, ended_at
                   FROM rounds WHERE outcome = 'correct' AND winner_id IS NOT NULL
                   ORDER BY ended_at, id"""
            ).fetchall()
            for r in rounds:
                self._insert(conn, r["id"], r["channel_id"], r["winner_id"], r["winner_name"],
                             r["started_by_id"], r["hints_used"], r["ended_at"])
        self.bank.set_meta("scoring_version", SCORING_VERSION)
        return len(rounds)

    # ---------------------------------------------------------- leaderboards
    def week_start(self, now: float | None = None) -> float:
        """Most recent Monday 00:00 in the configured offset from UTC."""
        now = time.time() if now is None else now
        local = now + self.offset * 3600
        days_since_monday = (int(local // 86400) + 3) % 7  # 1970-01-01 was a Thursday
        local_midnight = local - (local % 86400)
        return local_midnight - days_since_monday * 86400 - self.offset * 3600

    def leaderboard(self, period: str = "week", limit: int = 10) -> list[tuple[str, int, int]]:
        since = self.week_start() if period == "week" else 0
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT user_id, SUM(points) AS pts, COUNT(*) AS wins,
                          (SELECT user_name FROM scores s2 WHERE s2.user_id = s.user_id
                           ORDER BY awarded_at DESC LIMIT 1) AS name
                   FROM scores s WHERE awarded_at >= ? GROUP BY user_id
                   ORDER BY pts DESC, wins DESC LIMIT ?""",
                (since, limit),
            ).fetchall()
        return [(r["name"] or "?", r["pts"], r["wins"]) for r in rows]

    def player(self, user_id) -> dict:
        week = self.week_start()
        with self._connect() as conn:
            def total(since):
                r = conn.execute(
                    "SELECT COALESCE(SUM(points), 0), COUNT(*) FROM scores WHERE user_id = ? AND awarded_at >= ?",
                    (user_id, since),
                ).fetchone()
                return r[0], r[1]

            def rank(since):
                mine = total(since)[0]
                if not mine:
                    return None
                above = conn.execute(
                    """SELECT COUNT(*) FROM (SELECT user_id, SUM(points) AS pts FROM scores
                       WHERE awarded_at >= ? GROUP BY user_id) WHERE pts > ?""",
                    (since, mine),
                ).fetchone()[0]
                return above + 1

            week_pts, week_wins = total(week)
            all_pts, all_wins = total(0)
            best = conn.execute("SELECT COALESCE(MAX(streak_len), 0) FROM scores WHERE user_id = ?",
                                (user_id,)).fetchone()[0]
            steals = conn.execute("SELECT COUNT(*) FROM scores WHERE user_id = ? AND steal_bonus > 0",
                                  (user_id,)).fetchone()[0]
            last = conn.execute("SELECT user_id, streak_len FROM scores ORDER BY awarded_at DESC, round_id DESC LIMIT 1"
                                ).fetchone()
            return {
                "week_points": week_pts, "week_wins": week_wins, "week_rank": rank(week),
                "all_points": all_pts, "all_wins": all_wins, "all_rank": rank(0),
                "best_streak": best, "steals": steals,
                "current_streak": last["streak_len"] if last and last["user_id"] == user_id else 0,
            }


def format_leaderboard(rows: list[tuple[str, int, int]], period: str) -> str:
    title = "This week's leaderboard" if period == "week" else "All-time leaderboard"
    if not rows:
        return f"🏆 **{title}**\nNo points yet. Somebody get on the board!"
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [f"🏆 **{title}**"]
    for i, (name, pts, wins) in enumerate(rows, 1):
        lines.append(f"{medals.get(i, f'`{i}.`')} **{name}**: {pts} pts ({wins} win{'s' if wins != 1 else ''})")
    return "\n".join(lines)


def format_player(name: str, p: dict) -> str:
    def rank(r):
        return f"#{r}" if r else "unranked"
    lines = [
        f"📈 **{name}**",
        f"This week: **{p['week_points']} pts**, {p['week_wins']} wins ({rank(p['week_rank'])})",
        f"All time: **{p['all_points']} pts**, {p['all_wins']} wins ({rank(p['all_rank'])})",
        f"Best streak: {p['best_streak']} · Steals: {p['steals']}"
        + (f" · On a {p['current_streak']}-win streak right now!" if p["current_streak"] >= 2 else ""),
    ]
    return "\n".join(lines)
