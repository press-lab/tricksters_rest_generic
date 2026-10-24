"""Daily events: when each day's event starts and ends, the panel kept at the bottom
of the channel, buttons and reactions, the channel creature, the bot's nickname and
status, and the /event commands.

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
STATUS_REFRESH_SECONDS = 300
RECENT_EVENTS = 30
HISTORY_LIMIT = 1000
AI_ATTEMPTS = 2
NO_MENTIONS = discord.AllowedMentions.none()
_STYLES = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


class Voice(Protocol):
    """How events reach the characters and the AI; bot.py provides the real one."""

    def profile(self, host: str) -> str: ...

    async def write(self, prompt: str) -> str: ...

    async def say(self, channel, host: str, text: str, reference=None) -> None: ...

    async def improvise(self, channel, host: str, instruction: str, reference=None) -> None: ...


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
    host_cooldown_days: int
    creature: bool = True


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
        open_time=_parse_time(raw.get("open_time", "09:00")),
        close_time=_parse_time(raw.get("close_time")),
        database_path=BASE_DIR / str(raw.get("database_file", "events.sqlite3")),
        sticky_min_messages=int(raw.get("sticky_min_messages", 6)),
        sticky_cooldown_seconds=float(raw.get("sticky_cooldown_seconds", 120)),
        host_cooldown_days=int(raw.get("host_cooldown_days", 7)),
        creature=bool(raw.get("creature", True)),
    )


CONFIG = load_events_config(load_bot_config().get("events", {}))


def in_window(now: datetime, cfg: EventsConfig) -> bool:
    t = now.time()
    return t >= cfg.open_time and (cfg.close_time is None or t < cfg.close_time)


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


def pick_host(candidates: list[str], recent: list[Event], rng: random.Random, cooldown: int) -> str:
    used = {e.host for e in recent[:cooldown]}
    return rng.choice([c for c in candidates if c not in used] or candidates)


def default_hosts(channel_id: int) -> list[str]:
    from config import settings
    import trivia_host

    return [
        p.name for p in settings.personalities
        if not p.hidden and not p.trigger_users and not trivia_host.is_host(p)
        and trivia_host.allowed_here(p, channel_id)
    ]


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
    shown: dict | None = None


class EventEngine:
    def __init__(
        self,
        client: discord.Client,
        cfg: EventsConfig,
        store: EventStore,
        *,
        voice: Voice | None = None,
        hosts: Callable[[int], list[str]] = default_hosts,
        now: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] = _time.monotonic,
    ) -> None:
        self.client = client
        self.cfg = cfg
        self.store = store
        self.voice = voice
        self._hosts = hosts
        self._now = now or (lambda: datetime.now(cfg.timezone))
        self._rng = rng or random.Random()
        self._clock = clock
        self._active: dict[int, Event | None] = {}
        self._creatures: dict[int, dict] = {}
        self._sticky: dict[int, _Sticky] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._background: set[asyncio.Task] = set()
        self._presence_for: int | None = None
        self._presence_text: str | None = None
        self._presence_at = 0.0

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
        if not self.cfg.creature:
            return None
        if channel_id not in self._creatures:
            state = self.store.creature(channel_id)
            if state is None:
                state = creature.hatch(self._rng)
                self.store.save_creature(channel_id, state)
            self._creatures[channel_id] = state
        return self._creatures[channel_id]

    def character_context(self, channel_id: int | None, character: str) -> str | None:
        """Event facts for a character speaking in this channel, added to its prompt."""
        if channel_id not in self.cfg.channel_ids:
            return None
        ev = self.active(channel_id)
        if ev is None:
            return None
        return FORMATS[ev.format_name].character_context(ev, character)

    # --- schedule --------------------------------------------------------

    async def run(self) -> None:
        await self.client.wait_until_ready()
        logger.info("Daily events running in channels %s", list(self.cfg.channel_ids))
        while True:
            for channel_id in self.cfg.channel_ids:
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
            if ev is None and in_window(now, self.cfg) and self.store.for_day(channel_id, day) is None:
                ev = await self._start(channel_id, day)
            if ev:
                outcome = FORMATS[ev.format_name].on_tick(ev, now)
                self._changed(ev, outcome)
                channel = await self._channel(channel_id)
                if channel is not None:
                    await self._act(ev, channel, outcome)
                await self._sync_presence(ev)
                await self._refresh_sticky(ev)

    async def start_now(self, channel_id: int, format_name: str | None = None) -> Event | None:
        async with self._lock(channel_id):
            ev = self.active(channel_id)
            if ev:
                await self._end(ev, settle=False)
            return await self._start(channel_id, self._now().date().isoformat(), format_name)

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
        if channel_id not in self.cfg.channel_ids:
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
            await self._act(ev, message.channel, pet_outcome, message)

    async def handle_reaction(self, channel_id: int, message_id: int, user_id: int, user_name: str, emoji: str) -> None:
        if channel_id not in self.cfg.channel_ids:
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
        ev = self.active(channel_id) if channel_id in self.cfg.channel_ids else None
        if ev is None:
            await interaction.response.send_message("This event is over.", ephemeral=True)
            return True
        fmt = FORMATS[ev.format_name]
        at = interaction.created_at.timestamp() if getattr(interaction, "created_at", None) else _time.time()
        press = Press(interaction.user.id, interaction.user.display_name, custom_id[len(BUTTON_PREFIX):], at)
        result = fmt.on_button(ev, press, self._rng)
        outcome = result.outcome
        if not outcome.changed:
            await interaction.response.send_message(result.private or "Nothing happened.", ephemeral=True)
            return True
        self.store.save(ev)
        sticky = self._sticky.setdefault(channel_id, _Sticky())
        if interaction.message is not None and interaction.message.id == ev.sticky_message_id:
            embed = self._embed(ev)
            await interaction.response.edit_message(embed=embed, view=self._view(ev))
            sticky.shown = embed.to_dict()
        else:
            await interaction.response.defer()
            sticky.dirty = True
        if result.private:
            await interaction.followup.send(result.private, ephemeral=True)
        await self._act(ev, interaction.channel, outcome)
        return True

    # --- internals -------------------------------------------------------

    def _lock(self, channel_id: int) -> asyncio.Lock:
        return self._locks.setdefault(channel_id, asyncio.Lock())

    def _changed(self, ev: Event, outcome: Outcome) -> None:
        if outcome.changed:
            self.store.save(ev)
            self._sticky.setdefault(ev.channel_id, _Sticky()).dirty = True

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
                await self._say(channel, ev.host, outcome.say, reference)
        except discord.HTTPException:
            logger.exception("Couldn't post event message in %s", ev.channel_id)
        if outcome.improvise and self.voice is not None:
            task = asyncio.create_task(self.voice.improvise(channel, ev.host, outcome.improvise, reference))
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def _say(self, channel, host: str, text: str, reference=None) -> None:
        if self.voice is not None:
            await self.voice.say(channel, host, text, reference)
        else:
            await channel.send(f"**{host}:** {text}", reference=reference, allowed_mentions=NO_MENTIONS)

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

    async def _write_script(self, fmt: Format, host: str, script: dict, recent_scripts: list[dict]) -> dict:
        if self.voice is None:
            return script
        prompt = fmt.ai_prompt(host, self.voice.profile(host), script, recent_scripts)
        if prompt is None:
            return script
        for attempt in range(1, AI_ATTEMPTS + 1):
            try:
                written = fmt.apply_ai(script, parse_json_object(await self.voice.write(prompt)))
                return {**script, **written, "source": "ai"}
            except Exception as exc:
                logger.warning("AI script for %s by %s unusable (attempt %d): %s", fmt.name, host, attempt, exc)
        return {**script, "source": "backup"}

    async def _start(self, channel_id: int, day: str, format_name: str | None = None) -> Event | None:
        channel = await self._channel(channel_id)
        if channel is None:
            return None
        hosts = self._hosts(channel_id)
        if not hosts:
            logger.warning("No characters can host events in %s", channel_id)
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
            fmt = pick_format(recent, self._rng, [f for f in FORMATS.values() if f.available(prep)])
        host = pick_host(hosts, recent, self._rng, self.cfg.host_cooldown_days)
        recent_scripts = [e.script for e in recent if e.format_name == fmt.name]
        script = fmt.make_script(host, self._rng, recent_scripts, prep)
        script = await self._write_script(fmt, host, script, recent_scripts)
        ev = self.store.create(channel_id, day, fmt.name, host, script, fmt.initial_state(script, now.timestamp()))
        self._active[channel_id] = ev
        self._sticky[channel_id] = _Sticky()
        pet = self.creature_state(channel_id)
        if pet is not None:
            creature.new_day(pet, day, self._rng)
            self.store.save_creature(channel_id, pet)
        logger.info("Started %s in %s hosted by %s (%s script)", fmt.name, channel_id, host, script.get("source"))
        await self._sync_presence(ev)
        opening = fmt.opening(ev)
        if opening:
            try:
                await self._say(channel, host, opening)
            except discord.HTTPException:
                logger.exception("Couldn't post opening line in %s", channel_id)
        await self._repost(ev, channel)
        return ev

    async def _end(self, ev: Event, settle: bool) -> None:
        channel = await self._channel(ev.channel_id)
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
        await self._clear_presence(ev, channel)

    async def _refresh_sticky(self, ev: Event) -> None:
        channel = await self._channel(ev.channel_id)
        if channel is None:
            return
        sticky = self._sticky.setdefault(ev.channel_id, _Sticky())
        now = self._clock()
        buried = (
            sticky.since >= self.cfg.sticky_min_messages
            and now - sticky.last_post >= self.cfg.sticky_cooldown_seconds
        )
        if ev.sticky_message_id is None or buried:
            await self._repost(ev, channel)
            return
        if not sticky.dirty or now - sticky.last_edit < EDIT_INTERVAL_SECONDS:
            return
        sticky.dirty = False
        embed = self._embed(ev)
        if embed.to_dict() == sticky.shown:
            return
        sticky.last_edit = now
        try:
            await channel.get_partial_message(ev.sticky_message_id).edit(embed=embed, view=self._view(ev))
            sticky.shown = embed.to_dict()
        except discord.NotFound:
            await self._repost(ev, channel)
        except discord.HTTPException as exc:
            logger.warning("Couldn't update event panel in %s: %s", ev.channel_id, exc)

    async def _repost(self, ev: Event, channel) -> None:
        sticky = self._sticky.setdefault(ev.channel_id, _Sticky())
        if ev.sticky_message_id:
            await self._delete(channel, ev.sticky_message_id)
            ev.sticky_message_id = None
        embed = self._embed(ev)
        try:
            message = await channel.send(embed=embed, view=self._view(ev), allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            logger.exception("Couldn't post event panel in %s", ev.channel_id)
            self.store.save(ev)
            return
        ev.sticky_message_id = message.id
        sticky.since = 0
        sticky.last_post = sticky.last_edit = self._clock()
        sticky.dirty = False
        sticky.shown = embed.to_dict()
        self.store.save(ev)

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

    def _is_primary(self, ev: Event) -> bool:
        # One bot account has one status everywhere, so only the first channel sets it.
        return bool(self.cfg.channel_ids) and ev.channel_id == self.cfg.channel_ids[0]

    async def _sync_presence(self, ev: Event) -> None:
        if not self._is_primary(ev):
            return
        fmt = FORMATS[ev.format_name]
        text = fmt.status_line(ev)[:128]
        new_event = self._presence_for != ev.id
        if not new_event and (text == self._presence_text
                              or self._clock() - self._presence_at < STATUS_REFRESH_SECONDS):
            return
        self._presence_for, self._presence_text, self._presence_at = ev.id, text, self._clock()
        try:
            await self.client.change_presence(activity=discord.CustomActivity(name=text))
        except Exception as exc:
            logger.warning("Couldn't set status: %s", exc)
        if not new_event:
            return
        channel = await self._channel(ev.channel_id)
        guild = getattr(channel, "guild", None)
        if guild is None:
            return
        if "_nick_before" not in ev.state:
            ev.state["_nick_before"] = guild.me.nick
            self.store.save(ev)
        try:
            await guild.me.edit(nick=fmt.nickname(ev)[:32])
        except discord.HTTPException as exc:
            logger.warning("Couldn't change nickname (needs Change Nickname permission): %s", exc)

    async def _clear_presence(self, ev: Event, channel) -> None:
        if not self._is_primary(ev):
            return
        self._presence_for = self._presence_text = None
        try:
            await self.client.change_presence(activity=None)
        except Exception as exc:
            logger.warning("Couldn't clear status: %s", exc)
        guild = getattr(channel, "guild", None)
        if guild is None:
            return
        try:
            await guild.me.edit(nick=ev.state.get("_nick_before"))
        except discord.HTTPException as exc:
            logger.warning("Couldn't restore nickname: %s", exc)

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

    @group.command(name="start", description="End this channel's current event and start a new one now.")
    @app_commands.describe(kind="Which event to run (random if left empty)")
    @app_commands.choices(kind=[app_commands.Choice(name=f.label, value=f.name) for f in FORMATS.values()])
    async def start(interaction: discord.Interaction, kind: app_commands.Choice[str] | None = None) -> None:
        if interaction.channel_id not in engine.cfg.channel_ids:
            await interaction.response.send_message("Daily events aren't set up in this channel.", ephemeral=True)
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

    @group.command(name="end", description="End this channel's event now and post the recap.")
    async def end(interaction: discord.Interaction) -> None:
        if interaction.channel_id not in engine.cfg.channel_ids:
            await interaction.response.send_message("Daily events aren't set up in this channel.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ended = await engine.end_now(interaction.channel_id)
        await interaction.followup.send("Event ended." if ended else "No event is running here.", ephemeral=True)

    return group
