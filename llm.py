"""LLM access with a paid primary model and a free fallback.

Routing for every call:
  1. /llm off            -> nothing runs (BudgetExhausted).
  2. Under budget        -> primary (paid, e.g. DeepSeek). If it errors, try the fallback.
  3. Over budget         -> fallback (free, e.g. OpenRouter). No fallback -> BudgetExhausted.
Only the primary's usage counts toward the spend limits.
"""
import json
import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable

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
    """Raised when no model is allowed to run (LLM switched off, or over budget with no fallback)."""


class ToolsUnsupported(Exception):
    """Tool calling needs the OpenAI-compatible API format."""


class EmptyResponse(Exception):
    """The provider answered without any message (OpenRouter sometimes hides errors this way)."""


@dataclass
class Backend:
    label: str
    provider: str
    api_format: str
    model: str
    client: Any
    paid: bool
    routing_models: tuple[str, ...] = ()
    thinking: str | None = None

    def complete(self, messages: list[dict], tools: list[dict] | None = None, tool_choice: str | None = None):
        if self.api_format == "anthropic":
            if tools:
                raise ToolsUnsupported(self.label)
            system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
            conversation = [m for m in messages if m["role"] != "system"]
            return self.client.messages.create(
                model=self.model, max_tokens=4096, system=system, messages=conversation,
            )
        extra_body: dict = {}
        if self.routing_models:
            # OpenRouter tries these in order when a model is down or rate-limited.
            extra_body["models"] = [self.model, *(m for m in self.routing_models if m != self.model)]
        if self.thinking and self.provider == "deepseek":
            extra_body["thinking"] = {"type": self.thinking}
        kwargs: dict = {"model": self.model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice or "auto"
        if extra_body:
            kwargs["extra_body"] = extra_body
        response = self.client.chat.completions.create(**kwargs)
        if not getattr(response, "choices", None):
            error = getattr(response, "error", None) or (getattr(response, "model_extra", None) or {}).get("error")
            raise EmptyResponse(f"{self.label} returned no message: {error}")
        return response

    def usage(self, response) -> tuple[str, int | None, int | None, int]:
        """(text, input_tokens, output_tokens, cache_hit_tokens)"""
        if self.api_format == "anthropic":
            text = "".join(block.text for block in response.content if block.type == "text")
            u = response.usage
            return text, u.input_tokens, u.output_tokens, getattr(u, "cache_read_input_tokens", 0) or 0
        u = response.usage
        text = response.choices[0].message.content or ""
        if u is None:
            return text, None, None, 0
        return text, u.prompt_tokens, u.completion_tokens, getattr(u, "prompt_cache_hit_tokens", 0) or 0

    def record(self, response) -> None:
        if not self.paid:
            return
        _, tokens_in, tokens_out, cache_hit = self.usage(response)
        if tokens_in is None or tokens_out is None:
            return
        cost = budget.cost_for_usage(self.model, tokens_in, tokens_out, cache_hit)
        budget.record_spend(cost)
        logger.info("%s call: %d in (%d cached) / %d out / $%.5f", self.model, tokens_in, cache_hit, tokens_out, cost)


def _make_client(api_format: str, api_key: str, base_url: str, timeout: float):
    if api_format == "anthropic":
        return Anthropic(api_key=api_key, base_url=base_url, timeout=timeout)
    return OpenAI(api_key=api_key, base_url=base_url, timeout=timeout)


PRIMARY = Backend(
    label=f"primary {settings.llm_provider}/{settings.llm_model}",
    provider=settings.llm_provider,
    api_format=settings.llm_api_format,
    model=settings.llm_model,
    client=_make_client(settings.llm_api_format, settings.llm_api_key, settings.llm_base_url, settings.llm_timeout_seconds),
    paid=budget.cost_for_usage(settings.llm_model, 1_000_000, 0) > 0,
    routing_models=settings.llm_fallback_models,
    thinking=settings.llm_thinking,
)

_fb = settings.llm_fallback
FALLBACK: Backend | None = (
    Backend(
        label=f"fallback {_fb.provider}/{_fb.model}",
        provider=_fb.provider,
        api_format=_fb.api_format,
        model=_fb.model,
        client=_make_client(_fb.api_format, _fb.api_key, _fb.base_url, _fb.timeout_seconds),
        paid=budget.cost_for_usage(_fb.model, 1_000_000, 0) > 0,
        routing_models=_fb.models,
    )
    if _fb is not None
    else None
)
if FALLBACK is not None and FALLBACK.paid:
    logger.warning("Fallback model %s is not free; its spend will count toward the budget", FALLBACK.model)


def set_primary_enabled(enabled: bool) -> None:
    global _primary_enabled
    with _primary_lock:
        _primary_enabled = enabled
    state = "enabled" if enabled else "disabled"
    logger.info("LLM %s at runtime", state)


def get_primary_enabled() -> bool:
    with _primary_lock:
        return _primary_enabled


def llm_status() -> str:
    enabled = get_primary_enabled()
    over, reason = _over_budget()
    daily = budget.get_daily_spend()
    hourly = budget.get_hourly_spend()
    state = "ON" if enabled else "OFF (disabled)"
    if not over:
        active = PRIMARY.label
    elif FALLBACK is not None:
        active = f"{FALLBACK.label} (paid model over budget)"
    else:
        active = "none (over budget, no fallback)"
    return (
        f"LLM [{state}] | now using: {active} | "
        f"fallback: {FALLBACK.label if FALLBACK else 'none'} | "
        f"budget={'over (' + reason + ')' if over else 'ok'} | "
        f"spent: ${hourly:.4f}/hr  ${daily:.4f}/24h  "
        f"(limits: ${settings.budget_hourly_limit_usd:.2f}/hr  ${settings.budget_daily_limit_usd:.2f}/24h)"
    )


def _over_budget() -> tuple[bool, str]:
    if not PRIMARY.paid:
        return False, ""
    return budget.is_over_budget(settings.budget_daily_limit_usd, settings.budget_hourly_limit_usd)


def _call(
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
    allow_fallback: bool = True,
    free_only: bool = False,
):
    """Run one completion on the right backend. Returns (response, backend)."""
    if free_only:
        # Free model only: never touch the paid primary, never spend budget.
        if FALLBACK is None:
            raise BudgetExhausted("free-only call but no free fallback configured")
        response = FALLBACK.complete(messages, tools, tool_choice)
        FALLBACK.record(response)
        return response, FALLBACK
    if not get_primary_enabled():
        raise BudgetExhausted("LLM disabled at runtime")

    fallback = FALLBACK if allow_fallback else None
    over, reason = _over_budget()
    primary_usable = not over and not (tools and PRIMARY.api_format != "openai")

    if primary_usable:
        try:
            response = PRIMARY.complete(messages, tools, tool_choice)
            PRIMARY.record(response)
            return response, PRIMARY
        except Exception as error:
            if fallback is None:
                logger.exception("LLM call failed (%s)", PRIMARY.label)
                raise
            logger.warning("%s failed (%s: %s); trying %s", PRIMARY.label, type(error).__name__, error, fallback.label)
    elif over:
        if fallback is None:
            logger.warning("Budget exceeded (%s) and no fallback; hard stop", reason)
            raise BudgetExhausted(reason)
        logger.info("Budget exceeded (%s); using %s", reason, fallback.label)

    if fallback is None:
        raise ToolsUnsupported(PRIMARY.label)
    try:
        response = fallback.complete(messages, tools, tool_choice)
        fallback.record(response)
        return response, fallback
    except Exception:
        logger.exception("Fallback LLM call failed (%s)", fallback.label)
        raise


def ask_llm(prompt: str, personality: Personality, context: "ChannelContext | None" = None, free_only: bool = False) -> str:
    """Character reply. Raises BudgetExhausted if nothing may run, or the provider's error."""
    messages = _build_messages(prompt, personality, context)
    response, backend = _call(messages, free_only=free_only)
    budget.log_status()
    return backend.usage(response)[0]


def ask_llm_raw(prompt: str, allow_fallback: bool | None = None, free_only: bool = False) -> str:
    """
    Single-message call for extraction/judging tasks.
    Lore extraction runs on every message, so by default it only uses the fallback when
    [llm.fallback] use_for_lore = true (free tiers have small daily request limits).
    """
    if allow_fallback is None:
        allow_fallback = bool(settings.llm_fallback and settings.llm_fallback.use_for_lore)
    response, backend = _call([{"role": "user", "content": prompt}], allow_fallback=allow_fallback, free_only=free_only)
    return backend.usage(response)[0]


def ask_llm_with_tools(
    prompt: str,
    personality: Personality,
    context: "ChannelContext | None",
    tools: list[dict],
    run_tool: Callable[[str, dict], dict],
    extra_system: str | None = None,
    max_rounds: int = 3,
    free_only: bool = False,
) -> str:
    """
    Agent loop: the model may call tools (executed by run_tool) before replying.
    The final round disables tools so the model must answer in text.
    Raises ToolsUnsupported, BudgetExhausted, or the provider's error.
    """
    messages = _build_messages(prompt, personality, context)
    if extra_system:
        last_system = max(i for i, m in enumerate(messages) if m["role"] == "system")
        messages.insert(last_system + 1, {"role": "system", "content": extra_system})

    for round_index in range(max_rounds):
        final_round = round_index == max_rounds - 1
        response, _backend = _call(messages, tools=tools, tool_choice="none" if final_round else "auto", free_only=free_only)
        message = response.choices[0].message
        tool_calls = message.tool_calls or []
        if not tool_calls or final_round:
            return message.content or ""

        assistant: dict = {
            "role": "assistant",
            "content": message.content or "",
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.function.name, "arguments": call.function.arguments or "{}"},
                }
                for call in tool_calls
            ],
        }
        reasoning = getattr(message, "reasoning_content", None)
        if reasoning:
            # DeepSeek thinking mode rejects tool follow-ups that drop the reasoning.
            assistant["reasoning_content"] = reasoning
        messages.append(assistant)
        for call in tool_calls:
            try:
                args = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            result = run_tool(call.function.name, args if isinstance(args, dict) else {})
            logger.info("Tool %s(%s) -> %s", call.function.name, args, result)
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result, ensure_ascii=False),
            })
    return ""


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
