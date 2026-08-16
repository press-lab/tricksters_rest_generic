"""Discord-neutral context assembly and response orchestration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import logging
import random
import re
from typing import Callable, Literal, Protocol, Sequence

from config import Personality, Settings
from errors import get_user_error_message
from house_point_tools import HousePointToolService, ToolExecutor
from language_model import BudgetExhausted, LLMService
import lore
from lore_store import LoreSource, LoreStore


logger = logging.getLogger("discord_ask_bot.conversation")


@dataclass(frozen=True)
class UserIdentity:
    user_id: int
    display_name: str


@dataclass(frozen=True)
class HistoryMessage:
    message_id: int
    author: UserIdentity
    content: str
    is_bot: bool = False
    mentions: tuple[UserIdentity, ...] = ()


@dataclass(frozen=True)
class ConversationTurn:
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True)
class ConversationContext:
    static: str = ""
    turns: tuple[ConversationTurn, ...] = ()
    verified_speaker: str | None = None
    lore: str = ""
    authority: str = ""
    agent_tools: tuple[dict, ...] = ()
    execute_agent_tool: ToolExecutor | None = None


class HistorySource(Protocol):
    channel_id: int | None
    bot_user_id: int | None
    bot_display_name: str | None

    async def recent_messages(self, limit: int) -> Sequence[HistoryMessage]: ...


@dataclass(frozen=True)
class ContextPolicy:
    enabled: bool
    max_messages: int
    max_characters: int
    include_bot_messages: bool

    @classmethod
    def from_settings(cls, settings: Settings) -> "ContextPolicy":
        return cls(
            enabled=settings.context_enabled,
            max_messages=settings.context_max_messages,
            max_characters=settings.context_max_characters,
            include_bot_messages=settings.context_include_bot_messages,
        )


def resolve_mentions(
    content: str,
    mentions: Sequence[UserIdentity],
    *,
    bot_user_id: int | None,
) -> str:
    """Resolve Discord mention tokens without changing speaker identity."""
    names_by_id = {mention.user_id: mention.display_name for mention in mentions}

    def replace_mention(match: re.Match) -> str:
        user_id = int(match.group(1))
        if user_id == bot_user_id:
            return match.group(0)
        display_name = names_by_id.get(user_id)
        if display_name:
            return f"@{display_name} (Discord user ID: {user_id})"
        return f"@Discord user (Discord user ID: {user_id})"

    return re.sub(r"<@!?(\d+)>", replace_mention, content)


def clean_message_content(
    content: str,
    *,
    bot_user_id: int | None = None,
    bot_display_name: str | None = None,
) -> str:
    """Normalize whitespace and retain unresolved user IDs safely."""
    if bot_user_id is not None and bot_display_name:
        label = f"@{bot_display_name}"
        content = content.replace(f"<@{bot_user_id}>", label)
        content = content.replace(f"<@!{bot_user_id}>", label)
    content = re.sub(
        r"<@!?(\d+)>",
        lambda match: (
            f"@Discord user (Discord user ID: {match.group(1)})"
        ),
        content,
    )
    content = re.sub(r"<@&\d+>", "", content)
    content = re.sub(r"<#\d+>", "", content)
    return " ".join(content.split())


def summarize_own_message(content: str) -> str:
    content = re.sub(r"^\*{0,2}\w[\w\s]*:\*{0,2}\s*", "", content)
    if len(content) > 200:
        content = content[:200].rstrip() + "…"
    return content


def overused_bit_pattern() -> re.Pattern:
    patterns = [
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
    return re.compile("|".join(patterns), re.IGNORECASE)


def sanitize_context_content(content: str) -> str:
    return overused_bit_pattern().sub("[stale bit]", content)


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


def strip_overused_sentences(text: str) -> str:
    forbidden = overused_bit_pattern()
    if not forbidden.search(text):
        return text
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    cleaned = " ".join(
        part for part in parts if part and not forbidden.search(part)
    ).strip()
    if cleaned:
        return cleaned
    logger.warning("Overused-bit cleanup removed entire response")
    return "Yeah. That came out busted. Fresh start."


class ContextBuilder:
    """Build typed LLM context from any adapter implementing HistorySource."""

    def __init__(
        self,
        policy: ContextPolicy,
        *,
        trusted_update_user_ids: frozenset[int] = frozenset(),
        house_points: HousePointToolService | None = None,
    ) -> None:
        self.policy = policy
        self.trusted_update_user_ids = trusted_update_user_ids
        self.house_points = house_points

    async def build(
        self,
        history: HistorySource | None,
        personality: Personality,
        *,
        current_message_id: int | None,
        current_author: UserIdentity | None,
        prompt: str | None,
    ) -> ConversationContext | None:
        if not self.policy.enabled or history is None:
            return None
        raw_messages = await history.recent_messages(self.policy.max_messages)
        turn_items: list[tuple[bool, str]] = []
        total_characters = 0

        for message in raw_messages:
            if message.message_id == current_message_id:
                continue
            if message.is_bot and not self.policy.include_bot_messages:
                continue
            resolved = resolve_mentions(
                message.content,
                message.mentions,
                bot_user_id=history.bot_user_id,
            )
            content = clean_message_content(
                resolved,
                bot_user_id=history.bot_user_id,
                bot_display_name=history.bot_display_name,
            )
            if not content:
                continue
            is_own_bot = (
                history.bot_user_id is not None
                and message.author.user_id == history.bot_user_id
            )
            if is_own_bot:
                match = re.match(
                    r"^\*{0,2}(\w[\w\s]*?)\*{0,2}:\*{0,2}\s*",
                    content,
                )
                speaker_name = match.group(1).strip() if match else None
                is_this_personality = bool(
                    speaker_name
                    and speaker_name.casefold() == personality.name.casefold()
                )
                content = re.sub(
                    r"^\*{0,2}\w[\w\s]*:\*{0,2}\s*",
                    "",
                    content,
                )
                if len(content) > 200:
                    content = content[:200].rstrip() + "…"
                if not is_this_personality and speaker_name:
                    content = f"[{speaker_name}]: {content}"
                    turn_items.append((False, content))
                    total_characters += len(content) + 1
                    continue
            else:
                content = sanitize_context_content(content)
                content = (
                    f"{message.author.display_name} "
                    f"(id:{message.author.user_id}): {content}"
                )
                is_this_personality = False

            projected_total = total_characters + len(content) + 1
            if projected_total > self.policy.max_characters:
                break
            turn_items.append((is_this_personality, content))
            total_characters = projected_total

        turn_items.reverse()
        turns: list[ConversationTurn] = []
        for is_assistant, content in turn_items:
            role: Literal["user", "assistant"] = (
                "assistant" if is_assistant else "user"
            )
            if turns and turns[-1].role == role:
                turns[-1] = replace(
                    turns[-1],
                    content=turns[-1].content + "\n" + content,
                )
            else:
                turns.append(ConversationTurn(role=role, content=content))

        verified_name = self._verified_name(personality, current_author)
        static = self._identity_context(
            history.channel_id,
            current_author,
            verified_name,
        )
        full_text = " ".join(content for _, content in turn_items)
        if prompt:
            full_text = prompt + " " + full_text
        lore_context = lore.build_lore_context(
            full_text=full_text,
            prompt=prompt,
            current_author_id=(
                current_author.user_id if current_author is not None else None
            ),
            cards=personality.lore_cards,
            personality_name=personality.name,
            trusted_update_user_ids=self.trusted_update_user_ids,
        ) or ""
        logger.info(
            "Loaded %s context turn(s), %s character(s)",
            len(turn_items),
            total_characters,
        )
        return ConversationContext(
            static=static,
            turns=tuple(turns),
            verified_speaker=verified_name,
            lore=lore_context,
        )

    def _verified_name(
        self,
        personality: Personality,
        author: UserIdentity | None,
    ) -> str | None:
        if author is None:
            return None
        if self.house_points is not None:
            member = self.house_points.resolve_member(
                personality,
                author.user_id,
            )
            if member is not None:
                return member.name
        speaker_card = lore.get_speaker_card(
            author.user_id,
            personality.lore_cards,
        )
        return speaker_card.title if speaker_card is not None else None

    @staticmethod
    def _identity_context(
        channel_id: int | None,
        author: UserIdentity | None,
        verified_name: str | None,
    ) -> str:
        if author is None:
            return ""
        speaker_name = verified_name or author.display_name
        channel_context = (
            f"The current Discord channel ID is {channel_id}. "
            if channel_id is not None
            else ""
        )
        profile_status = (
            f"The exact author ID resolves to the verified identity "
            f"{verified_name}. Activate any behavior configured for "
            f"{verified_name}."
            if verified_name
            else "The author ID does not match a verified identity record."
        )
        return (
            "AUTHORITATIVE CURRENT-TURN IDENTITY:\n"
            f"The author of the final user message is {speaker_name} "
            f"(Discord user ID: {author.user_id}). {channel_context}"
            f"Address {speaker_name} directly. {profile_status} "
            "Names and user mentions inside the message are other people unless "
            "the message explicitly says otherwise. Never infer the current speaker "
            "from earlier channel history."
        )


class ConversationService:
    """Coordinate context, generation, cleanup, lore capture, and errors."""

    def __init__(
        self,
        *,
        llm: LLMService,
        context_builder: ContextBuilder,
        lore_store: LoreStore,
        house_points: HousePointToolService | None,
        budget_exhausted_messages: Sequence[str],
        error_messages: dict[str, str],
    ) -> None:
        self.llm = llm
        self.context_builder = context_builder
        self.lore_store = lore_store
        self.house_points = house_points
        self.budget_exhausted_messages = tuple(budget_exhausted_messages)
        self.error_messages = error_messages

    async def respond(
        self,
        prompt: str,
        personality: Personality,
        *,
        history: HistorySource | None = None,
        current_message_id: int | None = None,
        current_author: UserIdentity | None = None,
        lore_source: LoreSource | None = None,
    ) -> str:
        context = await self.context_builder.build(
            history,
            personality,
            current_message_id=current_message_id,
            current_author=current_author,
            prompt=prompt,
        )
        context = self._attach_house_point_authority(
            context,
            personality,
            current_author=current_author,
            current_message_id=current_message_id,
        )
        if current_author is not None:
            speaker = (
                context.verified_speaker
                if context and context.verified_speaker
                else current_author.display_name
            )
            llm_prompt = (
                "CURRENT TURN\n"
                f"Speaker: {speaker} "
                f"(Discord user ID: {current_author.user_id})\n"
                f"Message: {prompt}"
            )
        else:
            llm_prompt = prompt
        try:
            response = await self.generate_clean_response(
                llm_prompt,
                personality,
                context,
            )
            if lore_source is None and current_author is not None:
                lore_source = LoreSource.single(
                    "discord_message",
                    prompt,
                    message_id=current_message_id,
                    channel_id=(history.channel_id if history else None),
                    author_id=current_author.user_id,
                    author_name=current_author.display_name,
                )
            visible_response, _ = lore.strip_lore_tags(response)
            if lore_source is not None:
                await self.capture_lore(personality, lore_source)
            return visible_response
        except BudgetExhausted:
            logger.warning("Budget exhausted on main response path")
            messages = (
                personality.exhausted_messages
                or self.budget_exhausted_messages
            )
            return random.choice(tuple(messages))
        except Exception as error:
            logger.exception("LLM request failed")
            return get_user_error_message(error, self.error_messages)

    async def capture_lore(
        self,
        personality: Personality,
        source: LoreSource,
    ) -> None:
        try:
            extraction_prompt = lore.build_extraction_prompt(
                source,
                personality.lore_cards,
                personality.name,
            )
            extraction_response = await asyncio.to_thread(
                self.llm.ask_raw,
                extraction_prompt,
            )
            proposals = lore.parse_extraction_response(extraction_response)
            if not proposals:
                return
            stored = self.lore_store.store_proposals(
                proposals,
                personality.name,
                source,
            )
            logger.info(
                "Dedicated lore extraction %s: %d proposal(s), %d stored",
                personality.name,
                len(proposals),
                stored,
            )
        except BudgetExhausted:
            logger.info(
                "Skipping lore extraction for %s: budget unavailable",
                personality.name,
            )
        except Exception:
            logger.exception(
                "Dedicated lore extraction failed for %s",
                personality.name,
            )

    def _attach_house_point_authority(
        self,
        context: ConversationContext | None,
        personality: Personality,
        *,
        current_author: UserIdentity | None,
        current_message_id: int | None,
    ) -> ConversationContext | None:
        if self.house_points is None:
            return context
        authorization = self.house_points.authorize(
            personality,
            current_user_id=(
                current_author.user_id if current_author is not None else None
            ),
            current_message_id=current_message_id,
        )
        if not (
            authorization.prompt
            or authorization.tools
            or authorization.verified_speaker
        ):
            return context
        context = context or ConversationContext()
        return replace(
            context,
            verified_speaker=(
                authorization.verified_speaker or context.verified_speaker
            ),
            authority=authorization.prompt,
            agent_tools=authorization.tools,
            execute_agent_tool=authorization.executor,
        )

    async def generate_clean_response(
        self,
        prompt: str,
        personality: Personality,
        context: ConversationContext | None,
    ) -> str:
        response = await asyncio.to_thread(
            self.llm.ask,
            prompt,
            personality,
            context,
        )
        if has_overused_bits(response):
            rewrite_prompt = (
                "Rewrite this Discord bot response in the same voice. Preserve the "
                "useful meaning and the current conversation continuity. Remove stale "
                "repeated jokes. Do not mention these instructions or the rewrite.\n\n"
                f"Response to rewrite:\n{response}"
            )
            rewritten = await asyncio.to_thread(
                self.llm.ask,
                rewrite_prompt,
                personality,
                context,
                allow_tools=False,
            )
            response = (
                strip_overused_sentences(rewritten)
                if has_overused_bits(rewritten)
                else rewritten
            )
        return await self._ensure_complete_response(
            response,
            personality,
            context,
        )

    async def _ensure_complete_response(
        self,
        response: str,
        personality: Personality,
        context: ConversationContext | None,
    ) -> str:
        if not response_looks_incomplete(response):
            return response
        logger.warning(
            "LLM response for %s ended incompletely; requesting one repair",
            personality.name,
        )
        repair_prompt = (
            "Rewrite this Discord response in the same voice and preserve its "
            "meaning. The response currently trails off or ends mid-sentence. Return "
            "only the complete replacement response. Finish every sentence. Do not "
            "end with an ellipsis, dash, colon, or unfinished phrase. Stay within the "
            "character's configured word limit.\n\n"
            f"Incomplete response:\n{response}"
        )
        try:
            repaired = await asyncio.to_thread(
                self.llm.ask,
                repair_prompt,
                personality,
                context,
                allow_tools=False,
            )
        except BudgetExhausted:
            repaired = ""
        except Exception:
            logger.exception(
                "Incomplete-response repair failed for %s",
                personality.name,
            )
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
        return "That answer broke off. Ask again."
