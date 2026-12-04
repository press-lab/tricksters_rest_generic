"""Trivia question card: an embed with Hint and Next buttons.

Buttons carry the round id in their custom_id ("trivia:hint:42"), so a press is always checked
against the live round and old cards can't act on a newer question. Presses arrive through
bot.py's on_interaction, which keeps working after a restart. Zero LLM calls.
"""
from __future__ import annotations

import logging

import discord

import trivia_host
from trivia_grading import hint_for
from trivia_tools import MAX_HINTS, Card, question_tags

logger = logging.getLogger("discord_ask_bot.trivia")

PREFIX = "trivia:"
FOOTER = "First correct answer in chat wins."
COLOR = discord.Color.gold()


class _CardView(discord.ui.View):
    # Presses are handled by bot.py's on_interaction, so discord.py needn't keep a copy of every card.
    def is_dispatchable(self) -> bool:
        return False


def question_embed(card: Card, hints_used: int = 0) -> discord.Embed:
    embed = discord.Embed(
        title=f"🎯 TRIVIA · {question_tags(card.question, card.topic)}",
        description=card.question.question,
        color=COLOR,
    )
    embed.set_footer(text=FOOTER)
    return _with_hints(embed, card.question.answer, hints_used)


def _with_hints(embed: discord.Embed, answer: str, hints_used: int) -> discord.Embed:
    embed.clear_fields()
    if hints_used:
        lines = [f"**{level}/{MAX_HINTS}** `{hint_for(answer, level)}`" for level in range(1, hints_used + 1)]
        embed.add_field(name="💡 Hints", value="\n".join(lines), inline=False)
    return embed


def card_view(round_id: int, hints_used: int = 0, *, hint: bool = True) -> discord.ui.View:
    view = _CardView(timeout=None)
    if hint:
        view.add_item(discord.ui.Button(
            custom_id=f"{PREFIX}hint:{round_id}", label="Hint", emoji="💡",
            style=discord.ButtonStyle.primary, disabled=hints_used >= MAX_HINTS,
        ))
    view.add_item(discord.ui.Button(
        custom_id=f"{PREFIX}next:{round_id}", label="Next", emoji="⏭️",
        style=discord.ButtonStyle.secondary,
    ))
    return view


def parse_custom_id(custom_id: str) -> tuple[str, int] | None:
    """"trivia:hint:42" -> ("hint", 42). None for anything that isn't one of our buttons."""
    parts = custom_id.split(":")
    if len(parts) != 3 or parts[0] + ":" != PREFIX or parts[1] not in ("hint", "next") or not parts[2].isdigit():
        return None
    return parts[1], int(parts[2])


def split_reply(reply) -> tuple[str, discord.Embed | None, discord.ui.View | None]:
    """The reply's text without the plain-text question, plus its embed and buttons (None if no card)."""
    card = getattr(reply, "card", None)
    if card is None:
        won = getattr(reply, "won_round_id", None)
        if won is not None:  # someone got it right: the win message carries a Next button
            return str(reply), None, card_view(won, hint=False)
        return str(reply), None, None
    text = str(reply).replace(card.text, "").strip()
    return text, question_embed(card), card_view(card.round_id)


async def handle_press(interaction: discord.Interaction) -> bool:
    """Handle a Hint/Next press. Returns False if the button isn't a trivia button."""
    parsed = parse_custom_id((interaction.data or {}).get("custom_id", ""))
    if parsed is None:
        return False
    action, round_id = parsed
    message = interaction.message
    if not trivia_host.channel_enabled(interaction.channel_id) or message is None:
        await interaction.response.send_message("Trivia isn't enabled in this channel.", ephemeral=True)
        return True

    logger.info("Trivia button %s from %s (round %s)", action, interaction.user, round_id)
    result = await trivia_host.press(interaction.channel_id, interaction.user, action, round_id)
    # A question card has an embed; a win message with a Next button is plain text.
    embed = discord.Embed.from_dict(message.embeds[0].to_dict()) if message.embeds else None

    if result.stale:
        # Answered/skipped question: only Next is left. A card from an older round loses its buttons.
        view = card_view(round_id, hint=False) if result.ended else None
        await interaction.response.edit_message(view=view)
        await interaction.followup.send("That question is over.", ephemeral=True)
        return True

    if action == "hint" and embed is not None:
        await interaction.response.edit_message(
            embed=_with_hints(embed, result.answer, result.hints_used), view=card_view(round_id, result.hints_used),
        )
        if result.error:  # e.g. hints were already used up by typing "hint"
            await interaction.followup.send(f"💡 {result.error}", ephemeral=True)
        return True

    # Next: the old card shows its answer and loses its buttons; the new question is posted below it.
    if embed is None:
        await interaction.response.edit_message(view=None)
    else:
        if result.answer:  # None when the question was already answered, which the channel has seen
            embed.add_field(name="📢 Answer", value=f"**{result.answer}**", inline=False)
        await interaction.response.edit_message(embed=embed, view=None)
    await _send_followup(interaction, result.reply)
    return True


async def _send_followup(interaction: discord.Interaction, reply) -> None:
    text, embed, view = split_reply(reply)
    kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
    if embed is not None:
        kwargs.update(embed=embed, view=view)
    try:
        await interaction.followup.send(text or "🎤", **kwargs)
    except discord.Forbidden:
        logger.warning("Embeds refused in %s (give the bot Embed Links); posting the question as text",
                       interaction.channel_id)
        await interaction.followup.send(str(reply), allowed_mentions=discord.AllowedMentions.none())
