"""Daily events: when each day's event starts and ends, the panel kept at the bottom
of the channel, buttons and reactions, the channel creature, and the /event commands.
Events never rename the bot or change its status: that account also speaks as the
regular characters.

Game logic lives in the formats (event_formats.py and one module per format) and in
event_creature.py; this module only talks to Discord and decides when things happen.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time as _time
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

import discord
from discord import app_commands

import december_mode
import event_cast
import event_creature as creature
from config import BASE_DIR, load_bot_config
from event_formats import Event, Format, Incoming, Outcome, Press, ReactionIn, parse_json_object
from event_hidden_key import HiddenKey
from event_puzzle import SharedPuzzle
from event_raid import RaidBoss
from event_rules import RuleOfTheDay
from event_store import EventStore
from event_visitor import Visitor

logger = logging.getLogger("discord_ask_bot.events")

FORMATS: dict[str, Format] = {
    f.name: f for f in (RuleOfTheDay(), Visitor(), HiddenKey(), RaidBoss(), SharedPuzzle())
}
BUTTON_PREFIX = "event:"
TICK_SECONDS = 20
EDIT_INTERVAL_SECONDS = 15
PRIVATE_REPLY_SECONDS = 30
WATCH_SECONDS = 10 * 60
RECENT_EVENTS = 30
HISTORY_LIMIT = 1000
AI_ATTEMPTS = 2
ROTATION_LOOKBACK = 500
NO_MENTIONS = discord.AllowedMentions.none()
_STYLES = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


class Voice(Protocol):
    """How events reach the AI and speak as the day's guest; bot.py provides the real one.
    A guest is a dict from event_cast with at least "name" and "profile"."""

    async def write(self, prompt: str) -> str: ...

    async def say(self, channel, guest: dict, text: str, reference=None) -> None: ...

    async def improvise(self, channel, guest: dict, instruction: str, reference=None) -> None: ...


@dataclass(frozen=True)
class EventsConfig:
    enabled: bool
    channel_ids: tuple[int, ...]
    timezone: ZoneInfo
    open_time: time
    close_time: time | None
    database_path: Path
    sticky_min_messages: int
    sticky_cooldown_seconds: float
    creature: bool = True
    admin_user_ids: frozenset[int] = frozenset()
    disabled_formats: frozenset[str] = frozenset()
    start_grace_minutes: float = 1
    # December dry run: events only start here by hand (/event december); no schedule, no creature.
    test_channel_ids: tuple[int, ...] = ()

    @property
    def event_channel_ids(self) -> tuple[int, ...]:
        """Scheduled event channels plus the December test channels."""
        return self.channel_ids + tuple(c for c in self.test_channel_ids if c not in self.channel_ids)

    def is_test_only(self, channel_id: int | None) -> bool:
        return channel_id in self.test_channel_ids and channel_id not in self.channel_ids


def _parse_time(value) -> time | None:
    if value in (None, ""):
        return None
    hour, minute = str(value).split(":")
    return time(int(hour), int(minute))


def load_events_config(raw: dict) -> EventsConfig:
    return EventsConfig(
        enabled=bool(raw.get("enabled", False)),
        channel_ids=tuple(int(c) for c in raw.get("channel_ids", [])),
        timezone=ZoneInfo(str(raw.get("timezone", "America/Los_Angeles"))),
        open_time=_parse_time(raw.get("open_time", "00:00")),
        close_time=_parse_time(raw.get("close_time")),
        database_path=BASE_DIR / str(raw.get("database_file", "events.sqlite3")),
        sticky_min_messages=int(raw.get("sticky_min_messages", 6)),
        sticky_cooldown_seconds=float(raw.get("sticky_cooldown_seconds", 120)),
        creature=bool(raw.get("creature", True)),
        admin_user_ids=frozenset(int(u) for u in raw.get("admin_user_ids", [])),
        disabled_formats=frozenset(str(f) for f in raw.get("disabled_formats", [])),
        start_grace_minutes=float(raw.get("start_grace_minutes", 1)),
        test_channel_ids=tuple(sorted(december_mode.TEST_CHANNEL_IDS)),
    )


CONFIG = load_events_config(load_bot_config().get("events", {}))


def in_window(now: datetime, cfg: EventsConfig) -> bool:
    t = now.time()
    return t >= cfg.open_time and (cfg.close_time is None or t < cfg.close_time)


def in_start_window(now: datetime, cfg: EventsConfig) -> bool:
    """Whether a day's event may still start on its own: only shortly after opening time.
    A bot that comes online later in the day waits for the next opening instead."""
    if not in_window(now, cfg):
        return False
    opened = now.replace(hour=cfg.open_time.hour, minute=cfg.open_time.minute, second=0, microsecond=0)
    return (now - opened).total_seconds() <= cfg.start_grace_minutes * 60


def format_weight(fmt: Format, recent: list[Event]) -> float:
    """Formats people played more get picked more; untried ones get a nudge so they're explored."""
    played = [(e.format_name, FORMATS[e.format_name].engagement(e)) for e in recent if e.format_name in FORMATS]
    mine = [score for name, score in played if name == fmt.name]
    if not mine:
        return 1.5
    overall = sum(score for _, score in played) / len(played)
    return max(0.4, min(2.5, (1 + sum(mine) / len(mine)) / (1 + overall)))


def pick_format(recent: list[Event], rng: random.Random, available: list[Format] | None = None) -> Format:
    choices = list(available if available is not None else FORMATS.values())
    if recent:
        choices = [f for f in choices if f.name != recent[0].format_name] or choices
    return rng.choices(choices, weights=[format_weight(f, recent) for f in choices])[0]


def regular_character_names() -> set[str]:
    from config import settings

    return {p.name.lower() for p in settings.personalities}


def guest_of(ev: Event) -> dict:
    return ev.script.get("character") or {"name": ev.host, "profile": ""}


def _clock_label(t: time) -> str:
    hour = t.hour % 12 or 12
    return f"{hour}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def panel_text(embed: discord.Embed) -> str:
    parts = [f"## {embed.title}", embed.description or ""]
    parts += [f"**{field.name}**\n{field.value}" for field in embed.fields]
    if embed.footer and embed.footer.text:
        parts.append(f"-# {embed.footer.text}")
    text = "\n\n".join(p for p in parts if p)
    return text if len(text) <= 2000 else text[:1999] + "…"


class _PanelView(discord.ui.View):
    # Presses arrive through bot.py's on_interaction (which also works after a restart),
    # so discord.py shouldn't keep a copy of every panel view it sends.
    def is_dispatchable(self) -> bool:
        return False


@dataclass
class _Sticky:
    since: int = 0
    last_post: float = 0.0
    last_edit: float = 0.0
    dirty: bool = False
    bump: bool = False
    shown: object = None


class EventEngine:
    def __init__(
        self,
        client: discord.Client,
        cfg: EventsConfig,
        store: EventStore,
        *,
        voice: Voice | None = None,
        reserved_names: Callable[[], set[str]] = regular_character_names,
        roster: Callable[[], list[dict]] = event_cast.load_roster,
        roster_dir: Path = event_cast.ROSTER_DIR,
        now: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] = _time.monotonic,
    ) -> None:
        self.client = client
        self.cfg = cfg
        self.store = store
        self.voice = voice
        self._reserved_names = reserved_names
        self._roster = roster
        self._roster_dir = roster_dir
        self._now = now or (lambda: datetime.now(cfg.timezone))
        self._rng = rng or random.Random()
        self._clock = clock
        self._active: dict[int, Event | None] = {}
        self._creatures: dict[int, dict] = {}
        # Channels where Discord refused embeds (no Embed Links permission): panels go out as text.
        self._text_panels: set[int] = set()
        self._sticky: dict[int, _Sticky] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._background: set[asyncio.Task] = set()
        self._told: dict[int, float] = {}
        self._watched_at: dict[int, float] = {}

    # --- lookups ---------------------------------------------------------

    def active(self, channel_id: int) -> Event | None:
        if channel_id not in self._active:
            ev = self.store.active(channel_id)
            if ev and ev.format_name not in FORMATS:
                logger.warning("Ending event %s: format %s no longer exists", ev.id, ev.format_name)
                self.store.end(ev)
                ev = None
            self._active[channel_id] = ev
        return self._active[channel_id]

    def creature_state(self, channel_id: int) -> dict | None:
        if not self.cfg.creature or self.cfg.is_test_only(channel_id):
            return None
        if channel_id not in self._creatures:
            state = self.store.creature(channel_id)
            if state is None:
                state = creature.hatch(self._rng)
                self.store.save_creature(channel_id, state)
            self._creatures[channel_id] = state
        return self._creatures[channel_id]

    def is_admin(self, user) -> bool:
        """Listed event admins only; if none are listed, anyone with Manage Server."""
        if self.cfg.admin_user_ids:
            return getattr(user, "id", None) in self.cfg.admin_user_ids
        perms = getattr(user, "guild_permissions", None)
        return bool(perms and (perms.manage_guild or perms.administrator))

    def guest_by_name(self, name: str) -> dict | None:
        """Today's guest with this name in any event channel, so people can @mention them."""
        for channel_id in self.cfg.channel_ids:
            ev = self.active(channel_id)
            if ev is not None and ev.host.lower() == name.lower():
                return guest_of(ev)
        return None

    def guest_in(self, channel_id: int | None) -> dict | None:
        if channel_id not in self.cfg.event_channel_ids:
            return None
        ev = self.active(channel_id)
        return guest_of(ev) if ev is not None else None

    def status_text(self, channel_id: int) -> str:
        """Where things stand in this channel: schedule, current event, panel, creature, history."""
        now = self._now()
        day = now.date().isoformat()
        zone = now.tzname()
        opens = _clock_label(self.cfg.open_time)
        closes = _clock_label(self.cfg.close_time) if self.cfg.close_time else "midnight"
        lines = [f"🕒 Now {_clock_label(now.time())} {zone}. Events run {opens} to {closes} {zone} "
                 f"({'open now' if in_window(now, self.cfg) else 'closed now'})."]
        if self.cfg.is_test_only(channel_id):
            lines.append("🎄 **December test channel.** Nothing starts here on its own: use `/event december` "
                         "to call any of the 31 December visitors. Winter-only trivia is on here too.")
        off = [f.label for f in FORMATS.values() if f.name in self.cfg.disabled_formats]
        if off:
            lines.append(f"🚫 Turned off (not in the daily rotation): {', '.join(off)}.")

        ev = self.active(channel_id)
        if ev is not None:
            fmt = FORMATS[ev.format_name]
            guest = guest_of(ev)
            started = datetime.fromtimestamp(self.store.started_at(ev.id), self.cfg.timezone)
            lines.append(
                f"▶️ **Running:** {fmt.label} with {guest.get('emoji', '')} **{guest['name']}** "
                f"(event #{ev.id}, started {_clock_label(started.time())}). "
                f"{fmt.engagement(ev)} people involved so far."
            )
            sticky = self._sticky.get(channel_id)
            if ev.sticky_message_id:
                guild = getattr(self.client.get_channel(channel_id), "guild", None) if self.client else None
                where = (f"https://discord.com/channels/{guild.id}/{channel_id}/{ev.sticky_message_id}"
                         if guild is not None else f"message {ev.sticky_message_id}")
                mode = "plain text (bot lacks Embed Links)" if channel_id in self._text_panels else "embed"
                bump = (f", {sticky.since} message(s) below it, moved {int(self._clock() - sticky.last_post)}s ago"
                        if sticky and sticky.last_post else "")
                lines.append(f"📌 Panel: {where} ({mode}{bump}).")
            else:
                lines.append("📌 Panel: **not posted** (retried every 20s; check the bot's permissions and log).")
        elif self.cfg.is_test_only(channel_id):
            lines.append("⏹️ **No event running.** Start one with `/event december`.")
        else:
            today = self.store.for_day(channel_id, day)
            if today is not None:
                lines.append(f"⏹️ **No event running.** Today's ({FORMATS[today.format_name].label if today.format_name in FORMATS else today.format_name} "
                             f"with {today.host}) already ended, so the next one starts tomorrow at {opens}. "
                             "Use `/event start` to run another now.")
            elif in_start_window(now, self.cfg):
                lines.append(f"⏳ **No event running.** One should start within {TICK_SECONDS}s.")
            elif in_window(now, self.cfg):
                lines.append(f"💤 **No event today yet.** The bot came online too late to start one on its own, "
                             f"so the next one starts tomorrow at {opens} {zone}. Use `/event start` to run one now.")
            else:
                lines.append(f"💤 **No event running.** The next one starts at {opens} {zone}.")

        pet = self.creature_state(channel_id)
        if pet is not None:
            emoji, label = creature.stage(pet)
            line = (f"{emoji} Creature: **{pet['name']} the {label}**, mood {pet['mood']}, streak {pet['streak']} "
                    f"(best {pet['best_streak']}), {pet['fed_days']} good day(s), {pet['misses']} missed.")
            today_need = pet.get("today")
            if today_need and today_need["day"] == day:
                need = creature.NEEDS_BY_ID[today_need["need"]]
                state = "met" if today_need["done"] else f"{today_need['progress']}/{need.goal}"
                line += f" Today it {need.describe(pet['name'])}: {state}."
            lines.append(line)

        recent = self.store.recent(channel_id, 5)
        if recent:
            rows = [
                f"#{e.id} {e.day} · {FORMATS[e.format_name].label if e.format_name in FORMATS else e.format_name} · "
                f"{e.host} · {FORMATS[e.format_name].engagement(e) if e.format_name in FORMATS else '?'} involved"
                for e in recent
            ]
            lines.append("🗂️ Recent events:\n" + "\n".join(rows))

        try:
            import budget
            from config import settings
            lines.append(f"💸 AI spend, last 24h: ${budget.get_daily_spend():.3f} of ${settings.budget_daily_limit_usd:.2f}.")
        except Exception:
            pass
        text = "\n\n".join(lines)
        return text if len(text) <= 2000 else text[:1999] + "…"

    def guests_text(self, channel_id: int) -> str:
        """Where this channel is in the guest rotation, who's coming up, and its past guests."""
        if self.cfg.is_test_only(channel_id):
            return self.december_text()
        order = event_cast.rotation(self._roster())
        lines = []
        if order:
            position = event_cast.rotation_position(order, self._recent_hosts(channel_id))
            upcoming = [order[(position + i) % len(order)]["name"] for i in range(min(10, len(order)))]
            missing = [g["name"] for g in order if not event_cast.roster_file(g, self._roster_dir).exists()]
            lines.append(f"📚 **Rotation:** {len(order)} guests in a fixed order, repeating after the last. "
                         f"Next up is #{position + 1}."
                         + (f" Missing personality files (skipped): {', '.join(missing)}." if missing else ""))
            lines.append(f"**Coming up:** {', '.join(upcoming)}")
        else:
            lines.append("📚 No roster file (guests/roster.toml), so every guest is a generated stand-in.")
        past = self.store.recent(channel_id, 15)
        if past:
            rows = []
            for ev in past:
                guest = guest_of(ev)
                who = f" ({guest['full_name']})" if guest.get("full_name") else ""
                label = FORMATS[ev.format_name].label if ev.format_name in FORMATS else ev.format_name
                kind = guest.get("kind") or ("original" if guest.get("profile") else "regular character")
                emoji = f"{guest['emoji']} " if guest.get("emoji") else ""
                rows.append(f"{ev.day} · {emoji}**{guest['name']}**{who} · {kind} · {label}")
            lines.append("🗂️ **Past guests here** (newest first):\n" + "\n".join(rows))
        text = "\n\n".join(lines)
        return text if len(text) <= 2000 else text[:1999] + "…"

    def december_text(self) -> str:
        """The December schedule: which visitor is on which day (what /event december can call)."""
        entries = event_cast.load_december()
        missing = [e["name"] for e in entries if not event_cast.roster_file(e, self._roster_dir).exists()]
        rows = [f"**{e['day']}** {e.get('emoji', '')} {e['name']} ({e.get('title', '')})" for e in entries]
        text = "🎄 **December visitors** (day · who):\n" + "\n".join(rows)
        if missing:
            text += f"\n\nMissing personality files: {', '.join(missing)}."
        return text if len(text) <= 2000 else text[:1999] + "…"

    def debug_text(self, channel_id: int) -> str:
        """Everything hidden about today's event in this channel, for admins testing it."""
        ev = self.active(channel_id)
        if ev is None:
            return "No event is running here."
        fmt = FORMATS[ev.format_name]
        guest = guest_of(ev)
        lines = [
            f"**{fmt.label}** (event #{ev.id}, {ev.day})",
            f"Guest: {guest.get('emoji', '')} **{guest['name']}**, {guest.get('title', '')} "
            f"({guest.get('kind', 'original')} guest"
            + (f": {guest['full_name']}" if guest.get("full_name") else "")
            + f", {guest.get('source', '?')}-written, {ev.script.get('source', '?')} script)",
            fmt.debug(ev),
        ]
        pet = self.creature_state(channel_id)
        if pet is not None and pet.get("today"):
            need = creature.NEEDS_BY_ID[pet["today"]["need"]]
            lines.append(f"Creature: {pet['name']} {need.describe(pet['name'])}: "
                         f"{pet['today']['progress']}/{need.goal}{' (met)' if pet['today']['done'] else ''}")
        text = "\n\n".join(lines)
        return text if len(text) <= 2000 else text[:1999] + "…"

    def character_context(self, channel_id: int | None, character: str) -> str | None:
        """Event facts for a character speaking in this channel, added to its prompt."""
        if channel_id not in self.cfg.event_channel_ids:
            return None
        ev = self.active(channel_id)
        if ev is None:
            return None
        return FORMATS[ev.format_name].character_context(ev, character)

    # --- schedule --------------------------------------------------------

    async def run(self) -> None:
        await self.client.wait_until_ready()
        logger.info("Daily events running in channels %s", list(self.cfg.channel_ids))
        if self.cfg.test_channel_ids:
            logger.info("December test channels (events start by hand only): %s", list(self.cfg.test_channel_ids))
        for channel_id in self.cfg.event_channel_ids:
            if not self.cfg.is_test_only(channel_id):
                try:
                    await self.restore_nickname(channel_id)
                except Exception:
                    logger.exception("Couldn't check the bot's nickname in %s", channel_id)
            ev = self.active(channel_id)
            if ev is not None:
                logger.info("Resuming event #%s in %s: %s hosted by %s (day %s); its saved progress carries on",
                            ev.id, channel_id, FORMATS[ev.format_name].label, ev.host, ev.day)
            else:
                logger.info("No event running in %s; the next one starts at %s %s",
                            channel_id, _clock_label(self.cfg.open_time), self._now().tzname())
        while True:
            for channel_id in self.cfg.event_channel_ids:
                try:
                    await self.tick(channel_id)
                except Exception:
                    logger.exception("Daily event tick failed for channel %s", channel_id)
            await asyncio.sleep(TICK_SECONDS)

    async def tick(self, channel_id: int) -> None:
        async with self._lock(channel_id):
            now = self._now()
            day = now.date().isoformat()
            ev = self.active(channel_id)
            if ev and (ev.day != day or not in_window(now, self.cfg)):
                await self._end(ev, settle=True)
                ev = None
            if (ev is None and not self.cfg.is_test_only(channel_id) and in_start_window(now, self.cfg)
                    and self.store.for_day(channel_id, day) is None):
                ev = await self._start(channel_id, day)
            if ev:
                outcome = FORMATS[ev.format_name].on_tick(ev, now)
                self._changed(ev, outcome)
                channel = await self._channel(channel_id)
                if channel is not None:
                    await self._act(ev, channel, outcome)
                    await self._check_watched(ev, channel)
                await self._refresh_sticky(ev)

    async def restore_nickname(self, channel_id: int) -> None:
        """Older versions renamed the bot for each event. Undo that if an event name is still on it."""
        channel = await self._channel(channel_id)
        guild = getattr(channel, "guild", None)
        if guild is None or not guild.me.nick:
            return
        for ev in self.store.recent(channel_id, RECENT_EVENTS):
            if "_nick_before" in ev.state and ev.host.lower() in guild.me.nick.lower():
                old = guild.me.nick
                await guild.me.edit(nick=ev.state["_nick_before"])
                logger.info("Restored the bot's nickname to %r (was %r)", ev.state["_nick_before"], old)
                return

    async def start_now(self, channel_id: int, format_name: str | None = None, guest: dict | None = None) -> Event | None:
        async with self._lock(channel_id):
            ev = self.active(channel_id)
            if ev:
                await self._end(ev, settle=False)
            return await self._start(channel_id, self._now().date().isoformat(), format_name, guest)

    async def end_now(self, channel_id: int) -> bool:
        async with self._lock(channel_id):
            ev = self.active(channel_id)
            if ev is None:
                return False
            await self._end(ev, settle=True)
            return True

    # --- Discord input ---------------------------------------------------

    async def handle_message(self, message: discord.Message) -> None:
        channel_id = message.channel.id
        if channel_id not in self.cfg.event_channel_ids:
            return
        ev = self.active(channel_id)
        if ev is None or message.id == ev.sticky_message_id:
            return
        sticky = self._sticky.setdefault(channel_id, _Sticky())
        sticky.since += 1
        if message.author.bot:
            return
        at = message.created_at.timestamp() if getattr(message, "created_at", None) else _time.time()
        incoming = Incoming(message.author.id, message.author.display_name, message.content, at)
        outcome = FORMATS[ev.format_name].on_message(ev, incoming)
        self._changed(ev, outcome)
        await self._act(ev, message.channel, outcome, message)

        pet = self.creature_state(channel_id)
        if pet is not None:
            pet_outcome = creature.on_message(pet, incoming, self._now().hour)
            if pet_outcome.changed:
                self.store.save_creature(channel_id, pet)
                sticky.dirty = True
                sticky.bump = sticky.bump or pet_outcome.bump
            await self._act(ev, message.channel, pet_outcome, message)

    async def handle_reaction(self, channel_id: int, message_id: int, user_id: int, user_name: str, emoji: str) -> None:
        if channel_id not in self.cfg.event_channel_ids:
            return
        ev = self.active(channel_id)
        if ev is None:
            return
        outcome = FORMATS[ev.format_name].on_reaction(ev, ReactionIn(user_id, user_name, message_id, emoji))
        self._changed(ev, outcome)
        channel = await self._channel(channel_id)
        if channel is not None:
            await self._act(ev, channel, outcome, channel.get_partial_message(message_id))

    async def handle_interaction(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id", "")
        if not custom_id.startswith(BUTTON_PREFIX):
            return False
        channel_id = interaction.channel_id
        ev = self.active(channel_id) if channel_id in self.cfg.event_channel_ids else None
        if ev is None:
            await interaction.response.send_message("This event is over.", ephemeral=True)
            return True
        fmt = FORMATS[ev.format_name]
        at = interaction.created_at.timestamp() if getattr(interaction, "created_at", None) else _time.time()
        press = Press(interaction.user.id, interaction.user.display_name, custom_id[len(BUTTON_PREFIX):], at)
        result = fmt.on_button(ev, press, self._rng)
        outcome = result.outcome
        private = result.private if result.private and self._may_tell(interaction.user.id, at) else None
        if not outcome.changed:
            if private:
                await interaction.response.send_message(private, ephemeral=True)
            else:
                await interaction.response.defer()
            return True
        self.store.save(ev)
        sticky = self._sticky.setdefault(channel_id, _Sticky())
        if interaction.message is not None and interaction.message.id == ev.sticky_message_id:
            body, shown = self._panel(ev)
            await interaction.response.edit_message(**body, view=self._view(ev))
            sticky.shown = shown
        else:
            await interaction.response.defer()
            sticky.dirty = True
        if private:
            await interaction.followup.send(private, ephemeral=True)
        await self._act(ev, interaction.channel, outcome)
        return True

    # --- internals -------------------------------------------------------

    def _lock(self, channel_id: int) -> asyncio.Lock:
        return self._locks.setdefault(channel_id, asyncio.Lock())

    def _may_tell(self, user_id: int, at: float) -> bool:
        """Private replies pile up in the presser's view, so allow one per person every so often."""
        if at - self._told.get(user_id, float("-inf")) < PRIVATE_REPLY_SECONDS:
            return False
        self._told[user_id] = at
        return True

    def _changed(self, ev: Event, outcome: Outcome) -> None:
        sticky = self._sticky.setdefault(ev.channel_id, _Sticky())
        if outcome.changed:
            self.store.save(ev)
            sticky.dirty = True
        if outcome.bump:
            sticky.bump = True

    async def _act(self, ev: Event, channel, outcome: Outcome, message=None) -> None:
        reference = message if outcome.reply else None
        if outcome.react and message is not None:
            try:
                await message.add_reaction(outcome.react)
            except discord.HTTPException as exc:
                logger.warning("Couldn't react in %s: %s", ev.channel_id, exc)
        try:
            if outcome.announce:
                await channel.send(outcome.announce, allowed_mentions=NO_MENTIONS)
            if outcome.say:
                await self._say(channel, guest_of(ev), outcome.say, reference)
        except discord.HTTPException:
            logger.exception("Couldn't post event message in %s", ev.channel_id)
        if outcome.improvise and self.voice is not None:
            task = asyncio.create_task(self.voice.improvise(channel, guest_of(ev), outcome.improvise, reference))
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def _say(self, channel, guest: dict, text: str, reference=None) -> None:
        if self.voice is not None:
            await self.voice.say(channel, guest, text, reference)
        else:
            await channel.send(f"**{guest['name']}:** {text}", reference=reference, allowed_mentions=NO_MENTIONS)

    def _recent_hosts(self, channel_id: int) -> list[str]:
        # December visitors don't count, so the regular rotation picks up in January where it stopped
        # (Grinch and Scrooge are in both lists and would otherwise move everyone's place).
        return [e.host for e in self.store.recent(channel_id, ROTATION_LOOKBACK)
                if (e.script.get("character") or {}).get("season") != "december"]

    def _december_guest(self, channel_id: int, now: datetime) -> dict | None:
        """In December (live switch on), the scheduled channel's host is that day's December visitor."""
        if self.cfg.is_test_only(channel_id) or not december_mode.in_december(now):
            return None
        guest = event_cast.december_guest(str(now.day), directory=self._roster_dir)
        if guest is None:
            logger.warning("No December visitor could be loaded for day %s; using the regular rotation", now.day)
        return guest

    def _cast(self, channel_id: int) -> dict:
        guest = event_cast.next_guest(self._roster(), self._recent_hosts(channel_id), self._roster_dir)
        if guest:
            return guest
        logger.warning("No roster guest could be loaded; using a generated stand-in")
        used = event_cast.used_names(self.store.all_guests()) | self._reserved_names()
        return event_cast.fallback_character(self._rng, used)

    async def _prep(self, channel, now: datetime) -> dict:
        if not any(f.needs_history for f in FORMATS.values()):
            return {}
        today_start = datetime.combine(now.date(), time(0), tzinfo=self.cfg.timezone)
        history = []
        try:
            async for m in channel.history(after=today_start - timedelta(days=1), before=today_start,
                                           limit=HISTORY_LIMIT, oldest_first=True):
                if m.author.bot or len(m.content.split()) < 3:
                    continue
                history.append({
                    "id": m.id, "author_id": m.author.id, "author": m.author.display_name,
                    "content": m.content, "hour": m.created_at.astimezone(self.cfg.timezone).hour,
                })
        except discord.HTTPException as exc:
            logger.warning("Couldn't read yesterday's messages in %s: %s", channel.id, exc)
        guild = getattr(channel, "guild", None)
        jump = f"https://discord.com/channels/{guild.id}/{channel.id}/" if guild is not None else ""
        return {"history": history, "jump_base": jump}

    async def _write_script(self, fmt: Format, guest: dict, script: dict, recent_scripts: list[dict]) -> dict:
        host = guest["name"]
        if self.voice is None:
            return script
        prompt = fmt.ai_prompt(host, guest["profile"], script, recent_scripts)
        if prompt is None:
            return script
        for attempt in range(1, AI_ATTEMPTS + 1):
            try:
                written = fmt.apply_ai(script, parse_json_object(await self.voice.write(prompt)))
                return {**script, **written, "source": "ai"}
            except Exception as exc:
                logger.warning("AI script for %s by %s unusable (attempt %d): %s", fmt.name, host, attempt, exc)
        return {**script, "source": "backup"}

    async def _start(self, channel_id: int, day: str, format_name: str | None = None,
                     chosen_guest: dict | None = None) -> Event | None:
        channel = await self._channel(channel_id)
        if channel is None:
            return None
        now = self._now()
        prep = await self._prep(channel, now)
        recent = self.store.recent(channel_id, RECENT_EVENTS)
        if format_name:
            fmt = FORMATS[format_name]
            if not fmt.available(prep):
                logger.warning("%s can't run in %s today", fmt.name, channel_id)
                return None
        else:
            on = [f for f in FORMATS.values() if f.available(prep) and f.name not in self.cfg.disabled_formats]
            if not on:
                logger.warning("Every event format is turned off or unavailable in %s", channel_id)
                return None
            fmt = pick_format(recent, self._rng, on)
        guest = chosen_guest or self._december_guest(channel_id, now) or self._cast(channel_id)
        host = guest["name"]
        recent_scripts = [e.script for e in recent if e.format_name == fmt.name]
        season = guest.get("season")  # "december" for a December visitor: winter-themed event content
        script = fmt.make_script(host, self._rng, recent_scripts, {**prep, "season": season})
        if season:
            script = {**script, "season": season}
        script = {**await self._write_script(fmt, guest, script, recent_scripts), "character": guest}
        ev = self.store.create(channel_id, day, fmt.name, host, script, fmt.initial_state(script, now.timestamp()))
        self._active[channel_id] = ev
        self._sticky[channel_id] = _Sticky()
        pet = self.creature_state(channel_id)
        if pet is not None:
            creature.new_day(pet, day, self._rng)
            self.store.save_creature(channel_id, pet)
        logger.info("Started %s in %s with guest %s (%s guest, %s script)", fmt.name, channel_id, host,
                    guest.get("source"), script.get("source"))
        opening = fmt.opening(ev)
        if opening:
            try:
                await self._say(channel, guest, opening)
            except discord.HTTPException:
                logger.exception("Couldn't post opening line in %s", channel_id)
        await self._repost(ev, channel, initial=True)
        return ev

    async def _check_watched(self, ev: Event, channel, force: bool = False) -> None:
        """Every so often, make sure the message an event depends on (the hidden key's) still exists."""
        fmt = FORMATS[ev.format_name]
        message_id = fmt.watched_message(ev)
        if message_id is None:
            return
        now = self._clock()
        if not force and now - self._watched_at.get(ev.id, float("-inf")) < WATCH_SECONDS:
            return
        self._watched_at[ev.id] = now
        try:
            await channel.fetch_message(message_id)
        except discord.NotFound:
            logger.info("Event %s: watched message %s was deleted", ev.id, message_id)
            outcome = fmt.on_message_missing(ev)
            self._changed(ev, outcome)
            await self._act(ev, channel, outcome)
        except discord.HTTPException as exc:
            logger.warning("Couldn't check message %s in %s: %s", message_id, ev.channel_id, exc)

    async def _end(self, ev: Event, settle: bool) -> None:
        channel = await self._channel(ev.channel_id)
        if channel is not None:
            await self._check_watched(ev, channel, force=True)
        sticky_id = ev.sticky_message_id
        ev.sticky_message_id = None
        self.store.end(ev)
        self._active[ev.channel_id] = None
        self._sticky.pop(ev.channel_id, None)
        recap = FORMATS[ev.format_name].recap(ev)
        pet = self.creature_state(ev.channel_id)
        if settle and pet is not None:
            line = creature.end_day(pet)
            self.store.save_creature(ev.channel_id, pet)
            if line:
                recap += "\n" + line
        logger.info("Ended %s in %s", ev.format_name, ev.channel_id)
        if channel is not None:
            if sticky_id:
                await self._delete(channel, sticky_id)
            try:
                await channel.send(recap, allowed_mentions=NO_MENTIONS)
            except discord.HTTPException:
                logger.exception("Couldn't post recap in %s", ev.channel_id)

    async def _refresh_sticky(self, ev: Event) -> None:
        channel = await self._channel(ev.channel_id)
        if channel is None:
            return
        sticky = self._sticky.setdefault(ev.channel_id, _Sticky())
        now = self._clock()
        # Instructions are posted once at event start. Progress and clues edit
        # that message; conversation, urgent updates and restarts never repost it.
        sticky.bump = False
        if ev.sticky_message_id is None:
            return
        if not sticky.dirty or now - sticky.last_edit < EDIT_INTERVAL_SECONDS:
            return
        sticky.dirty = False
        body, shown = self._panel(ev)
        if shown == sticky.shown:
            return
        sticky.last_edit = now
        try:
            await channel.get_partial_message(ev.sticky_message_id).edit(**body, view=self._view(ev))
            sticky.shown = shown
        except discord.NotFound:
            await self._repost(ev, channel)
        except discord.HTTPException as exc:
            logger.warning("Couldn't update event panel in %s: %s", ev.channel_id, exc)

    async def _repost(self, ev: Event, channel, *, initial: bool = False) -> None:
        if not initial:
            return
        sticky = self._sticky.setdefault(ev.channel_id, _Sticky())
        if ev.sticky_message_id:
            await self._delete(channel, ev.sticky_message_id)
            ev.sticky_message_id = None
        body, shown = self._panel(ev)
        try:
            message = await channel.send(**body, view=self._view(ev), allowed_mentions=NO_MENTIONS)
        except discord.Forbidden as exc:
            if ev.channel_id in self._text_panels:
                logger.error("Can't post in event channel %s at all: %s", ev.channel_id, exc)
                self.store.save(ev)
                return
            logger.warning("Embeds refused in %s (give the bot Embed Links); posting the panel as text", ev.channel_id)
            self._text_panels.add(ev.channel_id)
            await self._repost(ev, channel, initial=initial)
            return
        except discord.HTTPException:
            logger.exception("Couldn't post event panel in %s", ev.channel_id)
            self.store.save(ev)
            return
        ev.sticky_message_id = message.id
        sticky.since = 0
        sticky.last_post = sticky.last_edit = self._clock()
        sticky.dirty = sticky.bump = False
        sticky.shown = shown
        self.store.save(ev)

    def _panel(self, ev: Event) -> tuple[dict, object]:
        """Message body for the panel, plus a value to tell whether it changed since last shown."""
        embed = self._embed(ev)
        if ev.channel_id not in self._text_panels:
            return {"embed": embed, "content": None}, embed.to_dict()
        text = panel_text(embed)
        return {"content": text, "embed": None}, text

    def _embed(self, ev: Event) -> discord.Embed:
        panel = FORMATS[ev.format_name].panel(ev)
        embed = discord.Embed(title=panel.title, description=panel.description, color=panel.color)
        for name, value in panel.fields:
            embed.add_field(name=name, value=value, inline=True)
        pet = self.creature_state(ev.channel_id)
        if pet is not None:
            name, value = creature.panel_field(pet)
            embed.add_field(name=name, value=value, inline=False)
        embed.set_footer(text=f"Hosted by {ev.host} · ends {self._close_label()}")
        return embed

    def _view(self, ev: Event) -> discord.ui.View:
        view = _PanelView(timeout=None)
        for button in FORMATS[ev.format_name].buttons(ev):
            view.add_item(discord.ui.Button(
                custom_id=f"{BUTTON_PREFIX}{button.action}", label=button.label, emoji=button.emoji,
                style=_STYLES.get(button.style, discord.ButtonStyle.secondary),
            ))
        return view

    def _close_label(self) -> str:
        zone = self._now().tzname()
        close = self.cfg.close_time
        if close is None:
            return f"at midnight {zone}"
        hour = close.hour % 12 or 12
        return f"at {hour}:{close.minute:02d} {'AM' if close.hour < 12 else 'PM'} {zone}"

    async def _channel(self, channel_id: int):
        channel = self.client.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.client.fetch_channel(channel_id)
            except discord.HTTPException as exc:
                logger.warning("Can't reach event channel %s: %s", channel_id, exc)
                return None
        return channel

    async def _delete(self, channel, message_id: int) -> None:
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.HTTPException:
            pass


def build_command_group(engine: EventEngine) -> app_commands.Group:
    group = app_commands.Group(
        name="event",
        description="Daily events",
        default_permissions=discord.Permissions(manage_guild=True),
        guild_only=True,
    )

    async def refuse(interaction: discord.Interaction) -> bool:
        """Turn away anyone who isn't an event admin, or a channel without events. True if refused."""
        if not engine.is_admin(interaction.user):
            await interaction.response.send_message("Only the event admin can use these commands.", ephemeral=True)
            return True
        if interaction.channel_id not in engine.cfg.event_channel_ids:
            await interaction.response.send_message("Daily events aren't set up in this channel.", ephemeral=True)
            return True
        return False

    @group.command(name="start", description="End this channel's current event and start a new one now.")
    @app_commands.describe(kind="Which event to run (random if left empty; ones marked off still work for testing)")
    @app_commands.choices(kind=[
        app_commands.Choice(name=f.label + (" (off)" if f.name in engine.cfg.disabled_formats else ""), value=f.name)
        for f in FORMATS.values()
    ])
    async def start(interaction: discord.Interaction, kind: app_commands.Choice[str] | None = None) -> None:
        if await refuse(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        ev = await engine.start_now(interaction.channel_id, kind.value if kind else None)
        if ev:
            text = (f"Started **{FORMATS[ev.format_name].label}**, hosted by **{ev.host}** "
                    f"({'AI-written' if ev.script.get('source') == 'ai' else 'backup'} script).")
        elif kind and kind.value == "hidden_key":
            text = "Hidden key needs at least 10 messages from yesterday in this channel."
        else:
            text = "Couldn't start an event. Check the bot logs."
        await interaction.followup.send(text, ephemeral=True)

    @group.command(name="december", description="December test channel only: start an event hosted by a December visitor.")
    @app_commands.describe(
        guest="Which visitor: pick one, or type a day number like 25",
        kind="Which event to run (random if left empty)",
    )
    @app_commands.choices(kind=[app_commands.Choice(name=f.label, value=f.name) for f in FORMATS.values()])
    async def december(interaction: discord.Interaction, guest: str, kind: app_commands.Choice[str] | None = None) -> None:
        if await refuse(interaction):
            return
        if not engine.cfg.is_test_only(interaction.channel_id):
            await interaction.response.send_message(
                "December visitors only work in the December test channel for now.", ephemeral=True)
            return
        chosen = await asyncio.to_thread(event_cast.december_guest, guest)
        if chosen is None:
            await interaction.response.send_message(
                "I couldn't find that visitor. Pick one from the list, or type a day number from 1 to 31 "
                "(`/event guests` shows the whole schedule).", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ev = await engine.start_now(interaction.channel_id, kind.value if kind else None, chosen)
        if ev:
            text = (f"Started **{FORMATS[ev.format_name].label}** with **{chosen['name']}** "
                    f"({chosen.get('title', '')}, December {chosen['day']}). "
                    f"{'AI-written' if ev.script.get('source') == 'ai' else 'Backup'} script.")
        elif kind and kind.value == "hidden_key":
            text = "Hidden key needs at least 10 messages from yesterday in this channel."
        else:
            text = "Couldn't start an event. Check the bot logs."
        await interaction.followup.send(text, ephemeral=True)

    @december.autocomplete("guest")
    async def december_guests(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        needle = current.strip().lower()
        choices = []
        for entry in event_cast.load_december():
            label = f"Dec {entry['day']} · {entry['name']} {entry.get('title', '')}".strip()
            if not needle or needle in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=str(entry["day"])))
        return choices[:25]

    @group.command(name="status", description="Privately show what's running, the schedule, the panel and the creature.")
    async def status(interaction: discord.Interaction) -> None:
        if await refuse(interaction):
            return
        await interaction.response.send_message(engine.status_text(interaction.channel_id), ephemeral=True)

    @group.command(name="guests", description="Privately list the guest roster and past guests.")
    async def guests(interaction: discord.Interaction) -> None:
        if await refuse(interaction):
            return
        await interaction.response.send_message(engine.guests_text(interaction.channel_id), ephemeral=True)

    @group.command(name="debug", description="Privately show today's hidden answers (key, secret, weakness).")
    async def debug(interaction: discord.Interaction) -> None:
        if await refuse(interaction):
            return
        await interaction.response.send_message(engine.debug_text(interaction.channel_id), ephemeral=True)

    @group.command(name="end", description="End this channel's event now and post the recap.")
    async def end(interaction: discord.Interaction) -> None:
        if await refuse(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        ended = await engine.end_now(interaction.channel_id)
        await interaction.followup.send("Event ended." if ended else "No event is running here.", ephemeral=True)

    return group
