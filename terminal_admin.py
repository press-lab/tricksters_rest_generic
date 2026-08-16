"""Terminal/admin command adapter independent of Discord implementation details."""

from __future__ import annotations

import asyncio
import logging
import shlex
from typing import Protocol

import budget
from application import Application
from house_points import format_history, format_standings


logger = logging.getLogger("discord_ask_bot.terminal")


class AdminOperations(Protocol):
    async def wait_until_ready(self) -> None: ...

    def is_closed(self) -> bool: ...

    def channel_label(self, channel_id: int) -> str: ...

    async def trigger_chaos(
        self,
        channel_id: int,
        character_name: str | None,
    ) -> None: ...

    async def count_messages(self, channel_id: int, limit: int) -> None: ...

    async def dump_messages(self, channel_id: int, limit: int) -> None: ...

    async def find_lore(
        self,
        channel_id: int,
        character_name: str,
        max_messages: int,
    ) -> None: ...

    async def trigger_prompt(
        self,
        channel_id: int,
        prompt: str,
        *,
        post_to_discord: bool,
        require_personality: bool = False,
    ) -> None: ...


class TerminalAdmin:
    def __init__(
        self,
        application: Application,
        operations: AdminOperations,
    ) -> None:
        self.application = application
        self.operations = operations

    async def run(self) -> None:
        await self.operations.wait_until_ready()
        logger.info(
            "Terminal commands ready. Global: /llm [on|off|status], "
            "/budget, /points, /help, /lore <char> list. Channel commands "
            "start with <channel_id>."
        )
        if self.application.house_point_tracker is not None:
            logger.info("\n%s", self.house_points_help())
        while not self.operations.is_closed():
            try:
                command = await asyncio.to_thread(input, "> ")
            except EOFError:
                logger.info("Terminal input closed; terminal commands disabled")
                return
            except Exception:
                logger.exception("Terminal command input failed")
                return
            command = command.strip()
            if command:
                await self.handle(command)

    async def handle(self, command: str) -> None:
        if self._handle_global(command):
            return
        channel_id, prompt = parse_terminal_command(command)
        if channel_id is None or prompt is None:
            logger.info(self.usage())
            return
        if prompt == "/chaos" or prompt.startswith("/chaos "):
            parts = prompt.split(maxsplit=1)
            character = parts[1].strip() if len(parts) > 1 else None
            await self.operations.trigger_chaos(channel_id, character)
            return
        if prompt.startswith("/count"):
            parts = prompt.split()
            limit = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 2000
            await self.operations.count_messages(channel_id, limit)
            return
        if prompt.startswith("/dump"):
            parts = prompt.split()
            limit = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 200
            await self.operations.dump_messages(channel_id, limit)
            return
        if prompt.startswith("/lore "):
            parts = prompt[len("/lore ") :].strip().split()
            if len(parts) < 2 or parts[1].casefold() != "find":
                logger.info("Usage: <id> /lore <character> find [-m N]")
                return
            max_messages = 150
            for index, argument in enumerate(parts[2:]):
                remaining = parts[index + 3 :]
                if argument == "-m" and remaining and remaining[0].isdigit():
                    max_messages = int(remaining[0])
                    break
            await self.operations.find_lore(
                channel_id,
                parts[0],
                max_messages,
            )
            return
        if prompt.startswith("/send "):
            await self.operations.trigger_prompt(
                channel_id,
                prompt[len("/send ") :].strip(),
                post_to_discord=True,
                require_personality=True,
            )
            return
        if prompt.startswith("/preview "):
            prompt = prompt[len("/preview ") :].strip()
        else:
            logger.info(
                "Freeform terminal prompts are preview-only. Use /send to post "
                "publicly."
            )
        await self.operations.trigger_prompt(
            channel_id,
            prompt,
            post_to_discord=False,
        )

    def _handle_global(self, command: str) -> bool:
        normalized = command.strip().casefold()
        tracker = self.application.house_point_tracker
        settings = self.application.settings
        if normalized.startswith("/points") or normalized.startswith("/house "):
            return self._handle_house_points(command)
        if normalized in {"/help", "help"}:
            logger.info(self.usage())
            if tracker is not None:
                logger.info("\n%s", self.house_points_help())
            return True
        if normalized == "/llm on":
            self.application.llm.set_primary_enabled(True)
            return True
        if normalized == "/llm off":
            self.application.llm.set_primary_enabled(False)
            return True
        if normalized in {"/llm status", "/llm"}:
            logger.info("LLM status: %s", self.application.llm.status())
            return True
        if normalized == "/budget":
            logger.info(
                "Budget — spent: $%.4f/hr (limit $%.2f)  "
                "$%.4f/day (limit $%.2f)",
                budget.get_hourly_spend(),
                settings.budget_hourly_limit_usd,
                budget.get_daily_spend(),
                settings.budget_daily_limit_usd,
            )
            return True
        if normalized.startswith("/lore "):
            parts = command.strip()[len("/lore ") :].strip().split()
            if not parts:
                logger.info("Usage: /lore <character> list")
                return True
            personality = self.application.personalities.find(parts[0])
            if personality is None:
                names = ", ".join(
                    p.name for p in self.application.personalities.personalities
                )
                logger.info("Unknown character %r. Available: %s", parts[0], names)
                return True
            subcommand = parts[1].casefold() if len(parts) > 1 else ""
            if subcommand != "list":
                logger.info("Unknown lore subcommand %r. Available: list", subcommand)
                return True
            if not personality.lore_cards:
                logger.info("%s has no lore cards loaded", personality.name)
                return True
            lines = [
                f"{personality.name} lore ({len(personality.lore_cards)} cards):"
            ]
            for card in personality.lore_cards:
                triggers = ", ".join(card.triggers[:3])
                snippet = card.content[:120] + (
                    "…" if len(card.content) > 120 else ""
                )
                lines.append(f"  [{card.title}]  triggers: {triggers}")
                lines.append(f"    {snippet}")
            logger.info("\n".join(lines))
            return True
        return False

    def _handle_house_points(self, command: str) -> bool:
        tracker = self.application.house_point_tracker
        if tracker is None:
            logger.info("House points are disabled")
            return True
        try:
            parts = shlex.split(command)
            normalized = [part.casefold() for part in parts]
            if normalized in (["/points", "help"], ["/points", "?"]):
                logger.info("\n%s", self.house_points_help())
                return True
            if normalized == ["/points"]:
                logger.info("House points: %s", format_standings(tracker.standings()))
                return True
            if normalized and normalized[0] == "/house":
                if len(parts) != 2:
                    raise ValueError("Usage: /house <member_id>")
                logger.info("%s", tracker.expulsion_status(int(parts[1])))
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
                logger.info("\n%s", format_history(tracker.history(house, limit)))
                return True
            if len(parts) >= 5 and normalized[:2] == ["/points", "change"]:
                event = tracker.change_points(
                    actor="Terminal",
                    member_user_id=int(parts[2]),
                    delta=int(parts[3]),
                    reason=" ".join(parts[4:]).strip(),
                )
                logger.info(
                    "Recorded point event #%s: %s %+.0f for %s. Standings: %s",
                    event.event_id,
                    event.house,
                    event.delta,
                    event.member_name,
                    format_standings(tracker.standings()),
                )
                return True
            if len(parts) >= 4 and normalized[:2] == ["/points", "reverse"]:
                event = tracker.reverse_event(
                    int(parts[2]),
                    " ".join(parts[3:]),
                )
                logger.info(
                    "Recorded reversal #%s: %s %+.0f for %s. Standings: %s",
                    event.event_id,
                    event.house,
                    event.delta,
                    event.member_name,
                    format_standings(tracker.standings()),
                )
                return True
        except (TypeError, ValueError) as error:
            logger.info("House-point command rejected: %s", error)
            return True
        logger.info("\n%s", self.house_points_help())
        return True

    def house_points_help(self) -> str:
        settings = self.application.settings
        channel_id = settings.house_points_announcement_channel_id
        destination = (
            self.operations.channel_label(channel_id)
            if channel_id
            else "no channel configured"
        )
        return (
            "-- HOUSE POINTS --\n"
            "Snape and Dumbledore can award or deduct points during Discord "
            "replies.\n"
            "Terminal controls:\n"
            "  /points                                      current weekly standings\n"
            "  /points history [house] [limit]              recent changes\n"
            "  /points change <member_id> <+/-N> <reason>   add/deduct points\n"
            "  /points reverse <event_id> <reason>          reverse one change\n"
            "  /house <member_id>                           member and house\n"
            f"Weekly result: Friday {settings.house_points_rollover_hour}:00 AM "
            f"Pacific → {destination}. Standings then begin a new week; history "
            "is retained."
        )

    @staticmethod
    def usage() -> str:
        return (
            "Terminal: /llm [on|off|status] | /budget | /points | /help | "
            "/lore <char> list | <id> /chaos [char] | "
            "<id> /lore <char> find [-m N] | <id> /count [N] | "
            "<id> /dump [N] | <id> /preview <char> <prompt> | "
            "<id> /send <char> <prompt>"
        )


def parse_terminal_command(command: str) -> tuple[int | None, str | None]:
    parts = command.split(maxsplit=1)
    if len(parts) != 2:
        return None, None
    try:
        return int(parts[0]), parts[1].strip()
    except ValueError:
        return None, None
