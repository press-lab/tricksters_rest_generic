import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import logging
import random
import re
import time

import discord
from discord import app_commands

from application import Application
from config import Personality, Settings
from conversation import (
    HistoryMessage,
    HistorySource,
    UserIdentity,
    clean_message_content as clean_context_message,
    resolve_mentions,
)
from deterministic import get_deterministic_response
from house_points import (
    HouseMember,
    HousePointTracker,
    format_history as format_point_history,
    format_standings,
    format_weekly_announcement,
)
import lore as lore_module
from language_model import BudgetExhausted
from personality_registry import (
    configured_call_names,
    format_character_response,
)
from terminal_admin import TerminalAdmin


application: Application
settings: Settings
house_point_tracker: HousePointTracker | None
bot: "AskBot"

# Per-channel timestamp of last bot response.
# Used by chaos_chamber_loop to avoid interrupting active conversations.
_last_bot_response: dict[int, float] = {}

# Per chaos-channel timestamp of last user message received IN that channel.
# Only updated by on_message when the message arrives in a configured chaos channel.
# The chaos loop uses this so activity in other channels never resets the chaos timer.
_chaos_last_activity: dict[int, float] = {}

# Per-channel name of the last personality used by chaos chamber, to avoid repeats.
_last_chaos_personality: dict[int, str] = {}


def record_bot_response(channel_id: int) -> None:
    _last_bot_response[channel_id] = time.monotonic()


def record_chaos_activity(channel_id: int) -> None:
    """Record that a user message arrived in a chaos channel. Used by the chaos timer only."""
    _chaos_last_activity[channel_id] = time.monotonic()


def make_lore_source(
    kind: str,
    text: str,
    *,
    channel=None,
    message_id: int | None = None,
    author=None,
) -> lore_module.LoreSource | None:
    text = text.strip()
    if not text:
        return None
    return lore_module.LoreSource.single(
        kind,
        text,
        message_id=message_id,
        channel_id=getattr(channel, "id", None),
        author_id=getattr(author, "id", None),
        author_name=(
            getattr(author, "display_name", None) or str(author)
            if author is not None
            else None
        ),
    )


async def capture_lore_from_source(
    personality: Personality,
    source: lore_module.LoreSource,
) -> None:
    await application.conversations.capture_lore(personality, source)


@asynccontextmanager
async def optional_typing(channel):
    """Show typing when permitted; continue when Discord denies it."""
    typing = channel.typing()
    try:
        await typing.__aenter__()
    except discord.Forbidden:
        logger.warning("Missing permission to show typing in %s", channel_label(channel.id))
        yield
        return

    try:
        yield
    finally:
        await typing.__aexit__(None, None, None)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("discord_ask_bot")

def resolve_house_member(
    personality: Personality,
    user_id: int | None,
) -> HouseMember | None:
    """Resolve character-visible membership through the one shared roster tracker."""
    if application.house_point_tools is None:
        return None
    return application.house_point_tools.resolve_member(personality, user_id)


CHAOS_ALLOWED_MENTIONS = discord.AllowedMentions(
    everyone=False,
    users=True,
    roles=False,
    replied_user=False,
)
USER_ALLOWED_MENTIONS = discord.AllowedMentions(
    everyone=False,
    users=True,
    roles=False,
    replied_user=False,
)


class AskBot(discord.Client):
    def __init__(self, app: Application) -> None:
        self.runtime = app
        intents = discord.Intents.none()
        intents.guilds = True
        intents.messages = True
        intents.guild_messages = True
        intents.message_content = settings.message_content_intent
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        _register_personality_commands(self.tree)
        guild = discord.Object(id=settings.discord_guild_id)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        logger.info("Synced %s command(s) to guild %s", len(synced), settings.discord_guild_id)
        if settings.chaos_chamber_channels:
            for channel_config in settings.chaos_chamber_channels:
                self.loop.create_task(chaos_chamber_loop(channel_config))
        else:
            logger.info("Chaos chamber disabled: no channels configured")
        if house_point_tracker and settings.house_points_announcement_channel_id:
            self.loop.create_task(house_points_rollover_loop())
        elif house_point_tracker:
            logger.warning("House-point Friday announcement disabled: no channel configured")
        self.loop.create_task(
            TerminalAdmin(self.runtime, DiscordAdminOperations()).run()
        )


def _make_personality_cmd(p: Personality, call_name: str | None = None):
    command_name = (call_name or p.name).lower()

    async def handler(interaction: discord.Interaction, message: str) -> None:
        if not is_allowed_channel(interaction.channel_id):
            await interaction.response.send_message("Not enabled in this channel.", ephemeral=True)
            return
        logger.info("/%s from %s: %s", command_name, interaction.user, message)
        await interaction.response.defer(thinking=True)
        active_personality = application.personalities.find(p.name) or p
        response = await get_response(
            message,
            active_personality,
            interaction.channel,
            current_message_id=interaction.id,
            current_author=interaction.user,
            lore_source=make_lore_source(
                "slash_command",
                message,
                channel=interaction.channel,
                message_id=interaction.id,
                author=interaction.user,
            ),
        )
        for chunk in split_discord_message(
            prepare_for_discord(response, active_personality)
        ):
            await interaction.followup.send(chunk, allowed_mentions=USER_ALLOWED_MENTIONS)
        record_bot_response(interaction.channel_id)

    handler.__name__ = command_name
    return app_commands.Command(
        name=command_name,
        description=f"Talk to {p.name}.",
        callback=handler,
    )


def _configured_call_names(p: Personality) -> tuple[str, ...]:
    return configured_call_names(p)


def _register_personality_commands(tree: app_commands.CommandTree) -> None:
    for p in application.personalities.personalities:
        if p.hidden:
            continue
        for call_name in _configured_call_names(p):
            command_name = call_name.lower()
            try:
                tree.add_command(_make_personality_cmd(p, call_name))
                logger.info("Registered /%s slash command for %s", command_name, p.name)
            except Exception:
                logger.exception("Failed to register /%s command for %s", command_name, p.name)


async def on_ready() -> None:
    logger.info("Logged in as %s (%s)", bot.user, bot.user.id if bot.user else "unknown")
    guild = bot.get_guild(settings.discord_guild_id)
    if guild is None:
        logger.warning(
            "Could not restore the Tricksters nickname: guild %s is not cached",
            settings.discord_guild_id,
        )
    elif guild.me is not None and guild.me.display_name != "Tricksters":
        try:
            await guild.me.edit(
                nick="Tricksters",
                reason="Tricksters Rest bot identity",
            )
            logger.info("Set guild bot nickname to Tricksters")
        except discord.Forbidden:
            logger.warning(
                "Could not restore the Tricksters nickname: missing Change Nickname permission"
            )
        except discord.HTTPException:
            logger.exception("Discord rejected the Tricksters nickname update")
    allowed_labels = [channel_label(cid) for cid in sorted(settings.allowed_channel_ids)] or ["all"]
    logger.info("Allowed channels: %s", ", ".join(allowed_labels))
    logger.info("Message Content intent requested: %s", settings.message_content_intent)
    logger.info("Guild message intent active: %s", bot.intents.guild_messages)
    logger.info(
        "Chaos chamber channel IDs: %s",
        [channel.channel_id for channel in settings.chaos_chamber_channels] or "disabled",
    )
    logger.info(
        "Personalities loaded: %s",
        [p.name for p in application.personalities.personalities] or "none",
    )


@app_commands.describe(prompt="What you want to ask")
async def ask(interaction: discord.Interaction, prompt: str) -> None:
    if not is_allowed_channel(interaction.channel_id):
        logger.info("/ask ignored in blocked channel %s from %s", channel_label(interaction.channel_id), interaction.user)
        await interaction.response.send_message(
            "Not enabled in this channel.",
            ephemeral=True,
        )
        return

    if not application.personalities.personalities:
        await interaction.response.send_message("No personalities configured.", ephemeral=True)
        return

    logger.info("/ask from %s: %s", interaction.user, prompt)
    personality, prompt = require_personality_from_prompt(prompt)
    if personality is None:
        det = get_deterministic_response(
            prompt,
            enabled=settings.deterministic_enabled,
            responses=settings.deterministic_responses,
        )
        reply = det if det else get_no_name_message()
        await interaction.response.send_message(reply, ephemeral=False)
        return
    await interaction.response.defer(thinking=True)

    response = await get_response(
        prompt,
        personality,
        interaction.channel,
        current_message_id=interaction.id,
        current_author=interaction.user,
        lore_source=make_lore_source(
            "slash_command",
            prompt,
            channel=interaction.channel,
            message_id=interaction.id,
            author=interaction.user,
        ),
    )

    for chunk in split_discord_message(prepare_for_discord(response, personality)):
        await interaction.followup.send(chunk, allowed_mentions=USER_ALLOWED_MENTIONS)
    record_bot_response(interaction.channel_id)


async def whereami(interaction: discord.Interaction) -> None:
    channel_id = interaction.channel_id
    allowed = is_allowed_channel(channel_id)
    await interaction.response.send_message(
        f"channel_id={channel_id}\nallowed={allowed}",
        ephemeral=True,
    )


async def points_command(interaction: discord.Interaction) -> None:
    if house_point_tracker is None:
        await interaction.response.send_message("House points are disabled.")
        return
    await interaction.response.send_message(
        f"**House points:** {format_standings(house_point_tracker.standings())}"
    )


@app_commands.describe(house="Optional house name", limit="Number of changes to show (1-15)")
async def point_history_command(
    interaction: discord.Interaction,
    house: str | None = None,
    limit: int = 8,
) -> None:
    if house_point_tracker is None:
        await interaction.response.send_message("House points are disabled.")
        return
    try:
        events = house_point_tracker.history(house=house, limit=max(1, min(limit, 8)))
    except ValueError as error:
        await interaction.response.send_message(str(error), ephemeral=True)
        return
    await interaction.response.send_message(format_point_history(events))


@app_commands.describe(house="House whose current total you want explained")
async def points_why_command(interaction: discord.Interaction, house: str) -> None:
    if house_point_tracker is None:
        await interaction.response.send_message("House points are disabled.")
        return
    try:
        explanation = house_point_tracker.explain_house(house)
    except ValueError as error:
        await interaction.response.send_message(str(error), ephemeral=True)
        return
    for chunk in split_discord_message(explanation):
        if interaction.response.is_done():
            await interaction.followup.send(chunk)
        else:
            await interaction.response.send_message(chunk)


async def houses_command(interaction: discord.Interaction) -> None:
    if house_point_tracker is None:
        await interaction.response.send_message("House points are disabled.")
        return
    await interaction.response.send_message(house_point_tracker.format_roster())


async def help_command(interaction: discord.Interaction) -> None:
    names = ", ".join(
        "/".join(_configured_call_names(p))
        for p in application.personalities.personalities
    ) or "none configured"
    await interaction.response.send_message(
        f"**How to call a character:**\n"
        f"Mention the bot followed by a character name: `@Tricksters Krog <your message>`\n\n"
        f"**Available characters:** {names}\n\n"
        f"**No name?** A character is chosen at random.\n"
        f"**Slash command:** `/ask <name and message>`",
        ephemeral=True,
    )


@app_commands.describe(character="Which character to summon (optional, random if omitted)")
async def chaos(interaction: discord.Interaction, character: str | None = None) -> None:
    if not is_allowed_channel(interaction.channel_id):
        logger.info("/chaos ignored in blocked channel %s from %s", channel_label(interaction.channel_id), interaction.user)
        await interaction.response.send_message(
            "Not enabled in this channel.",
            ephemeral=True,
        )
        return

    channel_config = get_chaos_channel_config(interaction.channel_id)
    if not settings.chaos_chamber_channels:
        await interaction.response.send_message(
            "Chaos chamber is disabled until a channel is configured in `bot_config.toml`.",
            ephemeral=True,
        )
        return

    if channel_config is None:
        await interaction.response.send_message(
            "This ritual only works inside the configured chaos chamber.",
            ephemeral=True,
        )
        return

    if character is not None and find_personality_by_name(character) is None:
        names = ", ".join(p.name for p in application.personalities.personalities)
        await interaction.response.send_message(
            f"Unknown character {character!r}. Available: {names}",
            ephemeral=True,
        )
        return

    logger.info("/chaos triggered by %s in %s (character: %s)", interaction.user, channel_label(interaction.channel_id), character or "random")
    await interaction.response.defer(thinking=True)
    response, chaos_personality = await get_chaos_chamber_response(interaction.channel, character_name=character)

    for chunk in split_discord_message(prepare_for_discord(response, chaos_personality)):
        await interaction.followup.send(chunk, allowed_mentions=CHAOS_ALLOWED_MENTIONS)


async def on_message(message: discord.Message) -> None:
    if message.author.bot or bot.user is None:
        return

    logger.info("Message seen in %s from %s", channel_label(message.channel.id), message.author)

    if not is_allowed_channel(message.channel.id):
        logger.info("Message ignored in blocked channel %s", channel_label(message.channel.id))
        return

    if not settings.respond_to_mentions:
        return

    was_mentioned = bot.user in message.mentions
    if not was_mentioned:
        logger.info("Message ignored because bot was not mentioned")
        return

    if not application.personalities.personalities:
        logger.warning("No personalities configured — ignoring mention")
        return

    prompt = clean_mention_prompt(message.content)

    # Fetch reply reference early — needed to infer personality from a replied-to bot message
    ref_content: str | None = None
    ref_author_name: str | None = None
    ref_msg: discord.Message | None = None
    if message.reference and message.reference.message_id:
        try:
            ref_msg = await message.channel.fetch_message(message.reference.message_id)
        except Exception:
            logger.exception("Failed to fetch reply reference")

    # Which character (if any) is this message a reply to?
    replied_personality: Personality | None = None
    if ref_msg is not None and bot.user is not None and ref_msg.author.id == bot.user.id:
        replied_personality = _personality_from_bot_message(ref_msg.content)

    # Routing precedence:
    #   1. An explicit leading name ("Krog ...") is a direct address and always wins.
    #   2. Otherwise, when replying to a character's message, stay with that character —
    #      even if another character's name appears mid-sentence (the user is talking
    #      ABOUT them, not TO them).
    #   3. Otherwise, fall back to the first character name found anywhere in the message.
    leading_personality, leading_remaining = leading_personality_from_prompt(prompt)
    if leading_personality is not None:
        personality, prompt = leading_personality, leading_remaining
    elif replied_personality is not None:
        personality = replied_personality
        logger.info("Routing to replied-to character %s", personality.name)
    else:
        personality, prompt = require_personality_from_prompt(prompt)

    if personality is None:
        # Check deterministic patterns before falling back to the no-name message.
        # Deterministic responses are generic bot-level answers and should never
        # override a named character — so this is the only place they fire.
        det = get_deterministic_response(
            prompt,
            enabled=settings.deterministic_enabled,
            responses=settings.deterministic_responses,
        )
        reply = det if det else get_no_name_message()
        await message.channel.send(reply, reference=message, allowed_mentions=USER_ALLOWED_MENTIONS)
        return

    # Resolve member mentions after personality routing so a named target
    # cannot be mistaken for the character being selected.
    prompt = resolve_discord_mentions(
        prompt,
        message.mentions,
        bot_user_id=bot.user.id,
    )
    current_user_lore_text = prompt.strip()

    # Trigger-user gate: if the personality has a restricted user list, silently ignore others
    if personality.trigger_users:
        author_id = str(message.author.id)
        author_name = message.author.display_name.lower()
        allowed = any(
            t == author_id or t.lower() == author_name
            for t in personality.trigger_users
        )
        if not allowed:
            logger.info(
                "%s is not in trigger_users for %s — ignoring",
                message.author.display_name, personality.name,
            )
            return

    # Ignore-chance gate: randomly skip 1-in-N calls
    if personality.ignore_chance > 1 and random.randint(1, personality.ignore_chance) == 1:
        logger.info("%s ignore_chance fired — silently ignoring call", personality.name)
        return

    # Process reply reference content for context annotation
    if ref_msg is not None:
        raw = clean_message_content(
            resolve_discord_mentions(
                ref_msg.content,
                ref_msg.mentions,
                bot_user_id=bot.user.id if bot.user else None,
            )
        ) or None
        if raw:
            # Strip display label (e.g. "**Goblin:** ") added before sending
            raw = re.sub(r"^\*{0,2}\w[\w\s]*:\*{0,2}\s*", "", raw)
            ref_content = raw or None
            ref_author_name = ref_msg.author.display_name

    if not prompt:
        if ref_content:
            prompt = ref_content
            logger.info("Empty mention — using reply reference as prompt: %s", prompt[:80])
        else:
            prompt = (
                "[The current speaker called your name without adding another message. "
                "Respond directly to the current speaker.]"
            )
    elif ref_content and ref_author_name:
        ref_snippet = ref_content[:100].rstrip() + ("…" if len(ref_content) > 100 else "")
        prompt = f"[replying to {ref_author_name}: \"{ref_snippet}\"]\n{prompt}"

    logger.info(
        "Mention from %s in #%s (personality: %s): %s",
        message.author, message.channel, personality.name, prompt,
    )

    # If this message arrived in a chaos channel, update the chaos-specific activity clock.
    if get_chaos_channel_config(message.channel.id) is not None:
        record_chaos_activity(message.channel.id)

    async with optional_typing(message.channel):
        response = await get_response(
            prompt,
            personality,
            message.channel,
            current_message_id=message.id,
            current_author=message.author,
            lore_source=make_lore_source(
                "discord_message",
                current_user_lore_text,
                channel=message.channel,
                message_id=message.id,
                author=message.author,
            ),
        )

    for chunk in split_discord_message(prepare_for_discord(response, personality)):
        await message.channel.send(chunk, reference=message, allowed_mentions=USER_ALLOWED_MENTIONS)
    record_bot_response(message.channel.id)


# ---------------------------------------------------------------------------
# Personality resolution
# ---------------------------------------------------------------------------

def get_no_name_message() -> str:
    return application.personalities.no_name_message()


def find_personality_by_name(name: str) -> Personality | None:
    return application.personalities.find(name)


def _personality_from_bot_message(content: str) -> Personality | None:
    return application.personalities.from_labeled_response(content)


def resolve_personality(name: str | None, exclude: str | None = None) -> Personality:
    return application.personalities.resolve(name, exclude=exclude)


def parse_personality_from_prompt(prompt: str) -> tuple[Personality, str]:
    return application.personalities.parse_or_resolve(prompt)


def require_personality_from_prompt(prompt: str) -> tuple[Personality | None, str]:
    return application.personalities.parse_required(prompt)


def leading_personality_from_prompt(prompt: str) -> tuple[Personality | None, str]:
    """If the prompt's first word is a character name, return it and the remaining text.

    This is a direct address ("Krog, back me up") and is treated as a deliberate
    summon — unlike a name that merely appears mid-sentence.
    """
    return application.personalities.parse_leading(prompt)


# ---------------------------------------------------------------------------
# Response pipeline
# ---------------------------------------------------------------------------


class DiscordHistorySource:
    """Translate Discord history objects into the neutral conversation protocol."""

    def __init__(self, channel: discord.abc.Messageable, client: AskBot) -> None:
        self.channel = channel
        self.channel_id = getattr(channel, "id", None)
        self.bot_user_id = client.user.id if client.user is not None else None
        self.bot_display_name = (
            client.user.display_name if client.user is not None else None
        )

    async def recent_messages(self, limit: int) -> list[HistoryMessage]:
        messages: list[HistoryMessage] = []
        async for message in self.channel.history(limit=limit):
            messages.append(
                HistoryMessage(
                    message_id=message.id,
                    author=UserIdentity(
                        user_id=message.author.id,
                        display_name=message.author.display_name,
                    ),
                    content=message.content,
                    is_bot=message.author.bot,
                    mentions=tuple(
                        UserIdentity(
                            user_id=user.id,
                            display_name=user.display_name,
                        )
                        for user in message.mentions
                    ),
                )
            )
        return messages


async def get_response(
    prompt: str,
    personality: Personality,
    channel: discord.abc.Messageable | None = None,
    current_message_id: int | None = None,
    current_author: discord.abc.User | None = None,
    lore_source: lore_module.LoreSource | None = None,
) -> str:
    history = (
        DiscordHistorySource(channel, bot)
        if channel is not None and hasattr(channel, "history")
        else None
    )
    author = (
        UserIdentity(current_author.id, current_author.display_name)
        if current_author is not None
        else None
    )
    return await application.conversations.respond(
        prompt,
        personality,
        history=history,
        current_message_id=current_message_id,
        current_author=author,
        lore_source=lore_source,
    )


def prepare_for_discord(response: str, personality: Personality | None = None) -> str:
    """Final pass before a response reaches Discord. Prepends character name if given.

    The speaking character is determined deterministically by the router — the LLM
    does not get a vote. Strip any **Name:** prefix the LLM may have emitted
    (its own name or any other character's name) before applying the correct label.
    """
    return format_character_response(response, personality)


def channel_label(channel_id: int) -> str:
    ch = bot.get_channel(channel_id)
    name = getattr(ch, "name", None)
    return f"#{name} ({channel_id})" if name else str(channel_id)


def clean_message_content(content: str) -> str:
    """Normalize whitespace and resolve raw Discord mention tokens."""
    user = getattr(globals().get("bot"), "user", None)
    return clean_context_message(
        content,
        bot_user_id=getattr(user, "id", None),
        bot_display_name=getattr(user, "display_name", None),
    )


# Chaos chamber
# ---------------------------------------------------------------------------

async def chaos_chamber_loop(channel_config) -> None:
    await bot.wait_until_ready()

    while not bot.is_closed():
        sleep_minutes = random.uniform(channel_config.min_minutes, channel_config.max_minutes)
        logger.info("Chaos chamber %s sleeping for %.1f minute(s)", channel_label(channel_config.channel_id), sleep_minutes)
        await asyncio.sleep(sleep_minutes * 60)

        cid = channel_config.channel_id
        last = _chaos_last_activity.get(cid, 0)
        elapsed_minutes = (time.monotonic() - last) / 60
        if elapsed_minutes < channel_config.min_minutes:
            defer_seconds = (channel_config.min_minutes - elapsed_minutes) * 60
            logger.info(
                "Chaos chamber %s deferring %.1f min (channel active %.1f min ago)",
                channel_label(cid), defer_seconds / 60, elapsed_minutes,
            )
            await asyncio.sleep(defer_seconds)

        channel = bot.get_channel(channel_config.channel_id)
        if channel is None:
            try:
                channel = await bot.fetch_channel(channel_config.channel_id)
            except Exception:
                logger.exception("Chaos chamber channel could not be fetched")
                continue

        if not is_allowed_channel(channel.id):
            logger.warning("Chaos chamber channel %s is not in allowed_channel_ids; skipping", channel_label(channel.id))
            continue

        logger.info("Chaos chamber posting to %s", channel_label(channel.id))
        async with optional_typing(channel):
            response, chaos_personality = await get_chaos_chamber_response(channel)

            if not response:
                logger.info("Chaos chamber suppressed empty response (budget exhausted?)")
                continue

            for chunk in split_discord_message(prepare_for_discord(response, chaos_personality)):
                await channel.send(chunk, allowed_mentions=CHAOS_ALLOWED_MENTIONS)


async def get_chaos_chamber_response(channel: discord.abc.Messageable, character_name: str | None = None) -> tuple[str, Personality | None]:
    if not application.personalities.personalities:
        logger.warning("No personalities configured — skipping chaos post")
        return "", None
    channel_id = getattr(channel, "id", None)

    personality: Personality | None = None
    if character_name:
        personality = find_personality_by_name(character_name)
        if personality is None:
            logger.warning("Chaos: unknown character %r — picking randomly", character_name)

    if personality is None:
        last = _last_chaos_personality.get(channel_id) if channel_id else None
        personality = resolve_personality(None, exclude=last)

    if channel_id:
        _last_chaos_personality[channel_id] = personality.name

    ctx = await application.conversations.context_builder.build(
        DiscordHistorySource(channel, bot),
        personality,
        current_message_id=None,
        current_author=None,
        prompt="Say something.",
    )
    try:
        response = await application.conversations.generate_clean_response(
            "Say something.",
            personality,
            ctx,
        )
        visible_response, _ = lore_module.strip_lore_tags(response)
        chaos_source = lore_module.LoreSource.single(
            "chaos_comment",
            visible_response,
            channel_id=channel_id,
            author_name=personality.name,
        )
        await capture_lore_from_source(personality, chaos_source)
        return visible_response, personality
    except BudgetExhausted:
        logger.warning("Budget exhausted on chaos chamber path — skipping post")
        return get_budget_exhausted_message(personality), personality
    except Exception as error:
        logger.exception("Chaos chamber LLM request failed")
        from errors import get_user_error_message

        return get_user_error_message(error, settings.error_messages), personality


# ---------------------------------------------------------------------------
# Terminal commands
# ---------------------------------------------------------------------------

async def house_points_rollover_loop() -> None:
    await bot.wait_until_ready()
    while not bot.is_closed():
        if (
            house_point_tracker is not None
            and settings.house_points_announcement_channel_id is not None
        ):
            local_now = datetime.now(house_point_tracker.timezone)
            if (
                local_now.weekday() == 4
                and local_now.hour == settings.house_points_rollover_hour
            ):
                start_utc, end_utc = house_point_tracker.previous_period(local_now)
                if not house_point_tracker.announcement_sent(end_utc):
                    channel = bot.get_channel(
                        settings.house_points_announcement_channel_id
                    )
                    if channel is None:
                        try:
                            channel = await bot.fetch_channel(
                                settings.house_points_announcement_channel_id
                            )
                        except Exception:
                            logger.exception(
                                "House-point announcement channel could not be fetched"
                            )
                    if channel is not None:
                        summary = house_point_tracker.week_summary(
                            start_utc,
                            end_utc,
                        )
                        message = await channel.send(
                            format_weekly_announcement(summary),
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                        house_point_tracker.mark_announced(end_utc, message.id)
                        record_bot_response(channel.id)
                        logger.info(
                            "Posted weekly house-point result for period ending %s",
                            end_utc.isoformat(),
                        )
        await asyncio.sleep(60)


async def trigger_terminal_chaos(channel_id: int, character_name: str | None = None) -> None:
    if get_chaos_channel_config(channel_id) is None:
        logger.warning("%s is not configured under [[chaos_chamber.channels]]", channel_label(channel_id))
        return

    if not is_allowed_channel(channel_id):
        logger.warning("%s is not in allowed_channel_ids", channel_label(channel_id))
        return

    if character_name and find_personality_by_name(character_name) is None:
        names = ", ".join(p.name for p in application.personalities.personalities)
        logger.warning("Unknown character %r. Available: %s", character_name, names)
        return

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            logger.exception("Terminal chaos channel could not be fetched")
            return

    logger.info("Terminal triggered chaos in %s (character: %s)", channel_label(channel_id), character_name or "random")
    async with optional_typing(channel):
        response, chaos_personality = await get_chaos_chamber_response(channel, character_name=character_name)

        if not response:
            logger.info("Chaos suppressed — budget exhausted")
            return

        for chunk in split_discord_message(prepare_for_discord(response, chaos_personality)):
            await channel.send(chunk, allowed_mentions=CHAOS_ALLOWED_MENTIONS)


async def trigger_terminal_prompt(
    channel_id: int,
    prompt: str,
    post_to_discord: bool,
    require_personality: bool = False,
) -> None:
    if not prompt:
        logger.info("Prompt cannot be empty")
        return

    if not is_allowed_channel(channel_id):
        logger.warning("%s is not in allowed_channel_ids", channel_label(channel_id))
        return

    if not application.personalities.personalities:
        logger.warning("No personalities configured")
        return

    personality, remaining_prompt = require_personality_from_prompt(prompt)
    if require_personality and personality is None:
        names = ", ".join(p.name for p in application.personalities.personalities)
        logger.info("Character name required. Usage: <id> /send <character> <prompt>. Available: %s", names)
        return
    if personality is None:
        personality, remaining_prompt = parse_personality_from_prompt(prompt)

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            logger.exception("Terminal prompt channel could not be fetched")
            return

    logger.info(
        "Terminal prompt %s for %s (personality: %s): %s",
        "posting" if post_to_discord else "previewing",
        channel_label(channel_id),
        personality.name,
        remaining_prompt,
    )
    async with optional_typing(channel):
        response = await get_response(
            remaining_prompt,
            personality,
            channel,
            lore_source=make_lore_source(
                "terminal",
                remaining_prompt,
                channel=channel,
            ),
        )

    if not post_to_discord:
        logger.info("Terminal preview response:\n%s", response)
        return

    for chunk in split_discord_message(prepare_for_discord(response, personality)):
        await channel.send(chunk, allowed_mentions=USER_ALLOWED_MENTIONS)
    record_bot_response(channel_id)


async def find_lore_in_channel(channel_id: int, character_name: str, max_messages: int = 150) -> None:
    personality = find_personality_by_name(character_name)
    if personality is None:
        names = ", ".join(p.name for p in application.personalities.personalities)
        logger.warning("lore find: unknown character %r. Available: %s", character_name, names)
        return

    if not personality.lore_cards_file:
        logger.warning("lore find: %s has no lore_cards_file — accepted cards will have nowhere to write", personality.name)

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            logger.exception("lore find: channel fetch failed")
            return

    logger.info("lore find: fetching up to %d messages from %s for %s", max_messages, channel_label(channel_id), personality.name)

    messages: list[str] = []
    source_items: list[lore_module.LoreEvidence] = []
    async for msg in channel.history(limit=max_messages):
        if msg.author.bot:
            continue
        cleaned_content = clean_message_content(msg.content)
        messages.append(
            f"[message_id:{msg.id}] {msg.author.display_name} "
            f"(user_id:{msg.author.id}): {cleaned_content}"
        )
        source_items.append(
            lore_module.LoreEvidence(
                text=cleaned_content,
                message_id=msg.id,
                channel_id=channel_id,
                author_id=msg.author.id,
                author_name=msg.author.display_name,
            )
        )
    messages.reverse()
    source_items.reverse()

    if not messages:
        logger.info("lore find: no non-bot messages found")
        return

    logger.info("lore find: collected %d messages", len(messages))

    # Save scrape
    lore_module._SCRAPES_DIR.mkdir(exist_ok=True)
    scrape_path = lore_module._SCRAPES_DIR / f"{int(time.time())}_{channel_id}.txt"
    scrape_path.write_text("\n".join(messages), encoding="utf-8")
    logger.info("lore find: scrape saved → %s", scrape_path.name)

    messages_text = "\n".join(messages)
    total_proposals: list[dict] = []

    # Pass 1: world lore
    logger.info("lore find: running world lore pass…")
    try:
        world_response = await asyncio.to_thread(
            application.llm.ask_raw,
            lore_module.build_world_extraction_prompt(
                messages_text,
                personality.lore_cards,
            ),
        )
        world_proposals = lore_module.parse_extraction_response(world_response)
        logger.info("lore find: world pass — %d card(s)", len(world_proposals))
        total_proposals.extend(world_proposals)
    except Exception:
        logger.exception("lore find: world pass failed")

    # Pass 2: user profiles
    logger.info("lore find: running user profile pass…")
    try:
        user_response = await asyncio.to_thread(
            application.llm.ask_raw,
            lore_module.build_user_profile_prompt(
                messages_text,
                personality.lore_cards,
            ),
        )
        user_proposals = lore_module.parse_extraction_response(user_response, default_speaker_only=True)
        logger.info("lore find: profile pass — %d card(s)", len(user_proposals))
        total_proposals.extend(user_proposals)
    except Exception:
        logger.exception("lore find: user profile pass failed")

    if total_proposals:
        stored = application.lore_store.store_proposals(
            total_proposals,
            personality.name,
            source=lore_module.LoreSource(
                kind="channel_scan",
                items=tuple(source_items),
            ),
        )
        logger.info(
            "lore find done: %d card(s) found, %d stored for %s",
            len(total_proposals), stored, personality.name,
        )
    else:
        logger.info("lore find: no proposals extracted")


def get_chaos_channel_config(channel_id: int | None):
    if channel_id is None:
        return None
    for channel_config in settings.chaos_chamber_channels:
        if channel_config.channel_id == channel_id:
            return channel_config
    return None


def is_allowed_channel(channel_id: int | None) -> bool:
    if channel_id is None or not settings.allowed_channel_ids:
        return True
    return channel_id in settings.allowed_channel_ids


def clean_mention_prompt(content: str) -> str:
    if bot.user is not None:
        content = content.replace(f"<@{bot.user.id}>", "")
        content = content.replace(f"<@!{bot.user.id}>", "")
    return content.strip()


def resolve_discord_mentions(
    content: str,
    mentioned_users,
    bot_user_id: int | None = None,
) -> str:
    """Replace Discord mention tokens with readable, ID-stable labels."""
    return resolve_mentions(
        content,
        tuple(
            UserIdentity(user.id, user.display_name)
            for user in mentioned_users
        ),
        bot_user_id=bot_user_id,
    ).strip()


def split_discord_message(text: str, limit: int = 2000) -> list[str]:
    text = text.strip() or "(empty response)"
    chunks: list[str] = []

    while len(text) > limit:
        split_at = text.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = text.rfind(" ", 0, limit)
        if split_at < limit // 2:
            split_at = limit

        chunks.append(text[:split_at].strip())
        text = text[split_at:].strip()

    chunks.append(text)
    return chunks


class DiscordAdminOperations:
    """Discord-specific operations invoked by the terminal/admin adapter."""

    async def wait_until_ready(self) -> None:
        await bot.wait_until_ready()

    def is_closed(self) -> bool:
        return bot.is_closed()

    def channel_label(self, channel_id: int) -> str:
        return globals()["channel_label"](channel_id)

    async def trigger_chaos(
        self,
        channel_id: int,
        character_name: str | None,
    ) -> None:
        await trigger_terminal_chaos(channel_id, character_name)

    async def count_messages(self, channel_id: int, limit: int) -> None:
        channel = bot.get_channel(channel_id)
        if channel is None:
            logger.warning("count: channel %s not found", channel_label(channel_id))
            return
        count = 0
        async for _ in channel.history(limit=limit):
            count += 1
        if count < limit:
            logger.info("%s has %d messages total.", channel_label(channel_id), count)
        else:
            logger.info(
                "%s has at least %d messages (capped at %d).",
                channel_label(channel_id),
                count,
                limit,
            )

    async def dump_messages(self, channel_id: int, limit: int) -> None:
        channel = bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await bot.fetch_channel(channel_id)
            except Exception:
                logger.exception("dump: channel fetch failed")
                return
        lines: list[str] = []
        async for message in channel.history(limit=limit):
            timestamp = message.created_at.strftime("%Y-%m-%d %H:%M:%S")
            label = (
                f"[BOT] {message.author.display_name}"
                if message.author.bot
                else message.author.display_name
            )
            lines.append(f"[{timestamp}] {label}: {message.content}")
        lines.reverse()
        lore_module._SCRAPES_DIR.mkdir(exist_ok=True)
        path = lore_module._SCRAPES_DIR / f"dump_{int(time.time())}_{channel_id}.txt"
        path.write_text("\n".join(lines), encoding="utf-8")
        logger.info("dump: %d messages → %s", len(lines), path)

    async def find_lore(
        self,
        channel_id: int,
        character_name: str,
        max_messages: int,
    ) -> None:
        await find_lore_in_channel(channel_id, character_name, max_messages)

    async def trigger_prompt(
        self,
        channel_id: int,
        prompt: str,
        *,
        post_to_discord: bool,
        require_personality: bool = False,
    ) -> None:
        await trigger_terminal_prompt(
            channel_id,
            prompt,
            post_to_discord,
            require_personality,
        )


def create_discord_bot(app: Application) -> AskBot:
    """Create and register the Discord client after composition is complete."""
    global application, settings, house_point_tracker, bot
    application = app
    settings = app.settings
    house_point_tracker = app.house_point_tracker
    bot = AskBot(app)
    bot.event(on_ready)
    bot.event(on_message)
    bot.tree.command(
        name="ask",
        description="Ask a character a question.",
    )(ask)
    bot.tree.command(
        name="whereami",
        description="Show current channel debug info.",
    )(whereami)
    bot.tree.command(
        name="points",
        description="Show the current house-point standings.",
    )(points_command)
    bot.tree.command(
        name="point-history",
        description="Show recent house-point changes.",
    )(point_history_command)
    bot.tree.command(
        name="points-why",
        description="Explain why a house has its current score.",
    )(points_why_command)
    bot.tree.command(
        name="houses",
        description="Show everyone's current house.",
    )(houses_command)
    bot.tree.command(
        name="help",
        description="How to call a Trickster's Rest character.",
    )(help_command)
    bot.tree.command(
        name="chaos",
        description="Manually trigger one chaos chamber comment.",
    )(chaos)
    return bot
