import asyncio
import logging
import random
import re
import time

import discord
from discord import app_commands

from config import settings
from deterministic import get_deterministic_response
from errors import get_user_error_message
from llm import ask_llm, BudgetExhausted

# Per-channel timestamp of Krog's last real response (not chaos).
# Used by chaos_chamber_loop to avoid interrupting active conversations.
_last_bot_response: dict[int, float] = {}

def record_bot_response(channel_id: int) -> None:
    _last_bot_response[channel_id] = time.monotonic()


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
        intents.message_content = settings.message_content_intent
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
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


@bot.tree.command(name="ask", description="Ask the configured LLM a question.")
@app_commands.describe(prompt="What you want to ask")
async def ask(interaction: discord.Interaction, prompt: str) -> None:
    if not is_allowed_channel(interaction.channel_id):
        logger.info("/ask ignored in blocked channel %s from %s", channel_label(interaction.channel_id), interaction.user)
        await interaction.response.send_message(
            "Krog is only enabled in the test channel right now.",
            ephemeral=True,
        )
        return

    logger.info("/ask from %s: %s", interaction.user, prompt)
    await interaction.response.defer(thinking=True)

    response = await get_response(prompt, interaction.channel, current_author=interaction.user)

    for chunk in split_discord_message(prepare_for_discord(response)):
        await interaction.followup.send(chunk, allowed_mentions=USER_ALLOWED_MENTIONS)
    record_bot_response(interaction.channel_id)


@bot.tree.command(name="whereami", description="Show Krog's current channel debug info.")
async def whereami(interaction: discord.Interaction) -> None:
    channel_id = interaction.channel_id
    allowed = is_allowed_channel(channel_id)
    await interaction.response.send_message(
        f"channel_id={channel_id}\nallowed={allowed}",
        ephemeral=True,
    )


@bot.tree.command(name="chaos", description="Manually trigger one chaos chamber comment.")
async def chaos(interaction: discord.Interaction) -> None:
    if not is_allowed_channel(interaction.channel_id):
        logger.info("/chaos ignored in blocked channel %s from %s", channel_label(interaction.channel_id), interaction.user)
        await interaction.response.send_message(
            "Krog is only enabled in the test channel right now.",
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

    logger.info("/chaos triggered by %s in %s", interaction.user, channel_label(interaction.channel_id))
    await interaction.response.defer(thinking=True)
    response = await get_chaos_chamber_response(interaction.channel)

    for chunk in split_discord_message(prepare_for_discord(response)):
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
        logger.info("Message ignored because Krog was not mentioned")
        return

    prompt = clean_mention_prompt(message.content)

    # Fetch reply reference once — used for empty-prompt fallback and reply annotation
    ref_content: str | None = None
    ref_author_name: str | None = None
    if message.reference and message.reference.message_id:
        try:
            ref_msg = await message.channel.fetch_message(message.reference.message_id)
            ref_content = clean_message_content(ref_msg.content) or None
            ref_author_name = ref_msg.author.display_name
        except Exception:
            logger.exception("Failed to fetch reply reference")

    if not prompt:
        # Bare @Krog uses the reply reference as the implicit task.
        if ref_content:
            prompt = ref_content
            logger.info("Empty mention — using reply reference as prompt: %s", prompt[:80])
        else:
            prompt = "Someone called your name with no message. Give them one dry line."
    elif ref_content and ref_author_name:
        # Prepend reply context so Krog knows what this message responds to.
        # what this message is responding to, without polluting the channel history
        ref_snippet = ref_content[:100].rstrip() + ("…" if len(ref_content) > 100 else "")
        prompt = f"[replying to {ref_author_name}: \"{ref_snippet}\"]\n{prompt}"

    logger.info("Mention from %s in #%s: %s", message.author, message.channel, prompt)

    async with message.channel.typing():
        if should_jester_comment(prompt):
            response = await get_jester_comment_response(
                prompt,
                message.channel,
                current_message_id=message.id,
                current_author=message.author,
            )
        elif should_poetry_heckle(message.author.id):
            response = await get_poetry_heckle_response(message.channel, current_message_id=message.id)
        else:
            response = await get_response(
                prompt,
                message.channel,
                current_message_id=message.id,
                current_author=message.author,
            )

    for chunk in split_discord_message(prepare_for_discord(response)):
        await message.channel.send(chunk, reference=message, allowed_mentions=USER_ALLOWED_MENTIONS)
    record_bot_response(message.channel.id)


async def get_response(
    prompt: str,
    channel: discord.abc.Messageable | None = None,
    current_message_id: int | None = None,
    current_author: discord.abc.User | None = None,
) -> str:
    deterministic_response = get_deterministic_response(prompt)
    if deterministic_response:
        logger.info("Using deterministic response for prompt: %s", prompt)
        return deterministic_response

    ctx = await get_channel_context(
        channel,
        current_message_id=current_message_id,
        current_author=current_author,
        prompt=prompt,
    )

    try:
        return await generate_clean_llm_response(prompt, ctx)
    except BudgetExhausted:
        logger.warning("Budget exhausted on main response path")
        return get_budget_exhausted_message()
    except Exception as error:
        logger.exception("LLM request failed")
        return get_user_error_message(error)


class ChannelContext:
    """Structured speaker identity plus conversation turns."""
    def __init__(self, static: str, turns: list[dict]):
        self.static = static      # speaker identity system message
        self.turns = turns        # conversation history → proper user/assistant messages


async def get_channel_context(
    channel: discord.abc.Messageable | None,
    current_message_id: int | None = None,
    current_author: discord.abc.User | None = None,
    prompt: str | None = None,
) -> ChannelContext | None:
    if not settings.context_enabled or channel is None or not hasattr(channel, "history"):
        return None

    # Collect messages newest-first
    raw_messages: list[discord.Message] = []
    async for message in channel.history(limit=settings.context_max_messages):
        raw_messages.append(message)

    # Build conversation turns oldest-first, respecting the character budget
    # Process newest-first to apply budget, then reverse for chronological order
    turn_items: list[tuple[bool, str]] = []  # (is_krog, content)
    total_characters = 0

    for message in raw_messages:
        if message.id == current_message_id:
            continue
        if message.author.bot and not settings.context_include_bot_messages:
            continue

        content = clean_message_content(message.content)
        if not content:
            continue

        is_krog = bot.user is not None and message.author.id == bot.user.id

        if is_krog:
            content = summarize_own_message_for_context(content)
        else:
            content = sanitize_context_content(content)
            content = f"{message.author.display_name} (id:{message.author.id}): {content}"

        projected_total = total_characters + len(content) + 1
        if projected_total > settings.context_max_characters:
            break

        turn_items.append((is_krog, content))
        total_characters = projected_total

    turn_items.reverse()  # oldest first

    # Build proper user/assistant turn list
    turns: list[dict] = []
    for is_krog, content in turn_items:
        role = "assistant" if is_krog else "user"
        # Merge consecutive same-role messages (e.g. multiple user messages in a row)
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n" + content
        else:
            turns.append({"role": role, "content": content})

    static_sections: list[str] = []

    if current_author is not None:
        static_sections.append(
            f"Current speaker: {current_author.display_name} (id:{current_author.id}). "
            "Respond directly to this person. "
            "If they appear in the conversation above, that is the same person — not a third party. "
            "You are Krog."
        )

    static = "\n\n".join(static_sections) if static_sections else ""

    logger.info(
        "Loaded %s context turn(s), %s character(s)",
        len(turn_items),
        total_characters,
    )
    return ChannelContext(static=static, turns=turns)


def prepare_for_discord(response: str) -> str:
    """Final pass before a response reaches Discord."""
    return response


def channel_label(channel_id: int) -> str:
    """Return '#name (id)' for log output. Falls back to just the id if not cached."""
    ch = bot.get_channel(channel_id)
    name = getattr(ch, "name", None)
    return f"#{name} ({channel_id})" if name else str(channel_id)


def clean_message_content(content: str) -> str:
    """Normalize whitespace and resolve raw Discord mention tokens.

    <@BOT_ID> / <@!BOT_ID> becomes '@Krog'.
    Other <@ID> user mentions → stripped (they add noise, not signal)
    <@&ID> role mentions      → stripped
    <#ID> channel mentions    → stripped
    """
    if bot.user is not None:
        content = content.replace(f"<@{bot.user.id}>", "@Krog")
        content = content.replace(f"<@!{bot.user.id}>", "@Krog")
    # Strip remaining raw mention tokens
    content = re.sub(r"<@!?\d+>", "", content)
    content = re.sub(r"<@&\d+>", "", content)
    content = re.sub(r"<#\d+>", "", content)
    return " ".join(content.split())


def summarize_own_message_for_context(content: str) -> str:
    """
    Include Krog's prior message so conversation continuity is preserved,
    but truncate long responses to save budget. The context label already
    marks it as Krog, so the model knows not to recycle the bit.
    """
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
        # Hard-banned inherited response tics.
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


async def generate_clean_llm_response(prompt: str, context: "ChannelContext | None") -> str:
    response = await asyncio.to_thread(ask_llm, prompt, context)
    if not has_overused_bits(response):
        return response

    logger.info("LLM response hit overused-bit filter; requesting one rewrite")
    rewrite_prompt = (
        "Rewrite this Discord bot response in the same dry, scrappy voice. "
        "Preserve the useful meaning and the current conversation continuity. "
        "Remove the stale fake paperwork joke and any reused stale nickname. "
        "Do not mention these instructions or the rewrite.\n\n"
        f"Response to rewrite:\n{response}"
    )
    rewritten = await asyncio.to_thread(ask_llm, rewrite_prompt)
    if not has_overused_bits(rewritten):
        return rewritten

    logger.info("Rewritten response still hit overused-bit filter; stripping offending sentences")
    return strip_overused_sentences(rewritten)


def get_budget_exhausted_message() -> str:
    import random
    return random.choice(settings.budget_exhausted_messages)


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
        return f"Krog: {content}"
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


def should_poetry_heckle(author_id: int) -> bool:
    return (
        settings.poetry_heckle_enabled
        and settings.poetry_heckle_trigger_user_id is not None
        and settings.poetry_heckle_target_user_id is not None
        and author_id == settings.poetry_heckle_trigger_user_id
    )


def should_jester_comment(prompt: str) -> bool:
    normalized_prompt = prompt.lower()
    return (
        settings.jester_comment_enabled
        and settings.jester_user_id is not None
        and any(pattern.lower() in normalized_prompt for pattern in settings.jester_trigger_patterns)
    )


async def get_jester_comment_response(
    prompt: str,
    channel: discord.abc.Messageable,
    current_message_id: int | None = None,
    current_author: discord.abc.User | None = None,
) -> str:
    sections: list[str] = []

    # Recent Jester messages.
    jester_context = await get_recent_messages_from_user(
        channel,
        settings.jester_user_id,
        settings.jester_max_messages,
        current_message_id=current_message_id,
    )
    if jester_context:
        sections.append(jester_context)
    else:
        sections.append("The Jester has not said anything in the recent channel history.")

    if current_author is not None:
        sections.append(
            "Current speaker: "
            f"{current_author.display_name} ({current_author.mention}, user_id={current_author.id}). "
            "You are replying directly to this person. Do not talk about them as a separate third party."
        )

    context = "\n\n".join(s for s in sections if s)
    jester_prompt = f"{settings.jester_prompt}\n\nCurrent user message about the Jester:\n{prompt}"
    logger.info("Using Jester comment response path")
    try:
        return await generate_clean_llm_response(jester_prompt, context)
    except BudgetExhausted:
        logger.warning("Budget exhausted on jester path")
        return get_budget_exhausted_message()
    except Exception as error:
        logger.exception("Jester comment LLM request failed")
        return get_user_error_message(error)


async def get_recent_messages_from_user(
    channel: discord.abc.Messageable,
    user_id: int,
    max_messages: int,
    current_message_id: int | None = None,
) -> str | None:
    lines: list[str] = []

    async for message in channel.history(limit=max_messages):
        if message.id == current_message_id or message.author.id != user_id:
            continue

        content = clean_message_content(message.content)
        if content:
            content = sanitize_context_content(content)
            lines.append(format_context_line(message.author, content))

    if not lines:
        return None

    lines.reverse()
    logger.info("Loaded %s Jester context message(s)", len(lines))
    return "\n".join(lines)


async def get_poetry_heckle_response(
    channel: discord.abc.Messageable,
    current_message_id: int | None = None,
) -> str:
    context = await get_last_chat_between_users(
        channel,
        settings.poetry_heckle_trigger_user_id,
        settings.poetry_heckle_target_user_id,
        current_message_id=current_message_id,
    )
    if not context:
        context = "No recent chat between the configured user and target bot was found."

    logger.info("Using poetry heckle response path")
    try:
        return await generate_clean_llm_response(settings.poetry_heckle_prompt, context)
    except BudgetExhausted:
        logger.warning("Budget exhausted on poetry heckle path")
        return get_budget_exhausted_message()
    except Exception as error:
        logger.exception("Poetry heckle LLM request failed")
        return get_user_error_message(error)


async def get_last_chat_between_users(
    channel: discord.abc.Messageable,
    trigger_user_id: int,
    target_user_id: int,
    current_message_id: int | None = None,
) -> str | None:
    lines: list[str] = []
    total_characters = 0

    async for message in channel.history(limit=settings.poetry_heckle_max_messages):
        if message.id == current_message_id:
            continue
        if message.author.id not in {trigger_user_id, target_user_id}:
            continue

        content = clean_message_content(message.content)
        if not content:
            continue

        content = sanitize_context_content(content)
        line = format_context_line(message.author, content)
        projected_total = total_characters + len(line) + 1
        if projected_total > settings.poetry_heckle_max_characters:
            break

        lines.append(line)
        total_characters = projected_total
        if len(lines) >= settings.poetry_heckle_max_context_messages:
            break

    if not lines:
        return None

    lines.reverse()
    logger.info("Loaded %s poetry heckle context message(s)", len(lines))
    return "\n".join(lines)


async def chaos_chamber_loop(channel_config) -> None:
    await bot.wait_until_ready()

    while not bot.is_closed():
        sleep_minutes = random.uniform(channel_config.min_minutes, channel_config.max_minutes)
        logger.info("Chaos chamber %s sleeping for %.1f minute(s)", channel_label(channel_config.channel_id), sleep_minutes)
        await asyncio.sleep(sleep_minutes * 60)

        # If Krog responded recently in this channel, defer until the channel
        # has been quiet for at least min_minutes — avoids interrupting active chat.
        cid = channel_config.channel_id
        last = _last_bot_response.get(cid, 0)
        elapsed_minutes = (time.monotonic() - last) / 60
        if elapsed_minutes < channel_config.min_minutes:
            defer_seconds = (channel_config.min_minutes - elapsed_minutes) * 60
            logger.info(
                "Chaos chamber %s deferring %.1f min (Krog active %.1f min ago)",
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
        async with channel.typing():
            response = await get_chaos_chamber_response(channel)

            if not response:
                logger.info("Chaos chamber suppressed empty response (budget exhausted?)")
                continue

            for chunk in split_discord_message(prepare_for_discord(response)):
                await channel.send(chunk, allowed_mentions=CHAOS_ALLOWED_MENTIONS)


async def terminal_command_loop() -> None:
    await bot.wait_until_ready()
    logger.info(
        "Terminal commands ready. "
        "Global: /llm [on|off|status], /budget, /help. "
        "Channel: <id> /chaos, <id> /preview <prompt>, <id> /send <prompt>"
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
    # Global commands (no channel_id prefix) — checked first
    if handle_global_terminal_command(command):
        return

    # Channel-scoped commands: <channel_id> <command>
    channel_id, prompt = parse_terminal_command(command)
    if channel_id is None or prompt is None:
        logger.info(
            "Usage: /llm [on|off|status]  |  /budget  |  /help  |  "
            "<channel_id> /chaos  |  "
            "<channel_id> /preview <prompt>  |  <channel_id> /send <prompt>"
        )
        return

    if prompt == "/chaos":
        await trigger_terminal_chaos(channel_id)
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

    if prompt.startswith("/send "):
        await trigger_terminal_prompt(channel_id, prompt.removeprefix("/send ").strip(), post_to_discord=True)
        return

    if prompt.startswith("/preview "):
        await trigger_terminal_prompt(channel_id, prompt.removeprefix("/preview ").strip(), post_to_discord=False)
        return

    logger.info("Freeform terminal prompts are preview-only. Use /send to post publicly.")
    await trigger_terminal_prompt(channel_id, prompt, post_to_discord=False)


def handle_global_terminal_command(command: str) -> bool:
    """
    Handle commands that don't need a channel_id.
    Returns True if consumed, False to fall through to channel-scoped parsing.
    """
    from llm import get_primary_enabled, llm_status, set_primary_enabled
    import budget as budget_module
    from config import settings as s

    normalized = command.strip().lower()

    if normalized in {"/help", "help"}:
        logger.info(
            "Terminal commands:\n"
            "\n"
            "-- LLM & budget --\n"
            "  /llm on                              enable primary LLM (%s)\n"
            "  /llm off                             disable LLM responses\n"
            "  /llm status                          show active provider and current spend\n"
            "  /budget                              show spend vs daily/hourly limits\n"
            "\n"
            "-- Channel-scoped  (prefix: <channel_id> <command>) --\n"
            "  <id> /chaos                          trigger chaos chamber post now\n"
            "  <id> /count                          count messages in channel (up to 2000)\n"
            "  <id> /count <N>                      count up to N messages\n"
            "  <id> /preview <prompt>               run prompt, print response, do NOT post to Discord\n"
            "  <id> /send <prompt>                  run prompt and post response to Discord",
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

    return False


def parse_terminal_command(command: str) -> tuple[int | None, str | None]:
    parts = command.split(maxsplit=1)
    if len(parts) != 2:
        return None, None

    try:
        return int(parts[0]), parts[1].strip()
    except ValueError:
        return None, None


async def trigger_terminal_chaos(channel_id: int) -> None:
    if get_chaos_channel_config(channel_id) is None:
        logger.warning("%s is not configured under [[chaos_chamber.channels]]", channel_label(channel_id))
        return

    if not is_allowed_channel(channel_id):
        logger.warning("%s is not in allowed_channel_ids", channel_label(channel_id))
        return

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            logger.exception("Terminal chaos channel could not be fetched")
            return

    logger.info("Terminal triggered chaos in %s", channel_label(channel_id))
    async with channel.typing():
        response = await get_chaos_chamber_response(channel)

        if not response:
            logger.info("Chaos suppressed — budget exhausted")
            return

        for chunk in split_discord_message(prepare_for_discord(response)):
            await channel.send(chunk, allowed_mentions=CHAOS_ALLOWED_MENTIONS)


async def trigger_terminal_prompt(channel_id: int, prompt: str, post_to_discord: bool) -> None:
    if not prompt:
        logger.info("Prompt cannot be empty")
        return

    if not is_allowed_channel(channel_id):
        logger.warning("%s is not in allowed_channel_ids", channel_label(channel_id))
        return

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            logger.exception("Terminal prompt channel could not be fetched")
            return

    logger.info("Terminal prompt %s for %s: %s", "posting" if post_to_discord else "previewing", channel_label(channel_id), prompt)
    async with channel.typing():
        response = await get_response(prompt, channel)

    if not post_to_discord:
        logger.info("Terminal preview response:\n%s", response)
        return

    for chunk in split_discord_message(prepare_for_discord(response)):
        await channel.send(chunk, allowed_mentions=USER_ALLOWED_MENTIONS)
    record_bot_response(channel_id)


def get_chaos_channel_config(channel_id: int | None):
    if channel_id is None:
        return None

    for channel_config in settings.chaos_chamber_channels:
        if channel_config.channel_id == channel_id:
            return channel_config

    return None


async def get_chaos_chamber_response(channel: discord.abc.Messageable) -> str:
    ctx = await build_channel_context(channel)
    try:
        return await generate_clean_llm_response("Say something.", ctx)
    except BudgetExhausted:
        logger.warning("Budget exhausted on chaos chamber path — skipping post")
        return ""
    except Exception as error:
        logger.exception("Chaos chamber LLM request failed")
        return get_user_error_message(error)


def is_allowed_channel(channel_id: int | None) -> bool:
    if channel_id is None or not settings.allowed_channel_ids:
        return True

    return channel_id in settings.allowed_channel_ids


def clean_mention_prompt(content: str) -> str:
    if bot.user is not None:
        content = content.replace(f"<@{bot.user.id}>", "")
        content = content.replace(f"<@!{bot.user.id}>", "")

    return content.strip()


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
