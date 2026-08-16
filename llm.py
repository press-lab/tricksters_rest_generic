"""Compatibility exports for the explicitly constructed language-model service."""

from language_model import (
    BudgetExhausted,
    EmptyProviderResponse,
    ENGLISH_ONLY_INSTRUCTION,
    LLMService,
    UnsafeAgentRetry,
    build_messages,
)


_build_messages = build_messages

__all__ = [
    "BudgetExhausted",
    "EmptyProviderResponse",
    "ENGLISH_ONLY_INSTRUCTION",
    "LLMService",
    "UnsafeAgentRetry",
    "build_messages",
]
