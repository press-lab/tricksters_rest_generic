"""SQLite storage for daily events, so a restart picks up where the day left off."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from event_formats import Event

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    format TEXT NOT NULL,
    host TEXT NOT NULL,
    script TEXT NOT NULL,
    state TEXT NOT NULL,
    sticky_message_id INTEGER,
    status TEXT NOT NULL DEFAULT 'active',
    started_at REAL NOT NULL,
    ended_at REAL
);
CREATE INDEX IF NOT EXISTS idx_events_channel ON events(channel_id, id);
CREATE TABLE IF NOT EXISTS creatures (
    channel_id INTEGER PRIMARY KEY,
    state TEXT NOT NULL
);
"""


class EventStore:
    def __init__(self, path: Path | str) -> None:
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(_SCHEMA)

    def create(self, channel_id: int, day: str, format_name: str, host: str, script: dict, state: dict) -> Event:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO events (channel_id, day, format, host, script, state, started_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (channel_id, day, format_name, host, json.dumps(script), json.dumps(state), time.time()),
            )
        return Event(cur.lastrowid, channel_id, day, format_name, host, script, state)

    def active(self, channel_id: int) -> Event | None:
        return self._one("SELECT * FROM events WHERE channel_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
                         (channel_id,))

    def for_day(self, channel_id: int, day: str) -> Event | None:
        return self._one("SELECT * FROM events WHERE channel_id = ? AND day = ? ORDER BY id DESC LIMIT 1",
                         (channel_id, day))

    def recent(self, channel_id: int, limit: int) -> list[Event]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM events WHERE channel_id = ? ORDER BY id DESC LIMIT ?", (channel_id, limit)
            ).fetchall()
        return [_event(r) for r in rows]

    def started_at(self, event_id: int) -> float:
        with self._lock:
            row = self._db.execute("SELECT started_at FROM events WHERE id = ?", (event_id,)).fetchone()
        return row["started_at"] if row else 0.0

    def all_guests(self) -> list[dict]:
        """Every past guest's details (older events without them give just the name)."""
        with self._lock:
            rows = self._db.execute("SELECT host, script FROM events").fetchall()
        guests = []
        for row in rows:
            character = json.loads(row["script"]).get("character")
            guests.append(character if isinstance(character, dict) else {"name": row["host"]})
        return guests

    def all_hosts(self) -> set[str]:
        """Every guest name ever used, lowercased, so no guest is ever repeated."""
        with self._lock:
            rows = self._db.execute("SELECT DISTINCT host FROM events").fetchall()
        return {r["host"].lower() for r in rows}

    def save(self, ev: Event) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE events SET state = ?, sticky_message_id = ? WHERE id = ?",
                (json.dumps(ev.state), ev.sticky_message_id, ev.id),
            )

    def end(self, ev: Event) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE events SET status = 'ended', ended_at = ?, state = ?, sticky_message_id = NULL WHERE id = ?",
                (time.time(), json.dumps(ev.state), ev.id),
            )

    def creature(self, channel_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT state FROM creatures WHERE channel_id = ?", (channel_id,)).fetchone()
        return json.loads(row["state"]) if row else None

    def save_creature(self, channel_id: int, state: dict) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO creatures (channel_id, state) VALUES (?, ?) "
                "ON CONFLICT(channel_id) DO UPDATE SET state = excluded.state",
                (channel_id, json.dumps(state)),
            )

    def close(self) -> None:
        self._db.close()

    def _one(self, sql: str, params: tuple) -> Event | None:
        with self._lock:
            row = self._db.execute(sql, params).fetchone()
        return _event(row) if row else None


def _event(row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"],
        channel_id=row["channel_id"],
        day=row["day"],
        format_name=row["format"],
        host=row["host"],
        script=json.loads(row["script"]),
        state=json.loads(row["state"]),
        sticky_message_id=row["sticky_message_id"],
    )
