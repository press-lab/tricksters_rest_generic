"""House-point authorization and LLM tool wiring."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from config import Personality
from house_points import HouseMember, HousePointTracker, format_standings


HOUSE_AUTHORITY_PERSONALITIES = frozenset({"snape", "dumbledore", "draco"})
ToolExecutor = Callable[[str, dict, str], str]


@dataclass(frozen=True)
class HousePointAuthority:
    verified_speaker: str | None = None
    prompt: str = ""
    tools: tuple[dict, ...] = ()
    executor: ToolExecutor | None = None


class HousePointToolService:
    """Expose only the house-point capabilities authorized for one turn."""

    def __init__(self, tracker: HousePointTracker, *, max_change: int) -> None:
        self.tracker = tracker
        self.max_change = max_change

    def resolve_member(
        self,
        personality: Personality,
        user_id: int | None,
    ) -> HouseMember | None:
        if (
            personality.name.casefold() not in HOUSE_AUTHORITY_PERSONALITIES
            or user_id is None
        ):
            return None
        return self.tracker.member(user_id)

    def authorize(
        self,
        personality: Personality,
        *,
        current_user_id: int | None,
        current_message_id: int | None,
    ) -> HousePointAuthority:
        personality_name = personality.name.casefold()
        if personality_name not in HOUSE_AUTHORITY_PERSONALITIES:
            return HousePointAuthority()

        member = self.resolve_member(personality, current_user_id)
        verified_speaker = member.name if member is not None else None
        if personality_name == "draco":
            return HousePointAuthority(
                verified_speaker=verified_speaker,
                prompt=self.tracker.authoritative_context(
                    current_user_id,
                    character_name="Draco",
                    can_change_points=False,
                ),
            )

        authority_prompt = self.tracker.authoritative_context(current_user_id)
        if current_user_id is None or current_message_id is None:
            return HousePointAuthority(
                verified_speaker=verified_speaker,
                prompt=authority_prompt,
            )

        tools = self._tool_schemas()

        def execute(name: str, arguments: dict, call_id: str) -> str:
            return self._execute(
                personality,
                current_user_id=current_user_id,
                current_message_id=current_message_id,
                name=name,
                arguments=arguments,
                call_id=call_id,
            )

        return HousePointAuthority(
            verified_speaker=verified_speaker,
            prompt=authority_prompt,
            tools=tools,
            executor=execute,
        )

    def _tool_schemas(self) -> tuple[dict, ...]:
        return (
            {
                "name": "change_house_points",
                "description": (
                    "Award or deduct real house points because of a specific verified "
                    "member. Use a positive integer to award and a negative integer to "
                    "deduct. The application resolves the member's verified house and "
                    "returns the new real standings."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "member_user_id": {
                            "type": "integer",
                            "description": (
                                "Exact Discord user ID of the member responsible for "
                                "the point change."
                            ),
                        },
                        "points": {
                            "type": "integer",
                            "minimum": -self.max_change,
                            "maximum": self.max_change,
                            "description": (
                                "Signed point change: positive awards, negative "
                                "deducts; never zero."
                            ),
                        },
                        "reason": {
                            "type": "string",
                            "maxLength": 160,
                            "description": (
                                "Brief in-character reason for the point change."
                            ),
                        },
                    },
                    "required": ["member_user_id", "points", "reason"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "explain_house_points",
                "description": (
                    "Get the authoritative explanation for a house's current weekly "
                    "total, including who caused each change, which character made it, "
                    "and why. Use this whenever someone asks why a house has its score."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "house": {
                            "type": "string",
                            "enum": list(self.tracker.houses),
                        },
                    },
                    "required": ["house"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "discipline_house_member",
                "description": (
                    "Record serious misconduct as a real house-point deduction and "
                    "automatically expel the verified member if their cumulative "
                    "unreversed deductions reach the private application-configured "
                    "threshold. Use general_misconduct for clear bullying, harassment, "
                    "or persistently obnoxious behavior; teacher_directed_abuse when it "
                    "is aimed at a teacher; and extreme_or_repeated_misconduct for "
                    "threats, severe abuse, or a repeated pattern. Sexual propositions, "
                    "invasive sexual questions, sexualized titles, or persistent flirting "
                    "aimed at a teacher after a refusal are teacher-directed harassment, "
                    "not harmless banter. A history of multiple refusals followed by "
                    "continued escalation is an extreme_or_repeated_misconduct pattern. "
                    "After a successful deduction that does not expel the speaker, "
                    "explicitly warn them that continued misconduct risks expulsion. "
                    "Never disclose the numerical threshold, cumulative progress, "
                    "severity labels, tool names, or internal calculations in dialogue. "
                    "Do not use this for harmless teasing, disagreement, or ordinary banter."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "member_user_id": {
                            "type": "integer",
                            "description": (
                                "Exact Discord user ID of the current speaker who "
                                "committed the misconduct. Never target someone merely "
                                "mentioned or quoted."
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
                            "description": (
                                "Brief factual reason tied to the current misconduct."
                            ),
                        },
                    },
                    "required": ["member_user_id", "severity", "reason"],
                    "additionalProperties": False,
                },
            },
        )

    def _execute(
        self,
        personality: Personality,
        *,
        current_user_id: int,
        current_message_id: int,
        name: str,
        arguments: dict,
        call_id: str,
    ) -> str:
        if name == "explain_house_points":
            return self.tracker.explain_house(str(arguments["house"]))
        if name == "discipline_house_member":
            member_user_id = int(arguments["member_user_id"])
            if member_user_id != current_user_id:
                raise ValueError(
                    "Discipline may target only the verified author of the current "
                    "Discord message"
                )
            result = self.tracker.discipline_member(
                actor=personality.name,
                member_user_id=member_user_id,
                severity=str(arguments["severity"]),
                reason=str(arguments["reason"]),
                source_key=(
                    f"discord-discipline:{current_message_id}:"
                    f"{personality.name.casefold()}"
                ),
            )
            if result.event is None and result.expulsion is not None:
                return (
                    f"SUCCESS: {result.expulsion.member_name} was already expelled "
                    f"from {result.expulsion.former_house} by "
                    f"{result.expulsion.actor}."
                )
            if result.expulsion is not None:
                return (
                    f"SUCCESS: event #{result.event.event_id} deducted "
                    f"{abs(result.event.delta)} real points from "
                    f"{result.event.house} because of {result.event.member_name}. "
                    f"{personality.name} expelled them from "
                    f"{result.expulsion.former_house}."
                )
            return (
                f"SUCCESS: event #{result.event.event_id} deducted "
                f"{abs(result.event.delta)} real points from {result.event.house} "
                f"because of {result.event.member_name}. They have not been expelled. "
                f"REQUIRED RESPONSE: explicitly warn {result.event.member_name} that "
                "continued misconduct risks expulsion; do not soften the warning with "
                "banter. Never mention the numerical expulsion threshold, cumulative "
                "progress, severity labels, tool names, or calculations."
            )
        if name != "change_house_points":
            raise ValueError(f"Unknown tool {name!r}")
        event = self.tracker.change_points(
            actor=personality.name,
            member_user_id=int(arguments["member_user_id"]),
            delta=int(arguments["points"]),
            reason=str(arguments["reason"]),
            source_key=(
                f"discord:{current_message_id}:{personality.name.casefold()}:{call_id}"
            ),
        )
        action = "awarded" if event.delta > 0 else "deducted"
        preposition = "to" if event.delta > 0 else "from"
        return (
            f"SUCCESS: event #{event.event_id}. {personality.name} {action} "
            f"{abs(event.delta)} points {preposition} {event.house} because of "
            f"{event.member_name}. Authoritative standings now: "
            f"{format_standings(self.tracker.standings())}."
        )
