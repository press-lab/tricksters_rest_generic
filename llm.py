import logging
import threading

from anthropic import Anthropic
from openai import OpenAI

import budget
from config import settings

logger = logging.getLogger("discord_ask_bot.llm")

# Runtime toggle — can be flipped without restarting via terminal commands.
_primary_lock = threading.Lock()
_primary_enabled: bool = settings.llm_primary_enabled


class BudgetExhausted(Exception):
    """Raised when the spend limit is hit. Hard stop — no fallback."""
    pass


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
        f"budget={budget_state} | "
        f"spent: ${hourly:.4f}/hr  ${daily:.4f}/day  "
        f"(limits: ${settings.budget_hourly_limit_usd:.2f}/hr  ${settings.budget_daily_limit_usd:.2f}/day)"
    )


if settings.llm_api_format == "anthropic":
    _client = Anthropic(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        timeout=settings.llm_timeout_seconds,
    )
else:
    _client = OpenAI(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        timeout=settings.llm_timeout_seconds,
    )


def ask_llm(prompt: str, context: "ChannelContext | None" = None) -> str:
    """
    Call DeepSeek. Raises BudgetExhausted if limits are hit.
    Raises on API failure — no fallback.
    """
    if not get_primary_enabled():
        raise BudgetExhausted("LLM disabled at runtime")

    over, reason = budget.is_over_budget(
        settings.budget_daily_limit_usd,
        settings.budget_hourly_limit_usd,
    )
    if over:
        logger.warning("Budget exceeded (%s) — hard stop", reason)
        raise BudgetExhausted(reason)

    messages = _build_messages(prompt, context)
    try:
        response = _create_completion(messages)
    except Exception:
        logger.exception("LLM call failed (%s)", settings.llm_provider)
        raise

    text, input_tokens, output_tokens = _completion_result(response)
    if input_tokens is not None and output_tokens is not None:
        cost = budget.cost_for_usage(
            settings.llm_model,
            input_tokens,
            output_tokens,
        )
        budget.record_spend(cost)
        budget.log_status()

    return text


def _create_completion(messages: list[dict]):
    if settings.llm_api_format == "anthropic":
        system = "\n\n".join(
            message["content"] for message in messages if message["role"] == "system"
        )
        conversation = [message for message in messages if message["role"] != "system"]
        return _client.messages.create(
            model=settings.llm_model,
            max_tokens=4096,
            system=system,
            messages=conversation,
        )
    return _client.chat.completions.create(model=settings.llm_model, messages=messages)


def _completion_result(response) -> tuple[str, int | None, int | None]:
    if settings.llm_api_format == "anthropic":
        text = "".join(block.text for block in response.content if block.type == "text")
        return text, response.usage.input_tokens, response.usage.output_tokens
    usage = response.usage
    return (
        response.choices[0].message.content or "",
        usage.prompt_tokens if usage is not None else None,
        usage.completion_tokens if usage is not None else None,
    )


def _build_messages(prompt: str, context: "ChannelContext | str | None") -> list[dict]:
    response_style = (
        f"Response length target: {settings.response_style_min_words}-"
        f"{settings.response_style_max_words} words for normal social replies.\n"
        f"{settings.response_style_instruction}"
    )

    messages: list[dict] = [
        {"role": "system", "content": settings.system_prompt},
        {"role": "system", "content": response_style},
    ]

    if context:
        if isinstance(context, str):
            messages.append({"role": "system", "content": context})
        else:
            if context.static:
                messages.append({"role": "system", "content": context.static})
            if context.turns:
                messages.extend(context.turns)

    messages.append({"role": "user", "content": prompt})

    return messages
