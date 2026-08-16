"""Discord-neutral personality lookup, routing, and display formatting."""

from __future__ import annotations

from dataclasses import replace
import random
import re
from typing import Callable, Iterable

from config import LoreCard, Personality


_LEGACY_ALIASES: dict[str, str] = {
    "vix": "Vixara",
}

_NO_NAME_MESSAGES = (
    "You called the hall but named no one. Pick one: {names}.",
    "The Tricksters heard you. Nobody moved. Name one: {names}.",
    "A name helps. Available: {names}.",
    "That summons the hall, not a specific voice. Who did you want? {names}.",
    "All present, none answering. Name your Trickster: {names}.",
)


def configured_call_names(personality: Personality) -> tuple[str, ...]:
    """Return the canonical name and configured aliases in stable order."""
    names: list[str] = []
    seen: set[str] = set()
    for name in (
        personality.name,
        *sorted(personality.aliases, key=str.casefold),
    ):
        normalized = name.casefold()
        if normalized in seen:
            continue
        seen.add(normalized)
        names.append(name)
    return tuple(names)


def format_character_response(
    response: str,
    personality: Personality | None = None,
) -> str:
    """Apply the router-owned character label to a visible response."""
    if personality is None:
        return response
    cleaned = re.sub(
        r"^\*{0,2}\w[\w\s]*\*{0,2}:\*{0,2}\s*",
        "",
        response.lstrip(),
    )
    return f"**{personality.name}:** {cleaned}"


class PersonalityRegistry:
    """Own the live personality snapshot and all name-routing rules."""

    def __init__(
        self,
        personalities: Iterable[Personality],
        *,
        default_personality: str | None = None,
        lore_loader: Callable[[str], tuple[LoreCard, ...]] | None = None,
    ) -> None:
        self._personalities = tuple(personalities)
        self.default_personality = default_personality
        self._lore_loader = lore_loader

    @property
    def personalities(self) -> tuple[Personality, ...]:
        return self._personalities

    @property
    def visible(self) -> tuple[Personality, ...]:
        return tuple(p for p in self._personalities if not p.hidden)

    def find(self, name: str) -> Personality | None:
        normalized = re.sub(r"^\W+|\W+$", "", name).casefold()
        resolved = _LEGACY_ALIASES.get(normalized, normalized).casefold()
        for personality in self._personalities:
            names = configured_call_names(personality)
            if resolved == personality.name.casefold() or any(
                normalized == alias.casefold()
                for alias in names[1:]
            ):
                return personality
        return None

    def resolve(
        self,
        name: str | None,
        *,
        exclude: str | None = None,
    ) -> Personality:
        if name:
            personality = self.find(name)
            if personality is not None:
                return personality

        candidates = (
            tuple(p for p in self._personalities if p.name != exclude)
            if exclude
            else self._personalities
        )
        if not candidates:
            candidates = self._personalities
        if not candidates:
            raise LookupError("No personalities are configured")
        if self.default_personality:
            for personality in candidates:
                if personality.name.casefold() == self.default_personality.casefold():
                    return personality
        return random.choice(candidates)

    def parse_leading(self, prompt: str) -> tuple[Personality | None, str]:
        words = prompt.split()
        if words:
            personality = self.find(words[0])
            if personality is not None:
                return personality, " ".join(words[1:]).strip()
        return None, prompt

    def parse_required(self, prompt: str) -> tuple[Personality | None, str]:
        words = prompt.split()
        for index, word in enumerate(words):
            personality = self.find(word)
            if personality is not None:
                remaining = " ".join(words[:index] + words[index + 1 :]).strip()
                return personality, remaining
        return None, prompt

    def parse_or_resolve(self, prompt: str) -> tuple[Personality, str]:
        personality, remaining = self.parse_leading(prompt)
        if personality is not None:
            return personality, remaining
        return self.resolve(None), prompt

    def from_labeled_response(self, content: str) -> Personality | None:
        match = re.match(
            r"^\*{0,2}(\w[\w\s]*?)\*{0,2}:",
            content.lstrip(),
        )
        return self.find(match.group(1).strip()) if match else None

    def no_name_message(self) -> str:
        names = [
            "/".join(configured_call_names(personality))
            for personality in self.visible
        ]
        name_list = ", ".join(names)
        first = names[0] if names else "someone"
        return random.choice(_NO_NAME_MESSAGES).format(
            names=name_list,
            first=first,
        )

    def update_lore_cards(
        self,
        personality_name: str,
        lore_cards: tuple[LoreCard, ...],
    ) -> Personality:
        """Atomically replace one frozen personality in the live snapshot."""
        current = self.find(personality_name)
        if current is None:
            raise ValueError(f"Personality {personality_name!r} not found")
        updated = replace(current, lore_cards=lore_cards)
        self._personalities = tuple(
            updated if item is current else item
            for item in self._personalities
        )
        return updated

    def reload_lore(self, personality_name: str) -> Personality:
        """Reload one personality through the registry-owned service boundary."""
        if self._lore_loader is None:
            raise RuntimeError("No lore loader is configured for this registry")
        current = self.find(personality_name)
        if current is None:
            raise ValueError(f"Personality {personality_name!r} not found")
        if not current.lore_cards_file:
            raise ValueError(f"{current.name} has no lore_cards_file configured")
        return self.update_lore_cards(
            current.name,
            self._lore_loader(current.lore_cards_file),
        )
