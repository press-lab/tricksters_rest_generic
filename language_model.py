"""Explicitly constructed LLM service and provider fallback boundary."""

from __future__ import annotations

import json
import logging
import threading
from typing import Protocol, Sequence

import httpx
from anthropic import (
    Anthropic,
    APIConnectionError as AnthropicAPIConnectionError,
    APITimeoutError as AnthropicAPITimeoutError,
    RateLimitError as AnthropicRateLimitError,
)
from openai import (
    OpenAI,
    APIConnectionError as OpenAIAPIConnectionError,
    APITimeoutError as OpenAIAPITimeoutError,
    RateLimitError as OpenAIRateLimitError,
)

import budget
from config import Personality, Settings


logger = logging.getLogger("discord_ask_bot.llm")

ENGLISH_ONLY_INSTRUCTION = (
    "AUTHORITATIVE OUTPUT LANGUAGE: Respond only in natural English. "
    "Do not answer in Chinese or any other language, even if the current message, "
    "conversation history, lore, quoted text, or personality examples use another "
    "language. Translate their meaning into English unless the user explicitly asks "
    "you to quote or analyze the original wording."
)


class ContextTurn(Protocol):
    role: str
    content: str


class LLMContext(Protocol):
    static: str
    lore: str
    authority: str
    turns: Sequence[ContextTurn]
    agent_tools: tuple[dict, ...]
    execute_agent_tool: object | None


class BudgetExhausted(Exception):
    """Raised when generation is disabled or no fallback can cover the limit."""


class EmptyProviderResponse(RuntimeError):
    """Raised when a provider returns no usable text."""


class UnsafeAgentRetry(RuntimeError):
    """Raised when retrying an agent turn could repeat an executed tool."""


_TRANSIENT_PROVIDER_ERRORS = (
    AnthropicAPIConnectionError,
    AnthropicAPITimeoutError,
    AnthropicRateLimitError,
    OpenAIAPIConnectionError,
    OpenAIAPITimeoutError,
    OpenAIRateLimitError,
)
_CREDIT_ERROR_MARKERS = (
    "insufficient balance",
    "insufficient_balance",
    "insufficient credit",
    "credit balance",
    "credits exhausted",
    "billing quota",
    "quota exceeded",
)


def _status_code(error: Exception) -> int | None:
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _safe_error_summary(error: Exception) -> str:
    summary = " ".join(str(error).split())
    return summary[:240] or "no provider error message"


def build_messages(
    prompt: str,
    personality: Personality,
    context: LLMContext | None,
) -> list[dict]:
    """Translate the typed conversation context into provider-neutral messages."""
    response_style = (
        f"Keep your response under {personality.response_style.max_words} words. "
        f"Aim for at least {personality.response_style.min_words} words. "
        "Always finish your final sentence completely. Never trail off or end "
        "mid-sentence."
    )
    messages: list[dict] = [
        {"role": "system", "content": ENGLISH_ONLY_INSTRUCTION},
    ]
    if context is not None and context.static:
        messages.append({"role": "system", "content": context.static})
    messages.extend(
        [
            {"role": "system", "content": personality.system_prompt},
            {
                "role": "system",
                "content": (
                    "Do not start your response with your name or any label. "
                    f"Do not write '{personality.name}:' or "
                    f"'**{personality.name}:**'. Speak directly."
                ),
            },
            {"role": "system", "content": response_style},
        ]
    )
    if context is not None and context.lore:
        messages.append({"role": "system", "content": context.lore})
    if context is not None and context.authority:
        messages.append({"role": "system", "content": context.authority})
    if context is not None:
        messages.extend(
            {"role": turn.role, "content": turn.content}
            for turn in context.turns
        )
    messages.append({"role": "user", "content": prompt})
    return messages


def _create_provider_client(
    *,
    api_format: str,
    api_key: str,
    base_url: str,
    timeout: float,
    provider: str,
):
    http_client = httpx.Client(timeout=timeout, trust_env=False)
    if api_format == "anthropic":
        return Anthropic(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            http_client=http_client,
        )
    headers = {}
    if provider == "openrouter":
        headers = {
            "HTTP-Referer": "https://github.com/tricksters-rest",
            "X-OpenRouter-Title": "Tricksters Rest",
        }
    return OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout,
        default_headers=headers,
        http_client=http_client,
    )


class LLMService:
    """Own provider clients, runtime enablement, budget checks, and fallback."""

    def __init__(
        self,
        settings: Settings,
        *,
        primary_client=None,
        fallback_client=None,
    ) -> None:
        self.settings = settings
        self._primary_lock = threading.Lock()
        self._primary_enabled = settings.llm_primary_enabled
        self._client = primary_client or _create_provider_client(
            api_format=settings.llm_api_format,
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            timeout=settings.llm_timeout_seconds,
            provider=settings.llm_provider,
        )
        if settings.llm_fallback_enabled:
            self._fallback_client = fallback_client or _create_provider_client(
                api_format=settings.llm_fallback_api_format,
                api_key=settings.llm_fallback_api_key or "",
                base_url=settings.llm_fallback_base_url,
                timeout=settings.llm_fallback_timeout_seconds,
                provider=settings.llm_fallback_provider,
            )
        else:
            self._fallback_client = None

    def set_primary_enabled(self, enabled: bool) -> None:
        with self._primary_lock:
            self._primary_enabled = enabled
        state = "enabled" if enabled else "disabled"
        logger.info("LLM (%s) %s at runtime", self.settings.llm_provider, state)

    def get_primary_enabled(self) -> bool:
        with self._primary_lock:
            return self._primary_enabled

    def status(self) -> str:
        enabled = self.get_primary_enabled()
        over, reason = budget.is_over_budget(
            self.settings.budget_daily_limit_usd,
            self.settings.budget_hourly_limit_usd,
        )
        daily = budget.get_daily_spend()
        hourly = budget.get_hourly_spend()
        state = "ON" if enabled else "OFF (disabled)"
        budget_state = f"over ({reason})" if over else "ok"
        return (
            f"provider={self.settings.llm_provider}/{self.settings.llm_model} "
            f"({self.settings.llm_api_format}) [{state}] | "
            f"fallback={self._fallback_label()} | "
            f"budget={budget_state} | "
            f"spent: ${hourly:.4f}/hr  ${daily:.4f}/day  "
            f"(limits: ${self.settings.budget_hourly_limit_usd:.2f}/hr  "
            f"${self.settings.budget_daily_limit_usd:.2f}/day)"
        )

    def ask(
        self,
        prompt: str,
        personality: Personality,
        context: LLMContext | None = None,
        *,
        allow_tools: bool = True,
    ) -> str:
        if not self.get_primary_enabled():
            raise BudgetExhausted("LLM disabled at runtime")
        messages = build_messages(prompt, personality, context)
        tools = list(context.agent_tools) if context is not None and allow_tools else []
        executor = context.execute_agent_tool if context is not None else None
        over, reason = budget.is_over_budget(
            self.settings.budget_daily_limit_usd,
            self.settings.budget_hourly_limit_usd,
        )
        if over:
            if self.settings.llm_fallback_enabled:
                logger.warning(
                    "Primary budget exceeded (%s); using fallback %s/%s",
                    reason,
                    self.settings.llm_fallback_provider,
                    self.settings.llm_fallback_model,
                )
                return self._call_provider(
                    messages,
                    tools=tools,
                    execute_tool=executor,
                    use_fallback=True,
                )
            raise BudgetExhausted(reason)
        try:
            return self._call_provider(
                messages,
                tools=tools,
                execute_tool=executor,
            )
        except Exception as error:
            if not self._should_fallback(error):
                logger.exception(
                    "LLM call failed without safe fallback (%s)",
                    self.settings.llm_provider,
                )
                raise
            logger.warning(
                "Primary LLM failed (%s: %s); falling back to %s/%s",
                type(error).__name__,
                _safe_error_summary(error),
                self.settings.llm_fallback_provider,
                self.settings.llm_fallback_model,
            )
        try:
            return self._call_provider(
                messages,
                tools=tools,
                execute_tool=executor,
                use_fallback=True,
            )
        except Exception:
            logger.exception(
                "Fallback LLM call failed (%s)",
                self.settings.llm_fallback_provider,
            )
            raise

    def ask_raw(self, prompt: str) -> str:
        """Run extraction work with the normal primary budget guard."""
        if not self.get_primary_enabled():
            raise BudgetExhausted("LLM disabled at runtime")
        messages = [{"role": "user", "content": prompt}]
        over, reason = budget.is_over_budget(
            self.settings.budget_daily_limit_usd,
            self.settings.budget_hourly_limit_usd,
        )
        if over:
            raise BudgetExhausted(reason)
        try:
            return self._call_provider(messages, max_tokens=1024)
        except Exception as error:
            if not self._should_fallback(error):
                raise
            logger.warning(
                "Primary raw LLM call failed (%s: %s); using fallback %s/%s",
                type(error).__name__,
                _safe_error_summary(error),
                self.settings.llm_fallback_provider,
                self.settings.llm_fallback_model,
            )
            return self._call_provider(
                messages,
                max_tokens=1024,
                use_fallback=True,
            )

    def _fallback_label(self) -> str:
        if not self.settings.llm_fallback_enabled:
            return "OFF"
        return (
            f"{self.settings.llm_fallback_provider}/"
            f"{self.settings.llm_fallback_model} "
            f"({self.settings.llm_fallback_api_format}) [ON]"
        )

    def _should_fallback(self, error: Exception) -> bool:
        if (
            not self.settings.llm_fallback_enabled
            or self._fallback_client is None
            or isinstance(error, UnsafeAgentRetry)
        ):
            return False
        if isinstance(error, (EmptyProviderResponse, *_TRANSIENT_PROVIDER_ERRORS)):
            return True
        status = _status_code(error)
        if status in {402, 408, 409, 425, 429} or (
            status is not None and status >= 500
        ):
            return True
        message = str(error).lower()
        return any(marker in message for marker in _CREDIT_ERROR_MARKERS)

    def _call_provider(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        execute_tool=None,
        max_tokens: int = 4096,
        use_fallback: bool = False,
    ) -> str:
        if tools:
            return self._run_agent(
                messages,
                tools,
                execute_tool,
                use_fallback=use_fallback,
            )
        response = self._create_completion(
            messages,
            max_tokens=max_tokens,
            use_fallback=use_fallback,
        )
        text, input_tokens, output_tokens = self._completion_result(
            response,
            use_fallback=use_fallback,
        )
        if not text.strip():
            raise EmptyProviderResponse("provider returned an empty response")
        self._record_usage(
            input_tokens,
            output_tokens,
            use_fallback=use_fallback,
        )
        return text

    def _create_completion(
        self,
        messages: list[dict],
        max_tokens: int = 4096,
        tools: list[dict] | None = None,
        *,
        use_fallback: bool = False,
    ):
        api_format = (
            self.settings.llm_fallback_api_format
            if use_fallback
            else self.settings.llm_api_format
        )
        model = (
            self.settings.llm_fallback_model
            if use_fallback
            else self.settings.llm_model
        )
        client = self._fallback_client if use_fallback else self._client
        if client is None:
            raise RuntimeError("fallback provider is not configured")
        if api_format == "anthropic":
            system = "\n\n".join(
                message["content"]
                for message in messages
                if message["role"] == "system"
            )
            conversation = [
                message for message in messages if message["role"] != "system"
            ]
            kwargs = {}
            if tools:
                kwargs["tools"] = [
                    {
                        "name": tool["name"],
                        "description": tool["description"],
                        "input_schema": tool["input_schema"],
                    }
                    for tool in tools
                ]
            return client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=conversation,
                **kwargs,
            )
        kwargs = {}
        if tools:
            kwargs["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool["description"],
                        "parameters": tool["input_schema"],
                    },
                }
                for tool in tools
            ]
        return client.chat.completions.create(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            **kwargs,
        )

    def _run_agent(
        self,
        messages: list[dict],
        tools: list[dict],
        execute_tool,
        *,
        use_fallback: bool = False,
    ) -> str:
        text_parts: list[str] = []
        tool_was_executed = False
        api_format = (
            self.settings.llm_fallback_api_format
            if use_fallback
            else self.settings.llm_api_format
        )
        for _ in range(4):
            try:
                response = self._create_completion(
                    messages,
                    tools=tools,
                    use_fallback=use_fallback,
                )
            except Exception as error:
                if tool_was_executed:
                    raise UnsafeAgentRetry(
                        "provider failed after a tool side effect; refusing to replay "
                        "the turn"
                    ) from error
                raise
            text, input_tokens, output_tokens = self._completion_result(
                response,
                use_fallback=use_fallback,
            )
            self._record_usage(
                input_tokens,
                output_tokens,
                use_fallback=use_fallback,
            )
            if text.strip():
                text_parts.append(text.strip())
            if api_format == "anthropic":
                calls = [
                    block for block in response.content if block.type == "tool_use"
                ]
                if not calls:
                    return text.strip() or "\n".join(text_parts).strip()
                assistant_content = []
                for block in response.content:
                    if block.type == "text":
                        assistant_content.append({"type": "text", "text": block.text})
                    elif block.type == "tool_use":
                        assistant_content.append(
                            {
                                "type": "tool_use",
                                "id": block.id,
                                "name": block.name,
                                "input": block.input,
                            }
                        )
                messages.append({"role": "assistant", "content": assistant_content})
                results = []
                for call in calls:
                    result = self._execute_tool_safely(
                        execute_tool,
                        call.name,
                        call.input,
                        call.id,
                    )
                    tool_was_executed = True
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": call.id,
                            "content": result,
                        }
                    )
                messages.append({"role": "user", "content": results})
                continue
            message = response.choices[0].message
            calls = list(message.tool_calls or [])
            if not calls:
                return (message.content or "").strip() or "\n".join(text_parts).strip()
            messages.append(
                {
                    "role": "assistant",
                    "content": message.content,
                    "tool_calls": [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.function.name,
                                "arguments": call.function.arguments,
                            },
                        }
                        for call in calls
                    ],
                }
            )
            for call in calls:
                try:
                    arguments = json.loads(call.function.arguments or "{}")
                except json.JSONDecodeError:
                    arguments = {}
                result = self._execute_tool_safely(
                    execute_tool,
                    call.function.name,
                    arguments,
                    call.id,
                )
                tool_was_executed = True
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": result,
                    }
                )
        logger.warning("Agent reached the four-step tool-call limit")
        return "\n".join(text_parts).strip() or "The point ledger is unavailable."

    @staticmethod
    def _execute_tool_safely(
        execute_tool,
        name: str,
        arguments: dict,
        call_id: str,
    ) -> str:
        try:
            return str(execute_tool(name, arguments, call_id))
        except Exception as error:
            logger.warning("Agent tool %s failed: %s", name, error)
            return f"ERROR: {error}. No points were changed."

    def _completion_result(
        self,
        response,
        *,
        use_fallback: bool = False,
    ) -> tuple[str, int | None, int | None]:
        api_format = (
            self.settings.llm_fallback_api_format
            if use_fallback
            else self.settings.llm_api_format
        )
        if api_format == "anthropic":
            text = "".join(
                block.text for block in response.content if block.type == "text"
            )
            return text, response.usage.input_tokens, response.usage.output_tokens
        usage = response.usage
        return (
            response.choices[0].message.content or "",
            usage.prompt_tokens if usage is not None else None,
            usage.completion_tokens if usage is not None else None,
        )

    def _record_usage(
        self,
        input_tokens: int | None,
        output_tokens: int | None,
        *,
        use_fallback: bool = False,
    ) -> None:
        if input_tokens is None or output_tokens is None:
            return
        if use_fallback:
            logger.info(
                "Fallback LLM call (%s/%s): %d in / %d out",
                self.settings.llm_fallback_provider,
                self.settings.llm_fallback_model,
                input_tokens,
                output_tokens,
            )
            return
        cost = budget.cost_for_usage(
            self.settings.llm_model,
            input_tokens,
            output_tokens,
        )
        budget.record_spend(cost)
        budget.log_status()
