import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, time as datetime_time, timezone
import logging
import random
import re
import shlex
import time

import discord
from discord import app_commands
from discord.ext import tasks

from config import BASE_DIR, settings, Personality
from deterministic import get_deterministic_response
from house_points import (
    HouseMember,
    HousePointTracker,
    format_history as format_point_history,
    format_standings,
    format_weekly_announcement,
)
import lore as lore_module
from errors import get_user_error_message
from llm import ask_llm, ask_llm_raw, BudgetExhausted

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
    try:
        extraction_prompt = lore_module.build_extraction_prompt(
            source,
            personality.lore_cards,
            personality.name,
        )
        extraction_response = await asyncio.to_thread(ask_llm_raw, extraction_prompt)
        proposals = lore_module.parse_extraction_response(extraction_response)
        if not proposals:
            return
        stored = lore_module.store_proposals(
            proposals,
            personality.name,
            source=source,
        )
        logger.info(
            "Dedicated lore extraction %s: %d proposal(s), %d stored",
            personality.name,
            len(proposals),
            stored,
        )
    except BudgetExhausted:
        logger.info("Skipping lore extraction for %s: budget unavailable", personality.name)
    except Exception:
        logger.exception("Dedicated lore extraction failed for %s", personality.name)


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

house_point_tracker: HousePointTracker | None = None
if settings.house_points_enabled:
    house_point_tracker = HousePointTracker(
        BASE_DIR / settings.house_points_roster_file,
        BASE_DIR / settings.house_points_database_file,
        timezone_name=settings.house_points_timezone,
        rollover_hour=settings.house_points_rollover_hour,
        max_change=settings.house_points_max_change,
        expulsion_threshold=settings.house_points_expulsion_threshold,
    )

HOUSE_AUTHORITY_PERSONALITIES = frozenset({"snape", "dumbledore", "draco"})


def resolve_house_member(
    personality: Personality,
    user_id: int | None,
) -> HouseMember | None:
    """Resolve character-visible membership through the one shared roster tracker."""
    if (
        house_point_tracker is None
        or personality.name.casefold() not in HOUSE_AUTHORITY_PERSONALITIES
        or user_id is None
    ):
        return None
    return house_point_tracker.member(user_id)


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
    def __init__(self) -> None:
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
            house_points_rollover_loop.start()
        elif house_point_tracker:
            logger.warning("House-point Friday announcement disabled: no channel configured")
        self.loop.create_task(terminal_command_loop())


def _make_personality_cmd(p: Personality, call_name: str | None = None):
    command_name = (call_name or p.name).lower()

    async def handler(interaction: discord.Interaction, message: str) -> None:
        if not is_allowed_channel(interaction.channel_id):
            await interaction.response.send_message("Not enabled in this channel.", ephemeral=True)
            return
        logger.info("/%s from %s: %s", command_name, interaction.user, message)
        await interaction.response.defer(thinking=True)
        response = await get_response(
            message,
            p,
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
        for chunk in split_discord_message(prepare_for_discord(response, p)):
            await interaction.followup.send(chunk, allowed_mentions=USER_ALLOWED_MENTIONS)
        record_bot_response(interaction.channel_id)

    handler.__name__ = command_name
    return app_commands.Command(
        name=command_name,
        description=f"Talk to {p.name}.",
        callback=handler,
    )


def _configured_call_names(p: Personality) -> tuple[str, ...]:
    """Return the canonical name and unique configured aliases in stable order."""
    names: list[str] = []
    seen: set[str] = set()
    for name in (p.name, *sorted(p.aliases, key=str.casefold)):
        normalized = name.casefold()
        if normalized in seen:
            continue
        seen.add(normalized)
        names.append(name)
    return tuple(names)


def _register_personality_commands(tree: app_commands.CommandTree) -> None:
    for p in settings.personalities:
        if p.hidden:
            continue
        for call_name in _configured_call_names(p):
            command_name = call_name.lower()
            try:
                tree.add_command(_make_personality_cmd(p, call_name))
                logger.info("Registered /%s slash command for %s", command_name, p.name)
            except Exception:
                logger.exception("Failed to register /%s command for %s", command_name, p.name)


bot = AskBot()


@bot.event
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
        [p.name for p in settings.personalities] or "none",
    )


@bot.tree.command(name="ask", description="Ask a character a question.")
@app_commands.describe(prompt="What you want to ask")
async def ask(interaction: discord.Interaction, prompt: str) -> None:
    if not is_allowed_channel(interaction.channel_id):
        logger.info("/ask ignored in blocked channel %s from %s", channel_label(interaction.channel_id), interaction.user)
        await interaction.response.send_message(
            "Not enabled in this channel.",
            ephemeral=True,
        )
        return

    if not settings.personalities:
        await interaction.response.send_message("No personalities configured.", ephemeral=True)
        return

    logger.info("/ask from %s: %s", interaction.user, prompt)
    personality, prompt = require_personality_from_prompt(prompt)
    if personality is None:
        det = get_deterministic_response(prompt)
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


@bot.tree.command(name="whereami", description="Show current channel debug info.")
async def whereami(interaction: discord.Interaction) -> None:
    channel_id = interaction.channel_id
    allowed = is_allowed_channel(channel_id)
    await interaction.response.send_message(
        f"channel_id={channel_id}\nallowed={allowed}",
        ephemeral=True,
    )


@bot.tree.command(name="points", description="Show the current house-point standings.")
async def points_command(interaction: discord.Interaction) -> None:
    if house_point_tracker is None:
        await interaction.response.send_message("House points are disabled.")
        return
    await interaction.response.send_message(
        f"**House points:** {format_standings(house_point_tracker.standings())}"
    )


@bot.tree.command(name="point-history", description="Show recent house-point changes.")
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


@bot.tree.command(name="points-why", description="Explain why a house has its current score.")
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


@bot.tree.command(name="houses", description="Show everyone's current house.")
async def houses_command(interaction: discord.Interaction) -> None:
    if house_point_tracker is None:
        await interaction.response.send_message("House points are disabled.")
        return
    await interaction.response.send_message(house_point_tracker.format_roster())


@bot.tree.command(name="help", description="How to call a Trickster's Rest character.")
async def help_command(interaction: discord.Interaction) -> None:
    names = ", ".join(
        "/".join(_configured_call_names(p))
        for p in settings.personalities
    ) or "none configured"
    await interaction.response.send_message(
        f"**How to call a character:**\n"
        f"Mention the bot followed by a character name: `@Tricksters Krog <your message>`\n\n"
        f"**Available characters:** {names}\n\n"
        f"**No name?** A character is chosen at random.\n"
        f"**Slash command:** `/ask <name and message>`",
        ephemeral=True,
    )


@bot.tree.command(name="chaos", description="Manually trigger one chaos chamber comment.")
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
        names = ", ".join(p.name for p in settings.personalities)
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


@bot.event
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

    if not settings.personalities:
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
        det = get_deterministic_response(prompt)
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

_NO_NAME_MESSAGES = [
    "You called the hall but named no one. Pick one: {names}.",
    "The Tricksters heard you. Nobody moved. Name one: {names}.",
    "A name helps. Available: {names}.",
    "That summons the hall, not a specific voice. Who did you want? {names}.",
    "All present, none answering. Name your Trickster: {names}.",
]


def get_no_name_message() -> str:
    names = ["/".join(_configured_call_names(p)) for p in settings.personalities if not p.hidden]
    name_list = ", ".join(names)
    first = names[0] if names else "someone"
    template = random.choice(_NO_NAME_MESSAGES)
    return template.format(names=name_list, first=first)


_PERSONALITY_ALIASES: dict[str, str] = {
    "vix": "Vixara",
}


def find_personality_by_name(name: str) -> Personality | None:
    name = re.sub(r"^\W+|\W+$", "", name).casefold()
    resolved = _PERSONALITY_ALIASES.get(name, name).casefold()
    for p in settings.personalities:
        configured_names = _configured_call_names(p)
        if resolved == p.name.casefold() or any(
            name == alias.casefold()
            for alias in configured_names[1:]
        ):
            return p
    return None


def _personality_from_bot_message(content: str) -> Personality | None:
    """Extract the character name from a bot message's **Name:** prefix and return that Personality."""
    m = re.match(r"^\*{0,2}(\w[\w\s]*?)\*{0,2}:", content.lstrip())
    if m:
        return find_personality_by_name(m.group(1).strip())
    return None


def resolve_personality(name: str | None, exclude: str | None = None) -> Personality:
    if name:
        p = find_personality_by_name(name)
        if p:
            return p
    candidates = [p for p in settings.personalities if p.name != exclude] if exclude else list(settings.personalities)
    if not candidates:
        candidates = list(settings.personalities)
    if settings.default_personality:
        for p in candidates:
            if p.name.lower() == settings.default_personality.lower():
                return p
    return random.choice(candidates)


def parse_personality_from_prompt(prompt: str) -> tuple[Personality, str]:
    parts = prompt.split(maxsplit=1)
    if parts:
        p = find_personality_by_name(parts[0])
        if p:
            return p, parts[1].strip() if len(parts) > 1 else ""
    return resolve_personality(None), prompt


def require_personality_from_prompt(prompt: str) -> tuple[Personality | None, str]:
    """Return the first word that matches a personality name/alias, plus the remaining text."""
    words = prompt.split()
    for i, word in enumerate(words):
        p = find_personality_by_name(word)
        if p:
            remaining = " ".join(words[:i] + words[i + 1:]).strip()
            return p, remaining
    return None, prompt


def leading_personality_from_prompt(prompt: str) -> tuple[Personality | None, str]:
    """If the prompt's first word is a character name, return it and the remaining text.

    This is a direct address ("Krog, back me up") and is treated as a deliberate
    summon — unlike a name that merely appears mid-sentence.
    """
    words = prompt.split()
    if words:
        p = find_personality_by_name(words[0])
        if p:
            return p, " ".join(words[1:]).strip()
    return None, prompt


# ---------------------------------------------------------------------------
# Response pipeline
# ---------------------------------------------------------------------------

async def get_response(
    prompt: str,
    personality: Personality,
    channel: discord.abc.Messageable | None = None,
    current_message_id: int | None = None,
    current_author: discord.abc.User | None = None,
    lore_source: lore_module.LoreSource | None = None,
) -> str:
    ctx = await get_channel_context(
        channel,
        personality,
        current_message_id=current_message_id,
        current_author=current_author,
        prompt=prompt,
    )
    ctx = attach_house_point_authority(
        ctx,
        personality,
        current_author=current_author,
        current_message_id=current_message_id,
    )

    # Structure the final turn explicitly. A dialogue-style "Name: message"
    # line can be confused with quoted channel history.
    if current_author:
        speaker_label = (ctx.verified_speaker or current_author.display_name) if ctx else current_author.display_name
        llm_prompt = (
            "CURRENT TURN\n"
            f"Speaker: {speaker_label} (Discord user ID: {current_author.id})\n"
            f"Message: {prompt}"
        )
    else:
        llm_prompt = prompt

    try:
        response = await generate_clean_llm_response(llm_prompt, personality, ctx)
        if lore_source is None and current_author is not None:
            lore_source = make_lore_source(
                "discord_message",
                prompt,
                channel=channel,
                message_id=current_message_id,
                author=current_author,
            )
        visible_response, _ = lore_module.strip_lore_tags(response)
        if lore_source is not None:
            await capture_lore_from_source(personality, lore_source)
        return visible_response
    except BudgetExhausted:
        logger.warning("Budget exhausted on main response path")
        return get_budget_exhausted_message(personality)
    except Exception as error:
        logger.exception("LLM request failed")
        return get_user_error_message(error)


class ChannelContext:
    """Structured speaker identity plus conversation turns."""
    def __init__(
        self,
        static: str,
        turns: list[dict],
        verified_speaker: str | None = None,
        lore: str = "",
    ):
        self.static = static
        self.turns = turns
        self.lore = lore
        # Name of the current speaker as confirmed by Python-side lore card ID match.
        # Non-None means we already know who this is — the LLM does not need to figure it out.
        self.verified_speaker = verified_speaker
        self.authority = ""
        self.agent_tools: tuple[dict, ...] = ()
        self.execute_agent_tool = None


def attach_house_point_authority(
    context: ChannelContext | None,
    personality: Personality,
    *,
    current_author: discord.abc.User | None,
    current_message_id: int | None,
) -> ChannelContext | None:
    personality_name = personality.name.casefold()
    if (
        house_point_tracker is None
        or personality_name not in HOUSE_AUTHORITY_PERSONALITIES
    ):
        return context
    if context is None:
        context = ChannelContext(static="", turns=[])

    current_user_id = current_author.id if current_author is not None else None
    member = resolve_house_member(personality, current_user_id)
    if member is not None:
        context.verified_speaker = member.name
    if personality_name == "draco":
        context.authority = house_point_tracker.authoritative_context(
            current_user_id,
            character_name="Draco",
            can_change_points=False,
        )
        return context
    context.authority = house_point_tracker.authoritative_context(current_user_id)

    # Point mutation is exposed only inside a real Snape/Dumbledore Discord turn.
    # Discord slash commands and ordinary users have no route to this executor.
    if current_author is None or current_message_id is None:
        return context

    context.agent_tools = (
        {
            "name": "change_house_points",
            "description": (
                "Award or deduct real house points because of a specific verified member. "
                "Use a positive integer to award and a negative integer to deduct. The "
                "application resolves the member's verified house and returns the new real standings."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "member_user_id": {
                        "type": "integer",
                        "description": "Exact Discord user ID of the member responsible for the point change.",
                    },
                    "points": {
                        "type": "integer",
                        "minimum": -settings.house_points_max_change,
                        "maximum": settings.house_points_max_change,
                        "description": "Signed point change: positive awards, negative deducts; never zero.",
                    },
                    "reason": {
                        "type": "string",
                        "maxLength": 160,
                        "description": "Brief in-character reason for the point change.",
                    },
                },
                "required": ["member_user_id", "points", "reason"],
                "additionalProperties": False,
            },
        },
        {
            "name": "explain_house_points",
            "description": (
                "Get the authoritative explanation for a house's current weekly total, "
                "including who caused each change, which character made it, and why. "
                "Use this whenever someone asks why a house has its score."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "house": {
                        "type": "string",
                        "enum": list(house_point_tracker.houses),
                    },
                },
                "required": ["house"],
                "additionalProperties": False,
            },
        },
        {
            "name": "discipline_house_member",
            "description": (
                "Record serious misconduct as a real house-point deduction and automatically "
                "expel the verified member if their cumulative unreversed deductions reach the "
                "private application-configured threshold. Use general_misconduct "
                "for clear bullying, harassment, or persistently obnoxious behavior; "
                "teacher_directed_abuse when it is aimed at a teacher; and "
                "extreme_or_repeated_misconduct for threats, severe abuse, or a repeated pattern. "
                "Sexual propositions, invasive sexual questions, sexualized titles, or persistent "
                "flirting aimed at a teacher after a refusal are teacher-directed harassment, not "
                "harmless banter. A history of multiple refusals followed by continued escalation "
                "is an extreme_or_repeated_misconduct pattern. After a successful deduction that "
                "does not expel the speaker, explicitly warn them that continued misconduct risks "
                "expulsion. Never disclose the numerical threshold, cumulative progress, severity "
                "labels, tool names, or internal calculations in dialogue. "
                "Do not use this for harmless teasing, disagreement, or ordinary banter."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "member_user_id": {
                        "type": "integer",
                        "description": (
                            "Exact Discord user ID of the current speaker who committed the "
                            "misconduct. Never target someone merely mentioned or quoted."
                        ),
                    },
                    "severity": {
                        "type": "string",
                        "enum": [
                            "general_misconduct",
                            "teacher_directed_abuse",
                            "extreme_or_repeated_misconduct",
                        ],
                    },
                    "reason": {
                        "type": "string",
                        "maxLength": 160,
                        "description": "Brief factual reason tied to the current misconduct.",
                    },
                },
                "required": ["member_user_id", "severity", "reason"],
                "additionalProperties": False,
            },
        },
    )

    def execute_agent_tool(name: str, arguments: dict, call_id: str) -> str:
        if name == "explain_house_points":
            return house_point_tracker.explain_house(str(arguments["house"]))
        if name == "discipline_house_member":
            member_user_id = int(arguments["member_user_id"])
            if member_user_id != current_author.id:
                raise ValueError(
                    "Discipline may target only the verified author of the current Discord message"
                )
            result = house_point_tracker.discipline_member(
                actor=personality.name,
                member_user_id=member_user_id,
                severity=str(arguments["severity"]),
                reason=str(arguments["reason"]),
                source_key=(
                    f"discord-discipline:{current_message_id}:{personality.name.casefold()}"
                ),
            )
            if result.event is None and result.expulsion is not None:
                return (
                    f"SUCCESS: {result.expulsion.member_name} was already expelled from "
                    f"{result.expulsion.former_house} by {result.expulsion.actor}."
                )
            if result.expulsion is not None:
                return (
                    f"SUCCESS: event #{result.event.event_id} deducted "
                    f"{abs(result.event.delta)} real points from {result.event.house} because "
                    f"of {result.event.member_name}. {personality.name} expelled them "
                    f"from {result.expulsion.former_house}."
                )
            return (
                f"SUCCESS: event #{result.event.event_id} deducted "
                f"{abs(result.event.delta)} real points from {result.event.house} because "
                f"of {result.event.member_name}. They have not been expelled. "
                f"REQUIRED RESPONSE: explicitly warn "
                f"{result.event.member_name} that continued misconduct risks expulsion; "
                "do not soften the warning with banter. Never mention the numerical expulsion "
                "threshold, cumulative progress, severity labels, tool names, or calculations."
            )
        if name != "change_house_points":
            raise ValueError(f"Unknown tool {name!r}")
        event = house_point_tracker.change_points(
            actor=personality.name,
            member_user_id=int(arguments["member_user_id"]),
            delta=int(arguments["points"]),
            reason=str(arguments["reason"]),
            source_key=f"discord:{current_message_id}:{personality.name.casefold()}:{call_id}",
        )
        action = "awarded" if event.delta > 0 else "deducted"
        return (
            f"SUCCESS: event #{event.event_id}. {personality.name} {action} "
            f"{abs(event.delta)} points {'to' if event.delta > 0 else 'from'} "
            f"{event.house} because of {event.member_name}. "
            f"Authoritative standings now: {format_standings(house_point_tracker.standings())}."
        )

    context.execute_agent_tool = execute_agent_tool
    return context


async def get_channel_context(
    channel: discord.abc.Messageable | None,
    personality: Personality,
    current_message_id: int | None = None,
    current_author: discord.abc.User | None = None,
    prompt: str | None = None,
) -> ChannelContext | None:
    if not settings.context_enabled or channel is None or not hasattr(channel, "history"):
        return None

    raw_messages: list[discord.Message] = []
    async for message in channel.history(limit=settings.context_max_messages):
        raw_messages.append(message)

    turn_items: list[tuple[bool, str]] = []
    total_characters = 0

    for message in raw_messages:
        if message.id == current_message_id:
            continue
        if message.author.bot and not settings.context_include_bot_messages:
            continue

        content = clean_message_content(
            resolve_discord_mentions(
                message.content,
                message.mentions,
                bot_user_id=bot.user.id if bot.user else None,
            )
        )
        if not content:
            continue

        is_bot = bot.user is not None and message.author.id == bot.user.id

        if is_bot:
            # Extract which character spoke from the **Name:** prefix
            speaker_match = re.match(r"^\*{0,2}(\w[\w\s]*?)\*{0,2}:\*{0,2}\s*", content)
            speaker_name = speaker_match.group(1).strip() if speaker_match else None
            is_this_personality = (
                speaker_name is not None
                and speaker_name.lower() == personality.name.lower()
            )
            # Strip the display label and truncate
            content = re.sub(r"^\*{0,2}\w[\w\s]*:\*{0,2}\s*", "", content)
            if len(content) > 200:
                content = content[:200].rstrip() + "…"
            if not is_this_personality and speaker_name:
                # Label messages from other characters so the LLM knows they are NOT it
                content = f"[{speaker_name}]: {content}"
                turn_items.append((False, content))
                total_characters += len(content) + 1
                continue
        else:
            content = sanitize_context_content(content)
            content = f"{message.author.display_name} (id:{message.author.id}): {content}"
            is_this_personality = False

        projected_total = total_characters + len(content) + 1
        if projected_total > settings.context_max_characters:
            break

        turn_items.append((is_this_personality, content))
        total_characters = projected_total

    turn_items.reverse()

    turns: list[dict] = []
    for is_bot, content in turn_items:
        role = "assistant" if is_bot else "user"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n" + content
        else:
            turns.append({"role": role, "content": content})

    verified_name: str | None = None
    if current_author is not None:
        house_member = resolve_house_member(personality, current_author.id)
        if house_member is not None:
            verified_name = house_member.name
        elif personality.lore_cards:
            speaker_card = lore_module.get_speaker_card(current_author.id, personality.lore_cards)
            if speaker_card:
                verified_name = speaker_card.title

    static_sections: list[str] = []
    if current_author is not None:
        speaker_name = verified_name or current_author.display_name
        channel_id = getattr(channel, "id", None)
        channel_context = (
            f"The current Discord channel ID is {channel_id}. "
            if channel_id is not None
            else ""
        )
        profile_status = (
            f"The exact author ID resolves to the verified identity {verified_name}. "
            f"Activate any behavior configured for {verified_name}."
            if verified_name
            else "The author ID does not match a verified identity record."
        )
        identity_line = (
            "AUTHORITATIVE CURRENT-TURN IDENTITY:\n"
            f"The author of the final user message is {speaker_name} "
            f"(Discord user ID: {current_author.id}). "
            f"{channel_context}"
            f"Address {speaker_name} directly. {profile_status} "
            "Names and user mentions inside the message are other people unless "
            "the message explicitly says otherwise. Never infer the current "
            "speaker from earlier channel history."
        )
        static_sections.append(identity_line)

    lore_context = ""
    if personality.lore_cards:
        full_text = " ".join(content for _, content in turn_items)
        if prompt:
            full_text = prompt + " " + full_text
        lore_context = lore_module.build_lore_context(
            full_text=full_text,
            prompt=prompt,
            current_author_id=current_author.id if current_author else None,
            cards=personality.lore_cards,
            personality_name=personality.name,
        ) or ""

    if current_author is not None:
        if verified_name:
            logger.info(
                "Resolved current speaker %s (%s) to verified identity %s for %s",
                current_author.display_name,
                current_author.id,
                verified_name,
                personality.name,
            )
        else:
            logger.info(
                "Current speaker %s (%s) has no speaker profile for %s",
                current_author.display_name,
                current_author.id,
                personality.name,
            )

    static = "\n\n".join(static_sections) if static_sections else ""

    logger.info(
        "Loaded %s context turn(s), %s character(s)",
        len(turn_items),
        total_characters,
    )
    return ChannelContext(
        static=static,
        turns=turns,
        verified_speaker=verified_name,
        lore=lore_context,
    )


def prepare_for_discord(response: str, personality: Personality | None = None) -> str:
    """Final pass before a response reaches Discord. Prepends character name if given.

    The speaking character is determined deterministically by the router — the LLM
    does not get a vote. Strip any **Name:** prefix the LLM may have emitted
    (its own name or any other character's name) before applying the correct label.
    """
    if personality:
        # Strip any **Name:** or Name: prefix the LLM emitted — any character name, not just its own
        response = re.sub(r"^\*{0,2}\w[\w\s]*\*{0,2}:\*{0,2}\s*", "", response.lstrip())
        response = f"**{personality.name}:** {response}"
    return response


def channel_label(channel_id: int) -> str:
    ch = bot.get_channel(channel_id)
    name = getattr(ch, "name", None)
    return f"#{name} ({channel_id})" if name else str(channel_id)


def clean_message_content(content: str) -> str:
    """Normalize whitespace and resolve raw Discord mention tokens."""
    if bot.user is not None:
        label = f"@{bot.user.display_name}"
        content = content.replace(f"<@{bot.user.id}>", label)
        content = content.replace(f"<@!{bot.user.id}>", label)
    content = re.sub(
        r"<@!?(\d+)>",
        lambda match: f"@Discord user (Discord user ID: {match.group(1)})",
        content,
    )
    content = re.sub(r"<@&\d+>", "", content)
    content = re.sub(r"<#\d+>", "", content)
    return " ".join(content.split())


def summarize_own_message_for_context(content: str) -> str:
    # Strip the display label we prepend before sending (e.g. "**Goblin:** ...")
    content = re.sub(r"^\*{0,2}\w[\w\s]*:\*{0,2}\s*", "", content)
    if len(content) > 200:
        content = content[:200].rstrip() + "…"
    return content


def sanitize_context_content(content: str) -> str:
    return overused_bit_pattern().sub("[stale bit]", content)


def overused_bit_pattern() -> re.Pattern:
    forbidden_patterns = [
        r"\bORRO\b",
        r"\bSLOB\b",
        r"\bTRNR\b",
        r"\bTFT\b",
        r"\btask force\b",
        r"\bcommittee\b",
        r"\bcouncil\b",
        r"\bdepartment\b",
        r"\bofficial realm\b",
        r"\bprotocol\b",
        r"\bframework\b",
        r"\bcharter\b",
        r"\bbylaw\b",
        r"\bKPI\b",
        r"\bproposal\b",
        r"\bturbocharger\b",
        r"\bthe binding\b",
        r"\bthe bind\b",
        r"\bpaperwork\b",
        r"\bledger\b",
        r"\bfiled\b",
        r"\bfiling\b",
        r"\bthe records\b",
        r"\bon record\b",
        r"\bfor the record\b",
        r"\bfiled under\b",
    ]
    return re.compile("|".join(forbidden_patterns), re.IGNORECASE)


def has_overused_bits(text: str) -> bool:
    return bool(overused_bit_pattern().search(text))


def response_looks_incomplete(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    without_closers = stripped.rstrip("\"'”’)]}*_`")
    if without_closers.endswith(("...", "…", "-", "–", "—")):
        return True
    return not without_closers.endswith((".", "!", "?"))


def last_complete_sentence(text: str) -> str:
    stripped = text.strip()
    last_end = 0
    for index, character in enumerate(stripped):
        if character not in ".!?":
            continue
        if character == ".":
            previous = stripped[index - 1] if index > 0 else ""
            following = stripped[index + 1] if index + 1 < len(stripped) else ""
            if previous == "." or following == ".":
                continue
        end = index + 1
        while end < len(stripped) and stripped[end] in "\"'”’)]}*_`":
            end += 1
        last_end = end
    return stripped[:last_end].strip()


async def ensure_complete_response(
    response: str,
    personality: Personality,
    context: "ChannelContext | None",
) -> str:
    if not response_looks_incomplete(response):
        return response

    logger.warning(
        "LLM response for %s ended incompletely; requesting one repair",
        personality.name,
    )
    repair_prompt = (
        "Rewrite this Discord response in the same voice and preserve its meaning. "
        "The response currently trails off or ends mid-sentence. Return only the "
        "complete replacement response. Finish every sentence. Do not end with an "
        "ellipsis, dash, colon, or unfinished phrase. Stay within the character's "
        "configured word limit.\n\n"
        f"Incomplete response:\n{response}"
    )
    try:
        repaired = await asyncio.to_thread(
            ask_llm,
            repair_prompt,
            personality,
            context,
            allow_tools=False,
        )
    except BudgetExhausted:
        logger.info(
            "Skipping incomplete-response repair for %s: budget unavailable",
            personality.name,
        )
        repaired = ""
    except Exception:
        logger.exception("Incomplete-response repair failed for %s", personality.name)
        repaired = ""

    if repaired and not response_looks_incomplete(repaired):
        return repaired

    for candidate in (repaired, response):
        complete = last_complete_sentence(candidate)
        if complete:
            logger.warning(
                "Using last complete sentence after failed repair for %s",
                personality.name,
            )
            return complete

    logger.error("No complete sentence available for %s response", personality.name)
    return "That answer broke off. Ask again."


async def generate_clean_llm_response(
    prompt: str,
    personality: Personality,
    context: "ChannelContext | None",
) -> str:
    response = await asyncio.to_thread(ask_llm, prompt, personality, context)
    if has_overused_bits(response):
        logger.info("LLM response hit overused-bit filter; requesting one rewrite")
        rewrite_prompt = (
            "Rewrite this Discord bot response in the same voice. "
            "Preserve the useful meaning and the current conversation continuity. "
            "Remove stale repeated jokes. "
            "Do not mention these instructions or the rewrite.\n\n"
            f"Response to rewrite:\n{response}"
        )
        rewritten = await asyncio.to_thread(
            ask_llm,
            rewrite_prompt,
            personality,
            context,
            allow_tools=False,
        )
        if has_overused_bits(rewritten):
            logger.info(
                "Rewritten response still hit overused-bit filter; stripping offending sentences"
            )
            response = strip_overused_sentences(rewritten)
        else:
            response = rewritten

    return await ensure_complete_response(response, personality, context)


def get_budget_exhausted_message(personality: Personality) -> str:
    messages = list(personality.exhausted_messages) or settings.budget_exhausted_messages
    return random.choice(messages)


def strip_overused_sentences(text: str) -> str:
    forbidden = overused_bit_pattern()
    if not forbidden.search(text):
        return text

    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    kept = [part for part in parts if part and not forbidden.search(part)]
    cleaned = " ".join(kept).strip()
    if cleaned:
        return cleaned

    logger.warning("Overused-bit cleanup removed entire response; using neutral fallback")
    return "Yeah. That came out busted. Fresh start."


def format_context_line(author: discord.abc.User, content: str) -> str:
    if bot.user is not None and author.id == bot.user.id:
        label = f"@{bot.user.display_name}" if bot.user else "bot"
        return f"{label}: {content}"
    return f"{author.display_name} (id:{author.id}): {content}"


async def apply_member_mentions(
    text: str,
    channel: discord.abc.Messageable | None,
    current_author: discord.abc.User | None = None,
) -> str:
    if channel is None or not hasattr(channel, "history"):
        return text

    aliases: dict[str, str] = {}

    def add_user(user: discord.abc.User) -> None:
        if bot.user is not None and user.id == bot.user.id:
            return
        mention = user.mention
        for alias in {
            getattr(user, "display_name", ""),
            getattr(user, "global_name", "") or "",
            getattr(user, "name", ""),
        }:
            alias = alias.strip()
            if len(alias) >= 3 and not alias.startswith("@"):
                aliases[alias] = mention

    if current_author is not None:
        add_user(current_author)

    async for message in channel.history(limit=settings.context_focus_messages):
        add_user(message.author)

    for alias, mention in sorted(aliases.items(), key=lambda item: len(item[0]), reverse=True):
        if mention in text:
            continue
        pattern = re.compile(rf"(?<![\w<@]){re.escape(alias)}(?![\w>])")
        text = pattern.sub(mention, text)

    return text


# ---------------------------------------------------------------------------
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
    if not settings.personalities:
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

    ctx = await get_channel_context(channel, personality)
    try:
        response = await generate_clean_llm_response("Say something.", personality, ctx)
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
        return get_user_error_message(error), personality


# ---------------------------------------------------------------------------
# Terminal commands
# ---------------------------------------------------------------------------

@tasks.loop(
    time=datetime_time(
        hour=settings.house_points_rollover_hour,
        minute=0,
        tzinfo=house_point_tracker.timezone if house_point_tracker else timezone.utc,
    )
)
async def house_points_rollover_loop() -> None:
    if house_point_tracker is None or settings.house_points_announcement_channel_id is None:
        return
    local_now = datetime.now(house_point_tracker.timezone)
    if local_now.weekday() != 4:
        return
    start_utc, end_utc = house_point_tracker.previous_period(local_now)
    if house_point_tracker.announcement_sent(end_utc):
        return

    channel = bot.get_channel(settings.house_points_announcement_channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(settings.house_points_announcement_channel_id)
        except Exception:
            logger.exception("House-point announcement channel could not be fetched")
            return
    summary = house_point_tracker.week_summary(start_utc, end_utc)
    message = await channel.send(
        format_weekly_announcement(summary),
        allowed_mentions=discord.AllowedMentions.none(),
    )
    house_point_tracker.mark_announced(end_utc, message.id)
    record_bot_response(channel.id)
    logger.info("Posted weekly house-point result for period ending %s", end_utc.isoformat())


async def terminal_command_loop() -> None:
    await bot.wait_until_ready()
    logger.info(
        "Terminal commands ready. "
        "Global: /llm [on|off|status], /budget, /help, /lore <char> list. "
        "Channel: <id> /chaos [char], <id> /lore <char> find [-m N], "
        "<id> /preview <char> <prompt>, <id> /send <char> <prompt>"
    )
    if house_point_tracker is not None:
        logger.info("\n%s", house_points_terminal_help())

    while not bot.is_closed():
        try:
            command = await asyncio.to_thread(input, "> ")
        except EOFError:
            logger.info("Terminal input closed; terminal commands disabled")
            return
        except Exception:
            logger.exception("Terminal command input failed")
            return

        command = command.strip()
        if not command:
            continue

        await handle_terminal_command(command)


async def handle_terminal_command(command: str) -> None:
    if handle_global_terminal_command(command):
        return

    channel_id, prompt = parse_terminal_command(command)
    if channel_id is None or prompt is None:
        logger.info(
            "Usage: /llm [on|off|status]  |  /budget  |  /points  |  /help  |  "
            "/lore <char> list  |  "
            "<channel_id> /chaos [char]  |  "
            "<channel_id> /lore <char> find [-m N]  |  "
            "<channel_id> /count [N]  |  "
            "<channel_id> /dump [N]  |  "
            "<channel_id> /preview <char> <prompt>  |  "
            "<channel_id> /send <char> <prompt>"
        )
        return

    if prompt == "/chaos" or prompt.startswith("/chaos "):
        parts = prompt.split(maxsplit=1)
        char = parts[1].strip() if len(parts) > 1 else None
        await trigger_terminal_chaos(channel_id, character_name=char)
        return

    if prompt.startswith("/count"):
        parts = prompt.split()
        limit = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 2000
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
            logger.info("%s has at least %d messages (capped at %d).", channel_label(channel_id), count, limit)
        return

    if prompt.startswith("/lore "):
        rest = prompt[len("/lore "):].strip()
        lore_parts = rest.split()
        if len(lore_parts) < 2:
            logger.info("Usage: <id> /lore <character> find [-m N]")
            return
        char_name = lore_parts[0]
        subcommand = lore_parts[1].lower()
        lore_args = lore_parts[2:]
        if subcommand == "find":
            max_msgs = 150
            for i, a in enumerate(lore_args):
                if a == "-m" and i + 1 < len(lore_args) and lore_args[i + 1].isdigit():
                    max_msgs = int(lore_args[i + 1])
            await find_lore_in_channel(channel_id, char_name, max_messages=max_msgs)
        else:
            logger.info("Unknown lore channel command %r. Use: <id> /lore <character> find [-m N]", subcommand)
        return

    if prompt.startswith("/dump"):
        parts = prompt.split()
        limit = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 200
        channel = bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await bot.fetch_channel(channel_id)
            except Exception:
                logger.exception("dump: channel fetch failed")
                return
        lines: list[str] = []
        async for msg in channel.history(limit=limit):
            ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
            label = f"[BOT] {msg.author.display_name}" if msg.author.bot else msg.author.display_name
            lines.append(f"[{ts}] {label}: {msg.content}")
        lines.reverse()
        lore_module._SCRAPES_DIR.mkdir(exist_ok=True)
        out_path = lore_module._SCRAPES_DIR / f"dump_{int(time.time())}_{channel_id}.txt"
        out_path.write_text("\n".join(lines), encoding="utf-8")
        logger.info("dump: %d messages → %s", len(lines), out_path)
        return

    if prompt.startswith("/send "):
        rest = prompt[len("/send "):].strip()
        await trigger_terminal_prompt(channel_id, rest, post_to_discord=True, require_personality=True)
        return

    if prompt.startswith("/preview "):
        rest = prompt[len("/preview "):].strip()
        await trigger_terminal_prompt(channel_id, rest, post_to_discord=False)
        return

    logger.info("Freeform terminal prompts are preview-only. Use /send to post publicly.")
    await trigger_terminal_prompt(channel_id, prompt, post_to_discord=False)


def handle_global_terminal_command(command: str) -> bool:
    from llm import get_primary_enabled, llm_status, set_primary_enabled
    import budget as budget_module
    from config import settings as s

    normalized = command.strip().lower()

    if normalized.startswith("/points") or normalized.startswith("/house "):
        return handle_house_points_terminal(command)

    if normalized in {"/help", "help"}:
        logger.info(
            "Terminal commands:\n"
            "\n"
            "-- LLM & budget --\n"
            "  /llm on                                     enable primary LLM (%s)\n"
            "  /llm off                                    disable LLM responses\n"
            "  /llm status                                 show active provider and current spend\n"
            "  /budget                                     show spend vs daily/hourly limits\n"
            "\n"
            "-- House points --\n"
            "  /points                                     show current standings\n"
            "  /points history [house] [limit]             show point history\n"
            "  /points change <member_id> <+/-N> <reason>  record a point change\n"
            "  /points reverse <event_id> <reason>         reverse a point event\n"
            "  /house <member_id>                          show a member's house\n"
            "\n"
            "-- Lore (global) --\n"
            "  /lore <char> list                           list all loaded lore cards for character\n"
            "\n"
            "-- Channel-scoped  (prefix: <channel_id> <command>) --\n"
            "  <id> /chaos [char]                          trigger chaos chamber post (optional character)\n"
            "  <id> /lore <char> find [-m N]               scan and store new lore (default N=150)\n"
            "  <id> /count [N]                             count messages in channel\n"
            "  <id> /dump [N]                              dump last N messages (default 200) to lore_scrapes/\n"
            "  <id> /preview <char> <prompt>               run prompt, print, do NOT post to Discord\n"
            "  <id> /send <char> <prompt>                  run prompt and post to Discord (char required)",
            s.llm_provider,
        )
        if house_point_tracker is not None:
            logger.info("\n%s", house_points_terminal_help())
        return True

    if normalized == "/llm on":
        set_primary_enabled(True)
        return True

    if normalized == "/llm off":
        set_primary_enabled(False)
        return True

    if normalized in {"/llm status", "/llm"}:
        logger.info("LLM status: %s", llm_status())
        return True

    if normalized == "/budget":
        daily = budget_module.get_daily_spend()
        hourly = budget_module.get_hourly_spend()
        logger.info(
            "Budget — spent: $%.4f/hr (limit $%.2f)  $%.4f/day (limit $%.2f)",
            hourly, s.budget_hourly_limit_usd,
            daily, s.budget_daily_limit_usd,
        )
        return True

    # Lore global command: /lore <char> list
    if normalized.startswith("/lore "):
        rest = command.strip()[len("/lore "):].strip()  # preserve case for character name
        parts = rest.split()
        if not parts:
            logger.info("Usage: /lore <character> list")
            return True

        char_name = parts[0]
        subcommand = parts[1].lower() if len(parts) > 1 else ""

        pers = find_personality_by_name(char_name)
        if pers is None:
            names = ", ".join(p.name for p in s.personalities)
            logger.info("Unknown character %r. Available: %s", char_name, names)
            return True

        char_name = pers.name  # normalize case

        if subcommand == "list":
            if not pers.lore_cards:
                logger.info("%s has no lore cards loaded", char_name)
            else:
                lines = [f"{char_name} lore ({len(pers.lore_cards)} cards):"]
                for card in pers.lore_cards:
                    triggers_preview = ", ".join(card.triggers[:3])
                    snippet = card.content[:120] + ("…" if len(card.content) > 120 else "")
                    lines.append(f"  [{card.title}]  triggers: {triggers_preview}")
                    lines.append(f"    {snippet}")
                logger.info("\n".join(lines))
            return True

        logger.info("Unknown lore subcommand %r. Available: list", subcommand)
        return True

    return False


def handle_house_points_terminal(command: str) -> bool:
    if house_point_tracker is None:
        logger.info("House points are disabled")
        return True
    try:
        parts = shlex.split(command)
    except ValueError as error:
        logger.info("Could not parse house-point command: %s", error)
        return True

    normalized = [part.casefold() for part in parts]
    try:
        if normalized in (["/points", "help"], ["/points", "?"]):
            logger.info("\n%s", house_points_terminal_help())
            return True

        if normalized == ["/points"]:
            logger.info("House points: %s", format_standings(house_point_tracker.standings()))
            return True

        if normalized and normalized[0] == "/house":
            if len(parts) != 2:
                raise ValueError("Usage: /house <member_id>")
            logger.info("%s", house_point_tracker.expulsion_status(int(parts[1])))
            return True

        if len(parts) >= 2 and normalized[:2] == ["/points", "history"]:
            house = None
            limit = 10
            if len(parts) >= 3:
                if parts[2].isdigit():
                    limit = int(parts[2])
                else:
                    house = parts[2]
            if len(parts) >= 4:
                limit = int(parts[3])
            logger.info("\n%s", format_point_history(house_point_tracker.history(house, limit)))
            return True

        if len(parts) >= 5 and normalized[:2] == ["/points", "change"]:
            member_id = int(parts[2])
            delta = int(parts[3])
            reason = " ".join(parts[4:]).strip()
            event = house_point_tracker.change_points(
                actor="Terminal",
                member_user_id=member_id,
                delta=delta,
                reason=reason,
            )
            logger.info(
                "Recorded point event #%s: %s %+.0f for %s. Standings: %s",
                event.event_id,
                event.house,
                event.delta,
                event.member_name,
                format_standings(house_point_tracker.standings()),
            )
            return True

        if len(parts) >= 4 and normalized[:2] == ["/points", "reverse"]:
            event = house_point_tracker.reverse_event(int(parts[2]), " ".join(parts[3:]))
            logger.info(
                "Recorded reversal #%s: %s %+.0f for %s. Standings: %s",
                event.event_id,
                event.house,
                event.delta,
                event.member_name,
                format_standings(house_point_tracker.standings()),
            )
            return True
    except (TypeError, ValueError) as error:
        logger.info("House-point command rejected: %s", error)
        return True

    logger.info("\n%s", house_points_terminal_help())
    return True


def house_points_terminal_help() -> str:
    channel_id = settings.house_points_announcement_channel_id
    destination = channel_label(channel_id) if channel_id else "no channel configured"
    return (
        "-- HOUSE POINTS --\n"
        "Snape and Dumbledore can award or deduct points during Discord replies.\n"
        "Terminal controls:\n"
        "  /points                                      current weekly standings\n"
        "  /points history [house] [limit]              recent recorded changes\n"
        "  /points change <member_id> <+/-N> <reason>   add or deduct points\n"
        "  /points reverse <event_id> <reason>          undo one recorded change\n"
        "  /house <member_id>                           verified member and house\n"
        "  /points help                                 show this guide\n"
        f"Weekly result: Friday {settings.house_points_rollover_hour}:00 AM Pacific → {destination}. "
        "Standings then begin a new week; history is retained."
    )


def parse_terminal_command(command: str) -> tuple[int | None, str | None]:
    parts = command.split(maxsplit=1)
    if len(parts) != 2:
        return None, None
    try:
        return int(parts[0]), parts[1].strip()
    except ValueError:
        return None, None


async def trigger_terminal_chaos(channel_id: int, character_name: str | None = None) -> None:
    if get_chaos_channel_config(channel_id) is None:
        logger.warning("%s is not configured under [[chaos_chamber.channels]]", channel_label(channel_id))
        return

    if not is_allowed_channel(channel_id):
        logger.warning("%s is not in allowed_channel_ids", channel_label(channel_id))
        return

    if character_name and find_personality_by_name(character_name) is None:
        names = ", ".join(p.name for p in settings.personalities)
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

    if not settings.personalities:
        logger.warning("No personalities configured")
        return

    personality, remaining_prompt = require_personality_from_prompt(prompt)
    if require_personality and personality is None:
        names = ", ".join(p.name for p in settings.personalities)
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
        names = ", ".join(p.name for p in settings.personalities)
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

    from llm import ask_llm_raw

    # Pass 1: world lore
    logger.info("lore find: running world lore pass…")
    try:
        world_response = await asyncio.to_thread(ask_llm_raw, lore_module.build_world_extraction_prompt(messages_text, personality.lore_cards))
        world_proposals = lore_module.parse_extraction_response(world_response)
        logger.info("lore find: world pass — %d card(s)", len(world_proposals))
        total_proposals.extend(world_proposals)
    except Exception:
        logger.exception("lore find: world pass failed")

    # Pass 2: user profiles
    logger.info("lore find: running user profile pass…")
    try:
        user_response = await asyncio.to_thread(ask_llm_raw, lore_module.build_user_profile_prompt(messages_text, personality.lore_cards))
        user_proposals = lore_module.parse_extraction_response(user_response, default_speaker_only=True)
        logger.info("lore find: profile pass — %d card(s)", len(user_proposals))
        total_proposals.extend(user_proposals)
    except Exception:
        logger.exception("lore find: user profile pass failed")

    if total_proposals:
        stored = lore_module.store_proposals(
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
    for user in mentioned_users:
        if bot_user_id is not None and user.id == bot_user_id:
            continue
        label = f"@{user.display_name} (Discord user ID: {user.id})"
        content = content.replace(f"<@{user.id}>", label)
        content = content.replace(f"<@!{user.id}>", label)

    return re.sub(
        r"<@!?(\d+)>",
        lambda match: f"@Discord user (Discord user ID: {match.group(1)})",
        content,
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


if __name__ == "__main__":
    bot.run(settings.discord_token)
