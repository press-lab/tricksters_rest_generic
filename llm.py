import logging
import threading

from anthropic import Anthropic
from openai import OpenAI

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


def ask_llm(prompt: str, personality: Personality, context: "ChannelContext | None" = None) -> str:
    """
    Call the configured LLM. Raises BudgetExhausted if limits are hit.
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

    messages = _build_messages(prompt, personality, context)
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


def ask_llm_raw(prompt: str) -> str:
    """Direct LLM call for extraction tasks with the normal runtime budget guard."""
    if not get_primary_enabled():
        raise BudgetExhausted("LLM disabled at runtime")
    over, reason = budget.is_over_budget(
        settings.budget_daily_limit_usd,
        settings.budget_hourly_limit_usd,
    )
    if over:
        raise BudgetExhausted(reason)
    messages = [{"role": "user", "content": prompt}]
    response = _create_completion(messages)
    text, input_tokens, output_tokens = _completion_result(response)
    if input_tokens is not None and output_tokens is not None:
        cost = budget.cost_for_usage(settings.llm_model, input_tokens, output_tokens)
        budget.record_spend(cost)
        logger.info("Raw LLM call: %d in / %d out / $%.5f", input_tokens, output_tokens, cost)
    return text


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

    if context is not None:
        if context.turns:
            messages.extend(context.turns)

    messages.append({"role": "user", "content": prompt})

    return messages
