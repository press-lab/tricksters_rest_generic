import json
import logging
import threading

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
from config import settings, Personality

logger = logging.getLogger("discord_ask_bot.llm")

_primary_lock = threading.Lock()
_primary_enabled: bool = settings.llm_primary_enabled
ENGLISH_ONLY_INSTRUCTION = (
    "AUTHORITATIVE OUTPUT LANGUAGE: Respond only in natural English. "
    "Do not answer in Chinese or any other language, even if the current message, "
    "conversation history, lore, quoted text, or personality examples use another "
    "language. Translate their meaning into English unless the user explicitly asks "
    "you to quote or analyze the original wording."
)


class BudgetExhausted(Exception):
    """Raised when generation is disabled or no fallback can cover the limit."""
    pass


class EmptyProviderResponse(RuntimeError):
    """Raised when a provider returns no usable text."""


class UnsafeAgentRetry(RuntimeError):
    """Raised when retrying an agent turn could repeat an executed tool."""


def set_primary_enabled(enabled: bool) -> None:
    global _primary_enabled
    with _primary_lock:
        _primary_enabled = enabled
    state = "enabled" if enabled else "disabled"
    logger.info("LLM (%s) %s at runtime", settings.llm_provider, state)


def get_primary_enabled() -> bool:
    with _primary_lock:
        return _primary_enabled


def llm_status() -> str:
    enabled = get_primary_enabled()
    over, reason = budget.is_over_budget(
        settings.budget_daily_limit_usd,
        settings.budget_hourly_limit_usd,
    )
    daily = budget.get_daily_spend()
    hourly = budget.get_hourly_spend()
    state = "ON" if enabled else "OFF (disabled)"
    budget_state = f"over ({reason})" if over else "ok"
    return (
        f"provider={settings.llm_provider}/{settings.llm_model} "
        f"({settings.llm_api_format}) [{state}] | "
        f"fallback={_fallback_label()} | "
        f"budget={budget_state} | "
        f"spent: ${hourly:.4f}/hr  ${daily:.4f}/day  "
        f"(limits: ${settings.budget_hourly_limit_usd:.2f}/hr  ${settings.budget_daily_limit_usd:.2f}/day)"
    )


if settings.llm_api_format == "anthropic":
    _client = Anthropic(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        timeout=settings.llm_timeout_seconds,
        http_client=httpx.Client(
            timeout=settings.llm_timeout_seconds,
            trust_env=False,
        ),
    )
else:
    _client = OpenAI(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        timeout=settings.llm_timeout_seconds,
        http_client=httpx.Client(
            timeout=settings.llm_timeout_seconds,
            trust_env=False,
        ),
    )


if settings.llm_fallback_enabled:
    if settings.llm_fallback_api_format == "anthropic":
        _fallback_client = Anthropic(
            api_key=settings.llm_fallback_api_key,
            base_url=settings.llm_fallback_base_url,
            timeout=settings.llm_fallback_timeout_seconds,
            http_client=httpx.Client(
                timeout=settings.llm_fallback_timeout_seconds,
                trust_env=False,
            ),
        )
    else:
        fallback_headers = {}
        if settings.llm_fallback_provider == "openrouter":
            fallback_headers = {
                "HTTP-Referer": "https://github.com/tricksters-rest",
                "X-OpenRouter-Title": "Tricksters Rest",
            }
        _fallback_client = OpenAI(
            api_key=settings.llm_fallback_api_key,
            base_url=settings.llm_fallback_base_url,
            timeout=settings.llm_fallback_timeout_seconds,
            default_headers=fallback_headers,
            http_client=httpx.Client(
                timeout=settings.llm_fallback_timeout_seconds,
                trust_env=False,
            ),
        )
else:
    _fallback_client = None


def _fallback_label() -> str:
    if not settings.llm_fallback_enabled:
        return "OFF"
    return (
        f"{settings.llm_fallback_provider}/{settings.llm_fallback_model} "
        f"({settings.llm_fallback_api_format}) [ON]"
    )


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


def _should_fallback(error: Exception) -> bool:
    if not settings.llm_fallback_enabled or _fallback_client is None:
        return False
    if isinstance(error, UnsafeAgentRetry):
        return False
    if isinstance(error, (EmptyProviderResponse, *_TRANSIENT_PROVIDER_ERRORS)):
        return True

    status = _status_code(error)
    if status in {402, 408, 409, 425, 429} or (status is not None and status >= 500):
        return True

    message = str(error).lower()
    return any(marker in message for marker in _CREDIT_ERROR_MARKERS)


def ask_llm(
    prompt: str,
    personality: Personality,
    context: "ChannelContext | None" = None,
    *,
    allow_tools: bool = True,
) -> str:
    """Call the primary LLM, using the configured fallback when it is safe."""
    if not get_primary_enabled():
        raise BudgetExhausted("LLM disabled at runtime")

    messages = _build_messages(prompt, personality, context)
    tools = list(getattr(context, "agent_tools", ())) if context is not None and allow_tools else []
    over, reason = budget.is_over_budget(
        settings.budget_daily_limit_usd,
        settings.budget_hourly_limit_usd,
    )
    if over:
        if settings.llm_fallback_enabled:
            logger.warning(
                "Primary budget exceeded (%s); using fallback %s/%s",
                reason,
                settings.llm_fallback_provider,
                settings.llm_fallback_model,
            )
            return _call_provider(
                messages,
                tools=tools,
                execute_tool=getattr(context, "execute_agent_tool", None),
                use_fallback=True,
            )
        logger.warning("Budget exceeded (%s) and no fallback is enabled", reason)
        raise BudgetExhausted(reason)

    try:
        return _call_provider(
            messages,
            tools=tools,
            execute_tool=getattr(context, "execute_agent_tool", None),
        )
    except Exception as error:
        if not _should_fallback(error):
            logger.exception("LLM call failed without safe fallback (%s)", settings.llm_provider)
            raise
        logger.warning(
            "Primary LLM failed (%s: %s); falling back to %s/%s",
            type(error).__name__,
            _safe_error_summary(error),
            settings.llm_fallback_provider,
            settings.llm_fallback_model,
        )

    try:
        return _call_provider(
            messages,
            tools=tools,
            execute_tool=getattr(context, "execute_agent_tool", None),
            use_fallback=True,
        )
    except Exception:
        logger.exception("Fallback LLM call failed (%s)", settings.llm_fallback_provider)
        raise


def _call_provider(
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    execute_tool=None,
    max_tokens: int = 4096,
    use_fallback: bool = False,
) -> str:
    if tools:
        return _run_agent(
            messages,
            tools,
            execute_tool,
            use_fallback=use_fallback,
        )
    response = _create_completion(
        messages,
        max_tokens=max_tokens,
        use_fallback=use_fallback,
    )
    text, input_tokens, output_tokens = _completion_result(
        response,
        use_fallback=use_fallback,
    )
    if not text.strip():
        raise EmptyProviderResponse("provider returned an empty response")
    _record_usage(input_tokens, output_tokens, use_fallback=use_fallback)
    return text


def _record_usage(
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    use_fallback: bool = False,
) -> None:
    if input_tokens is not None and output_tokens is not None:
        if use_fallback:
            logger.info(
                "Fallback LLM call (%s/%s): %d in / %d out",
                settings.llm_fallback_provider,
                settings.llm_fallback_model,
                input_tokens,
                output_tokens,
            )
            return
        cost = budget.cost_for_usage(
            settings.llm_model,
            input_tokens,
            output_tokens,
        )
        budget.record_spend(cost)
        budget.log_status()


def _create_completion(
    messages: list[dict],
    max_tokens: int = 4096,
    tools: list[dict] | None = None,
    *,
    use_fallback: bool = False,
):
    api_format = (
        settings.llm_fallback_api_format
        if use_fallback
        else settings.llm_api_format
    )
    model = settings.llm_fallback_model if use_fallback else settings.llm_model
    client = _fallback_client if use_fallback else _client
    if client is None:
        raise RuntimeError("fallback provider is not configured")

    if api_format == "anthropic":
        system = "\n\n".join(
            message["content"] for message in messages if message["role"] == "system"
        )
        conversation = [message for message in messages if message["role"] != "system"]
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
    messages: list[dict],
    tools: list[dict],
    execute_tool,
    *,
    use_fallback: bool = False,
) -> str:
    """Run a bounded native tool-calling loop for character point changes."""
    text_parts: list[str] = []
    tool_was_executed = False
    api_format = (
        settings.llm_fallback_api_format
        if use_fallback
        else settings.llm_api_format
    )
    for _ in range(4):
        try:
            response = _create_completion(
                messages,
                tools=tools,
                use_fallback=use_fallback,
            )
        except Exception as error:
            if tool_was_executed:
                raise UnsafeAgentRetry(
                    "provider failed after a tool side effect; refusing to replay the turn"
                ) from error
            raise
        text, input_tokens, output_tokens = _completion_result(
            response,
            use_fallback=use_fallback,
        )
        _record_usage(input_tokens, output_tokens, use_fallback=use_fallback)
        if text.strip():
            text_parts.append(text.strip())

        if api_format == "anthropic":
            calls = [block for block in response.content if block.type == "tool_use"]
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
                result = _execute_tool_safely(execute_tool, call.name, call.input, call.id)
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
            result = _execute_tool_safely(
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


def _execute_tool_safely(execute_tool, name: str, arguments: dict, call_id: str) -> str:
    try:
        return str(execute_tool(name, arguments, call_id))
    except Exception as error:
        logger.warning("Agent tool %s failed: %s", name, error)
        return f"ERROR: {error}. No points were changed."


def _completion_result(
    response,
    *,
    use_fallback: bool = False,
) -> tuple[str, int | None, int | None]:
    api_format = (
        settings.llm_fallback_api_format
        if use_fallback
        else settings.llm_api_format
    )
    if api_format == "anthropic":
        text = "".join(block.text for block in response.content if block.type == "text")
        return text, response.usage.input_tokens, response.usage.output_tokens
    usage = response.usage
    return (
        response.choices[0].message.content or "",
        usage.prompt_tokens if usage is not None else None,
        usage.completion_tokens if usage is not None else None,
    )


def ask_llm_raw(prompt: str) -> str:
    """Direct LLM call for extraction tasks with the normal runtime budget guard."""
    if not get_primary_enabled():
        raise BudgetExhausted("LLM disabled at runtime")
    messages = [{"role": "user", "content": prompt}]
    over, reason = budget.is_over_budget(
        settings.budget_daily_limit_usd,
        settings.budget_hourly_limit_usd,
    )
    if over:
        # Raw calls are background extraction work, not the user-facing reply.
        # Keep the spend guard for this optional work even while main replies use
        # the free fallback route.
        raise BudgetExhausted(reason)
    try:
        return _call_provider(messages, max_tokens=1024)
    except Exception as error:
        if not _should_fallback(error):
            raise
        logger.warning(
            "Primary raw LLM call failed (%s: %s); using fallback %s/%s",
            type(error).__name__,
            _safe_error_summary(error),
            settings.llm_fallback_provider,
            settings.llm_fallback_model,
        )
        return _call_provider(messages, max_tokens=1024, use_fallback=True)


def _build_messages(prompt: str, personality: Personality, context: "ChannelContext | None") -> list[dict]:
    rs = personality.response_style
    response_style = (
        f"Keep your response under {rs.max_words} words. "
        f"Aim for at least {rs.min_words} words. "
        "Always finish your final sentence completely. Never trail off or end mid-sentence."
    )

    messages: list[dict] = [
        {"role": "system", "content": ENGLISH_ONLY_INSTRUCTION},
    ]
    if context is not None and context.static:
        # Current-turn identity immediately follows the global language rule so it
        # cannot be buried beneath personality or channel-history instructions.
        messages.append({"role": "system", "content": context.static})

    messages.extend([
        {"role": "system", "content": personality.system_prompt},
        {"role": "system", "content": f"Do not start your response with your name or any label. Do not write '{personality.name}:' or '**{personality.name}:**'. Speak directly."},
        {"role": "system", "content": response_style},
    ])

    if context is not None and getattr(context, "lore", ""):
        # Relevant lore is the final system instruction so current factual
        # truth overrides mistakes repeated in recent conversation history.
        messages.append({"role": "system", "content": context.lore})

    if context is not None and getattr(context, "authority", ""):
        # Application-owned facts must outrank personality prose, channel history,
        # and captured lore.
        messages.append({"role": "system", "content": context.authority})

    if context is not None:
        if context.turns:
            messages.extend(context.turns)

    messages.append({"role": "user", "content": prompt})

    return messages
