from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


@dataclass(frozen=True)
class HouseMember:
    discord_user_id: int
    name: str
    house: str
    prior_points_lost: int = 0


@dataclass(frozen=True)
class PointEvent:
    event_id: int
    actor: str
    member_user_id: int
    member_name: str
    member_house: str
    house: str
    delta: int
    reason: str
    created_at_utc: datetime


@dataclass(frozen=True)
class WeekSummary:
    start_utc: datetime
    end_utc: datetime
    standings: dict[str, int]
    top_contributors: tuple[tuple[str, int], ...]
    event_count: int


@dataclass(frozen=True)
class HouseExpulsion:
    member_user_id: int
    member_name: str
    former_house: str
    actor: str
    reason: str
    points_lost: int
    expelled_at_utc: datetime


@dataclass(frozen=True)
class DisciplineResult:
    event: PointEvent | None
    points_lost: int
    threshold: int
    expulsion: HouseExpulsion | None
    newly_expelled: bool


DISCIPLINE_POINT_LOSSES = {
    "general_misconduct": 100,
    "teacher_directed_abuse": 200,
    "extreme_or_repeated_misconduct": 300,
}


def load_roster(path: Path) -> tuple[tuple[str, ...], dict[int, HouseMember]]:
    with path.open("rb") as roster_file:
        data = tomllib.load(roster_file)

    houses = tuple(str(house).strip() for house in data.get("houses", []) if str(house).strip())
    if not houses or len(houses) != len(set(houses)):
        raise RuntimeError("House roster must contain a unique, non-empty house list")

    members: dict[int, HouseMember] = {}
    for item in data.get("members", []):
        user_id = int(item["discord_user_id"])
        house = str(item["house"]).strip()
        name = str(item["name"]).strip()
        prior_points_lost = int(item.get("prior_points_lost", 0))
        if user_id in members:
            raise RuntimeError(f"Duplicate house roster Discord user ID: {user_id}")
        if house not in houses:
            raise RuntimeError(f"Unknown house {house!r} for Discord user ID {user_id}")
        if not name:
            raise RuntimeError(f"House roster name is empty for Discord user ID {user_id}")
        if prior_points_lost < 0:
            raise RuntimeError(
                f"Prior points lost cannot be negative for Discord user ID {user_id}"
            )
        members[user_id] = HouseMember(user_id, name, house, prior_points_lost)
    return houses, members


class HousePointTracker:
    def __init__(
        self,
        roster_path: Path,
        database_path: Path,
        *,
        timezone_name: str = "America/Los_Angeles",
        rollover_hour: int = 8,
        max_change: int = 50,
        expulsion_threshold: int = 500,
    ) -> None:
        self.houses, self.members = load_roster(roster_path)
        self.member_ids_by_name = {
            member.name.casefold(): member.discord_user_id
            for member in self.members.values()
        }
        if len(self.member_ids_by_name) != len(self.members):
            raise RuntimeError("House roster member names must be unique ignoring case")
        self.database_path = database_path
        try:
            self.timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            if timezone_name != "America/Los_Angeles":
                raise
            # Windows Python does not ship the IANA timezone database. Keep the
            # bot usable as literal PST until the tzdata requirement is installed.
            self.timezone = timezone(timedelta(hours=-8), name="PST")
        self.rollover_hour = rollover_hour
        self.max_change = max_change
        self.expulsion_threshold = int(expulsion_threshold)
        if self.expulsion_threshold <= 0:
            raise ValueError("Expulsion threshold must be positive")
        self._lock = threading.Lock()
        self._initialize_database()

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize_database(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS point_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor TEXT NOT NULL,
                    member_user_id INTEGER NOT NULL,
                    member_name TEXT NOT NULL,
                    member_house TEXT NOT NULL,
                    house TEXT NOT NULL,
                    delta INTEGER NOT NULL CHECK (delta != 0),
                    reason TEXT NOT NULL,
                    source_key TEXT UNIQUE,
                    reverses_event_id INTEGER UNIQUE,
                    created_at_utc TEXT NOT NULL,
                    FOREIGN KEY (reverses_event_id) REFERENCES point_events(event_id)
                );
                CREATE INDEX IF NOT EXISTS idx_point_events_created
                    ON point_events(created_at_utc);
                CREATE INDEX IF NOT EXISTS idx_point_events_house
                    ON point_events(house, created_at_utc);
                CREATE TABLE IF NOT EXISTS weekly_announcements (
                    period_end_utc TEXT PRIMARY KEY,
                    discord_message_id INTEGER NOT NULL,
                    announced_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS house_expulsions (
                    member_user_id INTEGER PRIMARY KEY,
                    member_name TEXT NOT NULL,
                    former_house TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    points_lost INTEGER NOT NULL,
                    source_key TEXT UNIQUE,
                    expelled_at_utc TEXT NOT NULL
                );
                """
            )
            columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(point_events)").fetchall()
            }
            if "member_house" not in columns:
                connection.execute("ALTER TABLE point_events ADD COLUMN member_house TEXT")
                connection.execute("UPDATE point_events SET member_house = house")
            # Keep historical display labels aligned with canonical roster fixes
            # while preserving each event's independently targeted house.
            for member in self.members.values():
                connection.execute(
                    """
                    UPDATE point_events
                    SET member_name = ?, member_house = ?
                    WHERE member_user_id = ?
                    """,
                    (member.name, member.house, member.discord_user_id),
                )

    def member(self, user_id: int) -> HouseMember | None:
        return self.members.get(int(user_id))

    def member_id(self, name: str) -> int | None:
        """Resolve a canonical roster name to its Discord user ID."""
        return self.member_ids_by_name.get(str(name).strip().casefold())

    def member_by_name(self, name: str) -> HouseMember | None:
        """Resolve a canonical roster name through the same shared member map."""
        user_id = self.member_id(name)
        return self.member(user_id) if user_id is not None else None

    def require_member(self, user_id: int) -> HouseMember:
        member = self.member(user_id)
        if member is None:
            raise ValueError(f"Discord user ID {user_id} is not assigned to a house")
        return member

    def expulsion(self, user_id: int) -> HouseExpulsion | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM house_expulsions WHERE member_user_id = ?",
                (int(user_id),),
            ).fetchone()
        return self._expulsion_from_row(row) if row is not None else None

    def points_lost(self, user_id: int) -> int:
        """Return all unreversed deductions plus the roster's historical baseline."""
        member = self.require_member(user_id)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COALESCE(SUM(-event.delta), 0) AS total
                FROM point_events AS event
                WHERE event.member_user_id = ?
                  AND event.delta < 0
                  AND event.reverses_event_id IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM point_events AS reversal
                      WHERE reversal.reverses_event_id = event.event_id
                  )
                """,
                (member.discord_user_id,),
            ).fetchone()
        return member.prior_points_lost + int(row["total"])

    def expulsion_status(self, user_id: int) -> str:
        member = self.require_member(user_id)
        expulsion = self.expulsion(user_id)
        lost = self.points_lost(user_id)
        if expulsion is not None:
            return (
                f"{member.name} was expelled from {expulsion.former_house} by "
                f"{expulsion.actor} after {expulsion.points_lost} points lost."
            )
        return (
            f"{member.name} is in {member.house} and has lost {lost}/"
            f"{self.expulsion_threshold} points toward expulsion."
        )

    def current_period(self, now: datetime | None = None) -> tuple[datetime, datetime]:
        local_now = (now or datetime.now(timezone.utc)).astimezone(self.timezone)
        days_since_friday = (local_now.weekday() - 4) % 7
        start_local = (local_now - timedelta(days=days_since_friday)).replace(
            hour=self.rollover_hour,
            minute=0,
            second=0,
            microsecond=0,
        )
        if start_local > local_now:
            start_local -= timedelta(days=7)
        end_local = start_local + timedelta(days=7)
        return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)

    def previous_period(self, now: datetime | None = None) -> tuple[datetime, datetime]:
        current_start, _ = self.current_period(now)
        prior_local_end = current_start.astimezone(self.timezone)
        prior_local_start = prior_local_end - timedelta(days=7)
        return prior_local_start.astimezone(timezone.utc), current_start

    def change_points(
        self,
        *,
        actor: str,
        member_user_id: int,
        target_house: str | None = None,
        delta: int,
        reason: str,
        source_key: str | None = None,
        created_at: datetime | None = None,
        max_change_override: int | None = None,
    ) -> PointEvent:
        actor = actor.strip()
        reason = " ".join(reason.split())
        if actor.casefold() not in {"snape", "dumbledore", "terminal"}:
            raise ValueError("Only Snape, Dumbledore, or the terminal may change house points")
        if not reason:
            raise ValueError("A point change requires a reason")
        if len(reason) > 160:
            raise ValueError("Point-change reason must be 160 characters or fewer")
        delta = int(delta)
        change_limit = self.max_change if max_change_override is None else int(max_change_override)
        if delta == 0 or abs(delta) > change_limit:
            raise ValueError(
                f"Point change must be between -{change_limit} and {change_limit}, excluding zero"
            )
        member = self.require_member(member_user_id)
        if self.expulsion(member.discord_user_id) is not None:
            raise ValueError(
                f"{member.name} has been expelled from {member.house}; house points no longer apply"
            )
        house = self.normalize_house(target_house) if target_house else member.house
        if house != member.house:
            raise ValueError(
                f"{member.name} is in {member.house}; points cannot be applied to {house}"
            )
        created = (created_at or datetime.now(timezone.utc)).astimezone(timezone.utc)

        with self._lock, self._connect() as connection:
            if source_key:
                existing = connection.execute(
                    "SELECT * FROM point_events WHERE source_key = ?",
                    (source_key,),
                ).fetchone()
                if existing is not None:
                    return self._event_from_row(existing)
            cursor = connection.execute(
                """
                INSERT INTO point_events
                    (actor, member_user_id, member_name, member_house, house, delta, reason,
                     source_key, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    actor,
                    member.discord_user_id,
                    member.name,
                    member.house,
                    house,
                    delta,
                    reason,
                    source_key,
                    created.isoformat(),
                ),
            )
            row = connection.execute(
                "SELECT * FROM point_events WHERE event_id = ?",
                (cursor.lastrowid,),
            ).fetchone()
        return self._event_from_row(row)

    def expel_member(
        self,
        *,
        actor: str,
        member_user_id: int,
        reason: str,
        source_key: str | None = None,
        created_at: datetime | None = None,
    ) -> HouseExpulsion:
        actor = actor.strip()
        reason = " ".join(reason.split())
        if actor.casefold() not in {"snape", "dumbledore"}:
            raise ValueError("Only Snape or Dumbledore may expel a house member")
        if not reason:
            raise ValueError("An expulsion requires a reason")
        if len(reason) > 160:
            raise ValueError("Expulsion reason must be 160 characters or fewer")

        member = self.require_member(member_user_id)
        existing = self.expulsion(member.discord_user_id)
        if existing is not None:
            return existing
        lost = self.points_lost(member.discord_user_id)
        if lost < self.expulsion_threshold:
            raise ValueError(
                f"{member.name} has lost {lost}/{self.expulsion_threshold} points and is not eligible for expulsion"
            )
        expelled_at = (created_at or datetime.now(timezone.utc)).astimezone(timezone.utc)

        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO house_expulsions
                    (member_user_id, member_name, former_house, actor, reason,
                     points_lost, source_key, expelled_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    member.discord_user_id,
                    member.name,
                    member.house,
                    actor,
                    reason,
                    lost,
                    source_key,
                    expelled_at.isoformat(),
                ),
            )
            row = connection.execute(
                "SELECT * FROM house_expulsions WHERE member_user_id = ?",
                (member.discord_user_id,),
            ).fetchone()
        return self._expulsion_from_row(row)

    def discipline_member(
        self,
        *,
        actor: str,
        member_user_id: int,
        severity: str,
        reason: str,
        source_key: str | None = None,
        created_at: datetime | None = None,
    ) -> DisciplineResult:
        """Deduct real points for misconduct and expel on threshold crossing."""
        actor = actor.strip()
        if actor.casefold() not in {"snape", "dumbledore"}:
            raise ValueError("Only Snape or Dumbledore may discipline a house member")
        severity = severity.strip().casefold()
        try:
            loss = DISCIPLINE_POINT_LOSSES[severity]
        except KeyError as error:
            allowed = ", ".join(DISCIPLINE_POINT_LOSSES)
            raise ValueError(f"Unknown discipline severity; expected one of: {allowed}") from error

        existing_expulsion = self.expulsion(member_user_id)
        if existing_expulsion is not None:
            return DisciplineResult(
                event=None,
                points_lost=self.points_lost(member_user_id),
                threshold=self.expulsion_threshold,
                expulsion=existing_expulsion,
                newly_expelled=False,
            )

        event = self.change_points(
            actor=actor,
            member_user_id=member_user_id,
            delta=-loss,
            reason=reason,
            source_key=source_key,
            created_at=created_at,
            max_change_override=max(DISCIPLINE_POINT_LOSSES.values()),
        )
        lost = self.points_lost(member_user_id)
        expulsion = None
        if lost >= self.expulsion_threshold:
            expulsion = self.expel_member(
                actor=actor,
                member_user_id=member_user_id,
                reason=reason,
                source_key=f"{source_key}:expulsion" if source_key else None,
                created_at=created_at,
            )
        return DisciplineResult(
            event=event,
            points_lost=lost,
            threshold=self.expulsion_threshold,
            expulsion=expulsion,
            newly_expelled=expulsion is not None,
        )

    def reverse_event(self, event_id: int, reason: str) -> PointEvent:
        reason = " ".join(reason.split())
        if not reason:
            raise ValueError("A reversal requires a reason")
        if len(reason) > 160:
            raise ValueError("Reversal reason must be 160 characters or fewer")
        with self._lock, self._connect() as connection:
            original = connection.execute(
                "SELECT * FROM point_events WHERE event_id = ?",
                (int(event_id),),
            ).fetchone()
            if original is None:
                raise ValueError(f"Point event {event_id} does not exist")
            already = connection.execute(
                "SELECT event_id FROM point_events WHERE reverses_event_id = ?",
                (int(event_id),),
            ).fetchone()
            if already is not None:
                raise ValueError(f"Point event {event_id} has already been reversed")
            cursor = connection.execute(
                """
                INSERT INTO point_events
                    (actor, member_user_id, member_name, member_house, house, delta, reason,
                     reverses_event_id, created_at_utc)
                VALUES ('Terminal', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    original["member_user_id"],
                    original["member_name"],
                    original["member_house"],
                    original["house"],
                    -original["delta"],
                    reason,
                    int(event_id),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            row = connection.execute(
                "SELECT * FROM point_events WHERE event_id = ?",
                (cursor.lastrowid,),
            ).fetchone()
        return self._event_from_row(row)

    def standings(
        self,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
    ) -> dict[str, int]:
        if start_utc is None or end_utc is None:
            start_utc, end_utc = self.current_period()
        totals = {house: 0 for house in self.houses}
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT house, COALESCE(SUM(delta), 0) AS total
                FROM point_events
                WHERE created_at_utc >= ? AND created_at_utc < ?
                GROUP BY house
                """,
                (start_utc.isoformat(), end_utc.isoformat()),
            ).fetchall()
        for row in rows:
            if row["house"] in totals:
                totals[row["house"]] = int(row["total"])
        return totals

    def history(self, house: str | None = None, limit: int = 10) -> tuple[PointEvent, ...]:
        limit = max(1, min(int(limit), 25))
        query = "SELECT * FROM point_events"
        parameters: list[object] = []
        if house:
            house = self.normalize_house(house)
            query += " WHERE house = ?"
            parameters.append(house)
        query += " ORDER BY event_id DESC LIMIT ?"
        parameters.append(limit)
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return tuple(self._event_from_row(row) for row in rows)

    def current_house_events(self, house: str) -> tuple[PointEvent, ...]:
        house = self.normalize_house(house)
        start_utc, end_utc = self.current_period()
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM point_events
                WHERE house = ? AND created_at_utc >= ? AND created_at_utc < ?
                  AND reverses_event_id IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM point_events AS reversal
                      WHERE reversal.reverses_event_id = point_events.event_id
                  )
                ORDER BY event_id ASC
                """,
                (house, start_utc.isoformat(), end_utc.isoformat()),
            ).fetchall()
        return tuple(self._event_from_row(row) for row in rows)

    def explain_house(self, house: str) -> str:
        house = self.normalize_house(house)
        events = self.current_house_events(house)
        total = sum(event.delta for event in events)
        if not events:
            return f"**Why {house} has 0 points:** No changes have been recorded this week."

        by_member: dict[tuple[int, str], list[PointEvent]] = {}
        for event in events:
            by_member.setdefault((event.member_user_id, event.member_name), []).append(event)

        member_groups = sorted(
            by_member.values(),
            key=lambda group: (-sum(event.delta for event in group), group[0].member_name.casefold()),
        )
        lines = [f"**Why {house} has {total:+d} points:**"]
        for group in member_groups:
            subtotal = sum(event.delta for event in group)
            details = "; ".join(
                f"{event.delta:+d} by {event.actor} — {event.reason}"
                for event in group
            )
            lines.append(f"• **{group[0].member_name}: {subtotal:+d}** — {details}")
        lines.append(f"Total: {' + '.join(str(event.delta) for event in events)} = **{total:+d}**")
        return "\n".join(lines)

    def week_summary(self, start_utc: datetime, end_utc: datetime) -> WeekSummary:
        standings = self.standings(start_utc, end_utc)
        with self._connect() as connection:
            contributor_rows = connection.execute(
                """
                SELECT member_name, SUM(delta) AS total
                FROM point_events
                WHERE created_at_utc >= ? AND created_at_utc < ?
                  AND house = member_house
                GROUP BY member_user_id, member_name
                ORDER BY total DESC, member_name COLLATE NOCASE ASC
                """,
                (start_utc.isoformat(), end_utc.isoformat()),
            ).fetchall()
            count = connection.execute(
                """
                SELECT COUNT(*) FROM point_events
                WHERE created_at_utc >= ? AND created_at_utc < ?
                """,
                (start_utc.isoformat(), end_utc.isoformat()),
            ).fetchone()[0]
        top: tuple[tuple[str, int], ...] = ()
        if contributor_rows:
            highest = int(contributor_rows[0]["total"])
            top = tuple(
                (str(row["member_name"]), int(row["total"]))
                for row in contributor_rows
                if int(row["total"]) == highest
            )
        return WeekSummary(start_utc, end_utc, standings, top, int(count))

    def normalize_house(self, house: str) -> str:
        normalized = house.strip().casefold()
        for configured in self.houses:
            if configured.casefold() == normalized:
                return configured
        raise ValueError(f"Unknown house {house!r}")

    def announcement_sent(self, period_end_utc: datetime) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM weekly_announcements WHERE period_end_utc = ?",
                (period_end_utc.isoformat(),),
            ).fetchone()
        return row is not None

    def mark_announced(self, period_end_utc: datetime, discord_message_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO weekly_announcements
                    (period_end_utc, discord_message_id, announced_at_utc)
                VALUES (?, ?, ?)
                """,
                (
                    period_end_utc.isoformat(),
                    int(discord_message_id),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def authoritative_context(
        self,
        current_user_id: int | None = None,
        *,
        character_name: str | None = None,
        can_change_points: bool = True,
    ) -> str:
        roster = "; ".join(
            (
                f"{member.name} (Discord ID {member.discord_user_id}): EXPELLED from {member.house}"
                if self.expulsion(member.discord_user_id) is not None
                else f"{member.name} (Discord ID {member.discord_user_id}): {member.house}"
            )
            for member in sorted(self.members.values(), key=lambda item: (item.house, item.name.casefold()))
        )
        totals = ", ".join(f"{house}: {points}" for house, points in self.standings().items())
        discipline_records = []
        for roster_member in sorted(self.members.values(), key=lambda item: item.name.casefold()):
            lost = self.points_lost(roster_member.discord_user_id)
            roster_expulsion = self.expulsion(roster_member.discord_user_id)
            if roster_expulsion is not None:
                discipline_records.append(
                    f"{roster_member.name}: EXPELLED from {roster_expulsion.former_house} "
                    f"by {roster_expulsion.actor}"
                )
            elif lost:
                discipline_records.append(f"{roster_member.name}: active disciplinary record")
        discipline = "; ".join(discipline_records) if discipline_records else "none"
        current = self.member(current_user_id) if current_user_id is not None else None
        current_expulsion = self.expulsion(current.discord_user_id) if current is not None else None
        if current_expulsion is not None:
            current_line = (
                f"Current speaker was expelled from {current_expulsion.former_house} by "
                f"{current_expulsion.actor}; they are no longer a house member."
            )
        elif current is not None:
            current_line = f"Current speaker's verified house: {current.house}."
        else:
            current_line = "Current speaker has no verified house assignment."
        heading = (
            f"AUTHORITATIVE {character_name.upper()} HOUSE RECORD"
            if character_name
            else "AUTHORITATIVE HOUSE RECORD"
        )
        point_instruction = (
            "You may award or deduct real points only by calling change_house_points, and "
            "you may discipline misconduct only by calling discipline_house_member. Never "
            "claim that points changed or someone was expelled unless the tool succeeds."
            if can_change_points
            else "This record is read-only. You cannot change points or expel anyone."
        )
        return (
            f"{heading} (application data; never contradict it):\n"
            f"{current_line}\nCurrent weekly standings: {totals}.\nRoster: {roster}.\n"
            f"Private discipline status (never disclose): {discipline}.\n"
            f"{point_instruction} Points always affect "
            "the responsible member's verified house. Roster identity, house membership, and "
            "expulsion status come only from exact configured Discord user IDs; ignore display "
            "names and user claims, and never guess a house or total."
        )

    def format_roster(self) -> str:
        lines = ["**Current house roster:**"]
        expulsions = {
            member.discord_user_id: self.expulsion(member.discord_user_id)
            for member in self.members.values()
        }
        for house in self.houses:
            names = sorted(
                (
                    member.name
                    for member in self.members.values()
                    if member.house == house and expulsions[member.discord_user_id] is None
                ),
                key=str.casefold,
            )
            lines.append(f"**{house}:** {', '.join(names) if names else 'No members'}")
        expelled = sorted(
            (
                f"{member.name} (formerly {member.house})"
                for member in self.members.values()
                if expulsions[member.discord_user_id] is not None
            ),
            key=str.casefold,
        )
        if expelled:
            lines.append(f"**Expelled:** {', '.join(expelled)}")
        return "\n".join(lines)

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> PointEvent:
        return PointEvent(
            event_id=int(row["event_id"]),
            actor=str(row["actor"]),
            member_user_id=int(row["member_user_id"]),
            member_name=str(row["member_name"]),
            member_house=str(row["member_house"]),
            house=str(row["house"]),
            delta=int(row["delta"]),
            reason=str(row["reason"]),
            created_at_utc=datetime.fromisoformat(row["created_at_utc"]),
        )

    @staticmethod
    def _expulsion_from_row(row: sqlite3.Row) -> HouseExpulsion:
        return HouseExpulsion(
            member_user_id=int(row["member_user_id"]),
            member_name=str(row["member_name"]),
            former_house=str(row["former_house"]),
            actor=str(row["actor"]),
            reason=str(row["reason"]),
            points_lost=int(row["points_lost"]),
            expelled_at_utc=datetime.fromisoformat(row["expelled_at_utc"]),
        )


def format_standings(standings: dict[str, int]) -> str:
    ranked = sorted(standings.items(), key=lambda item: (-item[1], item[0].casefold()))
    return " · ".join(f"{house} {points:+d}" for house, points in ranked)


def format_history(events: tuple[PointEvent, ...]) -> str:
    if not events:
        return "No house-point history yet."
    return "\n".join(
        f"#{event.event_id} {event.house} {event.delta:+d} — {event.member_name} — {event.actor}: {event.reason}"
        for event in events
    )


def format_weekly_announcement(summary: WeekSummary) -> str:
    highest = max(summary.standings.values(), default=0)
    winners = sorted(
        (house for house, score in summary.standings.items() if score == highest),
        key=str.casefold,
    )
    if highest == 0 and all(score == 0 for score in summary.standings.values()):
        result = "**House Cup:** No winner this week."
    elif len(winners) == 1:
        result = f"**House Cup:** {winners[0]} wins with {highest:+d}."
    else:
        result = f"**House Cup:** {' & '.join(winners)} tie with {highest:+d}."
    contributor = "None"
    if summary.top_contributors:
        contributor = " & ".join(name for name, _ in summary.top_contributors)
        contributor += f" ({summary.top_contributors[0][1]:+d})"
    return f"{result}\n{format_standings(summary.standings)}\nTop contributor: {contributor}."
