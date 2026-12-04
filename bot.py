import asyncio
from contextlib import asynccontextmanager
import logging
import random
import re
import time

import discord
from discord import app_commands

from config import settings, Personality, ResponseStyle
from deterministic import get_deterministic_response
import lore as lore_module
from errors import get_user_error_message
import event_engine
from event_store import EventStore
from llm import ask_llm, ask_llm_raw, BudgetExhausted
import trivia_card
import trivia_host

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
    if is_guest(personality):
        return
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
        intents.guild_reactions = True
        intents.message_content = settings.message_content_intent
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.events: event_engine.EventEngine | None = None

    async def setup_hook(self) -> None:
        _register_personality_commands(self.tree)
        if trivia_host.ENABLED:
            self.tree.add_command(_build_trivia_group())
            trivia_host.bank()
        events_cfg = event_engine.CONFIG
        if events_cfg.enabled and events_cfg.channel_ids:
            self.events = event_engine.EventEngine(
                self, events_cfg, EventStore(events_cfg.database_path), voice=EventVoice()
            )
            self.tree.add_command(event_engine.build_command_group(self.events))
            self.loop.create_task(self.events.run())
        else:
            logger.info("Daily events disabled: no channels configured")
        guild = discord.Object(id=settings.discord_guild_id)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        logger.info("Synced %s command(s) to guild %s", len(synced), settings.discord_guild_id)
        if settings.chaos_chamber_channels:
            for channel_config in settings.chaos_chamber_channels:
                self.loop.create_task(chaos_chamber_loop(channel_config))
        else:
            logger.info("Chaos chamber disabled: no channels configured")
        self.loop.create_task(terminal_command_loop())


def _make_personality_cmd(p: Personality):
    async def handler(interaction: discord.Interaction, message: str) -> None:
        if not is_allowed_channel(interaction.channel_id):
            await interaction.response.send_message("Not enabled in this channel.", ephemeral=True)
            return
        if not trivia_host.allowed_here(p, interaction.channel_id):
            await interaction.response.send_message(_not_here_message(p), ephemeral=True)
            return
        logger.info("/%s from %s: %s", p.name.lower(), interaction.user, message)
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
        await send_trivia_reply(trivia_host.as_text(response), p, interaction=interaction)
        record_bot_response(interaction.channel_id)

    handler.__name__ = p.name.lower()
    return app_commands.Command(
        name=p.name.lower(),
        description=f"Talk to {p.name}.",
        callback=handler,
    )


def _not_here_message(p: Personality) -> str:
    if trivia_host.is_host(p):
        return f"🎤 {p.name} can only be called in the trivia channel: {trivia_host.trivia_rooms_text()}"
    return f"Only {trivia_host.HOST_NAME} plays in this channel."


def _register_personality_commands(tree: app_commands.CommandTree) -> None:
    for p in settings.personalities:
        if p.hidden:
            continue
        try:
            tree.add_command(_make_personality_cmd(p))
            logger.info("Registered /%s slash command", p.name.lower())
        except Exception:
            logger.exception("Failed to register /%s command", p.name.lower())


def _build_trivia_group() -> app_commands.Group:
    """Deterministic /trivia commands: zero LLM calls, so they work even when the model is down."""
    group = app_commands.Group(name="trivia", description=f"Play trivia with {trivia_host.HOST_NAME}.")

    async def run(interaction: discord.Interaction, tool: str, args: dict | None = None) -> None:
        if not is_allowed_channel(interaction.channel_id) or not trivia_host.channel_enabled(interaction.channel_id):
            await interaction.response.send_message("Trivia isn't enabled in this channel.", ephemeral=True)
            return
        logger.info("/trivia %s from %s: %s", tool, interaction.user, args or {})
        reply = await trivia_host.run_slash(interaction.channel_id, interaction.user, tool, args)
        await send_trivia_reply(reply, trivia_host.host_personality(), interaction=interaction)
        record_bot_response(interaction.channel_id)

    @group.command(name="question", description="Start a new trivia question.")
    @app_commands.describe(category="Optional category or topic, e.g. history, Harry Potter, DBZ", difficulty="Optional difficulty")
    @app_commands.choices(difficulty=[
        app_commands.Choice(name=d, value=d) for d in ("easy", "medium", "hard")
    ])
    async def question(
        interaction: discord.Interaction,
        category: str | None = None,
        difficulty: app_commands.Choice[str] | None = None,
    ) -> None:
        args = {}
        if category:
            args["category"] = category
        if difficulty:
            args["difficulty"] = difficulty.value
        await run(interaction, "get_question", args)

    @group.command(name="hint", description="Get a hint for the current question.")
    async def hint(interaction: discord.Interaction) -> None:
        await run(interaction, "give_hint")

    @group.command(name="skip", description="Give up and reveal the answer.")
    async def skip(interaction: discord.Interaction) -> None:
        await run(interaction, "reveal_answer")

    @group.command(name="appeal", description="Dispute the ruling on your last answer.")
    @app_commands.describe(reason="Why your answer should count")
    async def appeal(interaction: discord.Interaction, reason: str | None = None) -> None:
        await run(interaction, "appeal", {"reason": reason or ""})

    @group.command(name="flag", description="Report the current or last question as wrong or unfair.")
    @app_commands.describe(reason="What's wrong with it")
    async def flag(interaction: discord.Interaction, reason: str | None = None) -> None:
        await run(interaction, "flag_question", {"reason": reason or ""})

    @group.command(name="leaderboard", description="Trivia points leaderboard.")
    @app_commands.describe(period="This week (default) or all time")
    @app_commands.choices(period=[
        app_commands.Choice(name="this week", value="week"),
        app_commands.Choice(name="all time", value="all"),
    ])
    async def leaderboard(interaction: discord.Interaction, period: app_commands.Choice[str] | None = None) -> None:
        text = await asyncio.to_thread(trivia_host.leaderboard_text, period.value if period else "week")
        await interaction.response.send_message(text, allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="me", description="Your trivia points, rank, and streaks.")
    async def me(interaction: discord.Interaction) -> None:
        text = await asyncio.to_thread(trivia_host.player_text, interaction.user.id, interaction.user.display_name)
        await interaction.response.send_message(text, allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="stats", description="Count questions by difficulty, category, or topic.")
    @app_commands.describe(subject="Optional category or topic, e.g. Lord of the Rings", group_by="How to group")
    @app_commands.choices(group_by=[
        app_commands.Choice(name=g, value=g) for g in ("difficulty", "category", "topic")
    ])
    async def stats(
        interaction: discord.Interaction,
        subject: str | None = None,
        group_by: app_commands.Choice[str] | None = None,
    ) -> None:
        if not trivia_host.channel_enabled(interaction.channel_id):
            await interaction.response.send_message("Trivia isn't enabled in this channel.", ephemeral=True)
            return
        text = await asyncio.to_thread(trivia_host.stats_text, subject, group_by.value if group_by else "difficulty")
        await interaction.response.send_message(text, allowed_mentions=USER_ALLOWED_MENTIONS)

    async def admin_reply(interaction: discord.Interaction, text_func, *args) -> None:
        """Answers are spoilers: owner tools reply privately, and only to server managers."""
        if not trivia_host.is_admin(interaction.user):
            await interaction.response.send_message("Only server managers can do that.", ephemeral=True)
            return
        text = await asyncio.to_thread(text_func, *args)
        chunks = split_discord_message(text)
        await interaction.response.send_message(chunks[0], ephemeral=True)
        for chunk in chunks[1:]:
            await interaction.followup.send(chunk, ephemeral=True)

    @group.command(name="browse", description="(Managers) Privately list questions with answers.")
    @app_commands.describe(subject="Optional category or topic", page="Page number")
    async def browse(interaction: discord.Interaction, subject: str | None = None, page: int = 1) -> None:
        await admin_reply(interaction, trivia_host.browse_text, subject, page)

    @group.command(name="flagged", description="(Managers) Privately list questions players flagged.")
    async def flagged(interaction: discord.Interaction) -> None:
        await admin_reply(interaction, trivia_host.flagged_text)

    @group.command(name="restore", description="(Managers) Put a flagged question back in rotation.")
    @app_commands.describe(question_id="The #id from /trivia flagged")
    async def restore(interaction: discord.Interaction, question_id: int) -> None:
        await admin_reply(interaction, trivia_host.restore_text, question_id)

    @group.command(name="categories", description="List trivia categories and topics.")
    @app_commands.describe(category="Optional: show the topics inside one category")
    async def categories(interaction: discord.Interaction, category: str | None = None) -> None:
        await run(interaction, "list_categories", {"category": category} if category else None)

    return group


bot = AskBot()


@bot.event
async def on_ready() -> None:
    logger.info("Logged in as %s (%s)", bot.user, bot.user.id if bot.user else "unknown")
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
    deterministic_response = get_deterministic_response(prompt)
    if deterministic_response:
        logger.info("Using deterministic response for /ask prompt: %s", prompt)
        await interaction.response.send_message(deterministic_response)
        return

    if trivia_host.bob_only_channel(interaction.channel_id):
        personality = trivia_host.host_personality()
    else:
        personality, prompt = require_personality_from_prompt(prompt)
    if personality is None:
        await interaction.response.send_message(get_no_name_message(interaction.channel_id), ephemeral=False)
        return
    if not trivia_host.allowed_here(personality, interaction.channel_id):
        await interaction.response.send_message(_not_here_message(personality), ephemeral=True)
        return
    await interaction.response.defer(thinking=True)

    response = await _get_text_response(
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

    await send_trivia_reply(response, personality, interaction=interaction)
    record_bot_response(interaction.channel_id)


@bot.tree.command(name="whereami", description="Show current channel debug info.")
async def whereami(interaction: discord.Interaction) -> None:
    channel_id = interaction.channel_id
    allowed = is_allowed_channel(channel_id)
    await interaction.response.send_message(
        f"channel_id={channel_id}\nallowed={allowed}",
        ephemeral=True,
    )


@bot.tree.command(name="help", description="How to call a Trickster's Rest character.")
async def help_command(interaction: discord.Interaction) -> None:
    names = ", ".join(p.name for p in settings.personalities) or "none configured"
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
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent) -> None:
    if bot.events is None or bot.user is None or payload.user_id == bot.user.id:
        return
    if payload.member is not None and payload.member.bot:
        return
    name = payload.member.display_name if payload.member is not None else str(payload.user_id)
    try:
        await bot.events.handle_reaction(payload.channel_id, payload.message_id, payload.user_id, name, str(payload.emoji))
    except Exception:
        logger.exception("Daily event failed to handle a reaction")


@bot.event
async def on_interaction(interaction: discord.Interaction) -> None:
    if interaction.type != discord.InteractionType.component:
        return
    try:
        if await trivia_card.handle_press(interaction):
            return
    except Exception:
        logger.exception("Trivia failed to handle a button press")
        return
    if bot.events is None:
        return
    try:
        await bot.events.handle_interaction(interaction)
    except Exception:
        logger.exception("Daily event failed to handle a button press")


@bot.event
async def on_message(message: discord.Message) -> None:
    if bot.events is not None:
        try:
            await bot.events.handle_message(message)
        except Exception:
            logger.exception("Daily event failed to handle a message")

    if message.author.bot or bot.user is None:
        return

    logger.info("Message seen in %s from %s", channel_label(message.channel.id), message.author)

    if not is_allowed_channel(message.channel.id):
        logger.info("Message ignored in blocked channel %s", channel_label(message.channel.id))
        return

    was_mentioned = bot.user in message.mentions

    # Channel-wide trivia: un-addressed messages during a live round are answer attempts.
    if not was_mentioned and trivia_host.channel_enabled(message.channel.id):
        reply = await trivia_host.answer_from_channel(message.channel.id, message.author, message.content)
        if reply in trivia_host.REACTIONS:
            await react_wrong(message, trivia_host.REACTIONS[reply])
            return
        if reply:
            await send_trivia_reply(reply, trivia_host.host_personality(), channel=message.channel, reference=message)
            record_bot_response(message.channel.id)
            return

    if not settings.respond_to_mentions:
        return

    if not was_mentioned:
        logger.info("Message ignored because bot was not mentioned")
        return

    if not settings.personalities:
        logger.warning("No personalities configured — ignoring mention")
        return

    prompt = clean_mention_prompt(message.content)
    deterministic_response = get_deterministic_response(prompt)
    if deterministic_response:
        logger.info("Using deterministic response for mention prompt: %s", prompt)
        await message.channel.send(
            deterministic_response,
            reference=message,
            allowed_mentions=USER_ALLOWED_MENTIONS,
        )
        return

    if trivia_host.bob_only_channel(message.channel.id):
        # Only Bob plays here: every mention goes to him, whatever name was used.
        personality = trivia_host.host_personality()
        prompt = re.sub(rf"(?i)\b{re.escape(personality.name)}\b[,:]?\s*", "", prompt, count=1).strip()
    else:
        personality, prompt = require_personality_from_prompt(prompt)

    # Fetch reply reference early — needed to infer personality from a replied-to bot message
    ref_content: str | None = None
    ref_author_name: str | None = None
    ref_msg: discord.Message | None = None
    if message.reference and message.reference.message_id:
        try:
            ref_msg = await message.channel.fetch_message(message.reference.message_id)
        except Exception:
            logger.exception("Failed to fetch reply reference")

    # If no personality named, check if the user is replying to a specific character's message
    if personality is None and ref_msg is not None and ref_msg.author.id == (bot.user.id if bot.user else None):
        inferred = _personality_from_bot_message(ref_msg.content)
        if inferred:
            personality = inferred
            logger.info("Inferred personality %s from replied-to bot message", personality.name)

    if personality is None and bot.events is not None:
        guest = bot.events.guest_in(message.channel.id)
        if guest:
            personality = guest_personality(guest)

    if personality is None:
        await message.channel.send(get_no_name_message(message.channel.id), reference=message,
                                   allowed_mentions=USER_ALLOWED_MENTIONS)
        return

    if not trivia_host.allowed_here(personality, message.channel.id):
        logger.info("%s is not allowed in %s", personality.name, channel_label(message.channel.id))
        if trivia_host.is_host(personality):
            await message.channel.send(
                _not_here_message(personality), reference=message, allowed_mentions=USER_ALLOWED_MENTIONS,
            )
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

    if response in trivia_host.REACTIONS:
        await react_wrong(message, trivia_host.REACTIONS[response])
        return

    await send_trivia_reply(response, personality, channel=message.channel, reference=message)
    record_bot_response(message.channel.id)


async def send_trivia_reply(
    reply: str,
    personality: Personality | None,
    *,
    channel=None,
    reference: discord.Message | None = None,
    interaction: discord.Interaction | None = None,
) -> None:
    """Send a reply as text chunks. A posted trivia question goes last as an embed with Hint/Next buttons;
    if Discord refuses the embed (no Embed Links), the whole reply goes out as plain text instead."""
    text, embed, view = trivia_card.split_reply(reply)
    chunks = split_discord_message(prepare_for_discord(text, personality)) if text.strip() else []

    async def send(content: str | None, **extra) -> None:
        if interaction is None:
            await channel.send(content, reference=reference, allowed_mentions=USER_ALLOWED_MENTIONS, **extra)
        elif not interaction.response.is_done():
            await interaction.response.send_message(content, allowed_mentions=USER_ALLOWED_MENTIONS, **extra)
        else:
            await interaction.followup.send(content, allowed_mentions=USER_ALLOWED_MENTIONS, **extra)

    if embed is not None:
        try:
            for chunk in chunks:
                await send(chunk)
            await send(None, embed=embed, view=view)
            return
        except discord.Forbidden:
            logger.warning("Embeds refused (give the bot Embed Links); posting the question as text")
            chunks = [reply.card.text]  # the other text already went out above
    for i, chunk in enumerate(chunks):
        # A win message carries a Next button (on its last chunk).
        await send(chunk, **({"view": view} if view is not None and embed is None and i == len(chunks) - 1 else {}))


async def react_wrong(message: discord.Message, emoji: str = "❌") -> None:
    """Wrong trivia guesses get a ❌ (out of guesses: ⛔) instead of a reply, so the channel isn't flooded."""
    try:
        await message.add_reaction(emoji)
    except discord.HTTPException:
        logger.warning("Could not add reaction in %s; replying instead", channel_label(message.channel.id))
        await message.channel.send(emoji, reference=message, allowed_mentions=USER_ALLOWED_MENTIONS)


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


def get_no_name_message(channel_id: int | None = None) -> str:
    names = [p.name for p in settings.personalities
             if not p.hidden and trivia_host.allowed_here(p, channel_id) and
             (channel_id is not None or not trivia_host.is_host(p))]
    name_list = ", ".join(names)
    first = names[0] if names else "someone"
    template = random.choice(_NO_NAME_MESSAGES)
    return template.format(names=name_list, first=first)


_PERSONALITY_ALIASES: dict[str, str] = {
    "vix": "Vixara",
}


def find_personality_by_name(name: str) -> Personality | None:
    name = re.sub(r"^\W+|\W+$", "", name)
    resolved = _PERSONALITY_ALIASES.get(name.lower(), name)
    for p in settings.personalities:
        if p.name.lower() == resolved.lower():
            return p
    guest = bot.events.guest_by_name(resolved) if bot.events is not None and resolved else None
    return guest_personality(guest) if guest else None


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
    everyone = [p for p in settings.personalities if not trivia_host.is_host(p)] or list(settings.personalities)
    candidates = [p for p in everyone if p.name != exclude] if exclude else list(everyone)
    if not candidates:
        candidates = list(everyone)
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


# ---------------------------------------------------------------------------
# Response pipeline
# ---------------------------------------------------------------------------

async def _get_text_response(*args, **kwargs) -> str:
    """get_response for places that can't add a reaction (slash commands, terminal)."""
    return trivia_host.as_text(await get_response(*args, **kwargs))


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

    channel_id = getattr(channel, "id", None)
    if trivia_host.is_host(personality) and trivia_host.channel_enabled(channel_id):
        # Bob runs the game with tools; he skips lore capture to save free-tier requests.
        try:
            return await trivia_host.respond(prompt, llm_prompt, personality, ctx, channel_id, current_author)
        except Exception as error:
            logger.exception("Trivia host failed")
            return get_user_error_message(error)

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
        if personality.lore_cards:
            speaker_card = lore_module.get_speaker_card(current_author.id, personality.lore_cards)
            if speaker_card:
                verified_name = speaker_card.title

    static_sections: list[str] = []
    if current_author is not None:
        speaker_name = verified_name or current_author.display_name
        profile_status = (
            f"The exact author ID matches the {verified_name} speaker profile. "
            f"Activate {verified_name}'s speaker-specific behavior."
            if verified_name
            else "The author ID does not match a speaker-specific behavior profile."
        )
        identity_line = (
            "AUTHORITATIVE CURRENT-TURN IDENTITY:\n"
            f"The author of the final user message is {speaker_name} "
            f"(Discord user ID: {current_author.id}). "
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
                "Resolved current speaker %s (%s) to profile %s for %s",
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

    if bot.events is not None:
        event_note = bot.events.character_context(getattr(channel, "id", None), personality.name)
        if event_note:
            static_sections.append(event_note)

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
        rewritten = await asyncio.to_thread(ask_llm, rewrite_prompt, personality, context)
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


_GUESTS: dict[str, Personality] = {}
_GUEST_EXHAUSTED = ("I need a little rest. Back in a bit.", "My head's spinning. Give me a moment.")


def guest_personality(guest: dict) -> Personality:
    """Today's one-off event guest as a Personality, so it can use the normal reply pipeline."""
    key = guest["name"].lower()
    existing = _GUESTS.get(key)
    if existing is None or existing.system_prompt != guest.get("profile", ""):
        existing = Personality(
            name=guest["name"],
            system_prompt=guest.get("profile", ""),
            exhausted_messages=_GUEST_EXHAUSTED,
            lore_cards=(),
            lore_cards_file=None,
            response_style=ResponseStyle(min_words=1, max_words=int(guest.get("max_words", 60))),
            hidden=True,
            trigger_users=frozenset(),
            ignore_chance=0,
        )
        _GUESTS[key] = existing
    return existing


def is_guest(personality: Personality) -> bool:
    return _GUESTS.get(personality.name.lower()) is personality


class EventVoice:
    """Lets daily events speak as the day's guest through the normal reply pipeline."""

    async def write(self, prompt: str) -> str:
        return await asyncio.to_thread(ask_llm_raw, prompt, True)

    async def say(self, channel, guest: dict, text: str, reference=None) -> None:
        for chunk in split_discord_message(prepare_for_discord(text, guest_personality(guest))):
            await channel.send(chunk, reference=reference, allowed_mentions=USER_ALLOWED_MENTIONS)
            reference = None
        record_bot_response(channel.id)

    async def improvise(self, channel, guest: dict, instruction: str, reference=None) -> None:
        personality = guest_personality(guest)
        try:
            ctx = await get_channel_context(channel, personality)
            response = await generate_clean_llm_response(instruction, personality, ctx)
        except BudgetExhausted:
            logger.info("Event guest %s stays quiet: budget unavailable", guest["name"])
            return
        except Exception:
            logger.exception("Event guest %s failed to improvise", guest["name"])
            return
        visible, _ = lore_module.strip_lore_tags(response)
        if visible.strip():
            await self.say(channel, guest, visible, reference)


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

    if personality is not None and not trivia_host.allowed_here(personality, channel_id):
        logger.warning("Chaos: %s isn't allowed in this channel — picking randomly", personality.name)
        personality = None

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

async def terminal_command_loop() -> None:
    await bot.wait_until_ready()
    logger.info(
        "Terminal commands ready. "
        "Global: /llm [on|off|status], /budget, /help, /lore <char> list. "
        "Channel: <id> /chaos [char], <id> /lore <char> find [-m N], "
        "<id> /preview <char> <prompt>, <id> /send <char> <prompt>"
    )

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
            "Usage: /llm [on|off|status]  |  /budget  |  /help  |  "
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
    from llm import llm_status, set_primary_enabled
    import budget as budget_module
    from config import settings as s

    normalized = command.strip().lower()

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
        response = await _get_text_response(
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
