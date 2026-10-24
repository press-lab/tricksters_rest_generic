"""
Tracks paid LLM (DeepSeek) API spend across daily and hourly windows.
Entries are persisted to budget_state.json so limits survive bot restarts.
"""

import json
import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger("discord_ask_bot.budget")

BUDGET_FILE = Path(__file__).resolve().parent / "budget_state.json"
_lock = threading.Lock()

# USD per million tokens at PEAK rates: (input cache hit, input cache miss, output).
# Source: https://api-docs.deepseek.com/quick_start/pricing (checked Oct 2026).
# Off-peak is half price. Peak = 01:00-04:00 and 06:00-10:00 UTC, Monday-Friday.
MODEL_PRICING: dict[str, tuple[float, float, float]] = {
    "deepseek-v4-pro": (0.044, 1.32, 3.96),
    "deepseek-flash": (0.006, 0.30, 1.20),
    "deepseek-v4-flash": (0.006, 0.30, 1.20),
}
# Unknown paid models are charged at the most expensive known rate so the cap stays safe.
_DEFAULT_PRICING = MODEL_PRICING["deepseek-v4-pro"]
_PEAK_HOURS_UTC = set(range(1, 4)) | set(range(6, 10))


def is_peak(when: float | None = None) -> bool:
    t = time.gmtime(when if when is not None else time.time())
    return t.tm_wday < 5 and t.tm_hour in _PEAK_HOURS_UTC


def cost_for_usage(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_hit_tokens: int = 0,
    when: float | None = None,
) -> float:
    """Return USD cost for a single API call. Free models cost nothing."""
    if model.endswith(":free") or model == "openrouter/free":
        return 0.0
    hit_rate, miss_rate, out_rate = MODEL_PRICING.get(model, _DEFAULT_PRICING)
    cache_hit_tokens = max(0, min(cache_hit_tokens, input_tokens))
    cost = (
        cache_hit_tokens * hit_rate
        + (input_tokens - cache_hit_tokens) * miss_rate
        + output_tokens * out_rate
    ) / 1_000_000
    return cost if is_peak(when) else cost / 2


def record_spend(cost_usd: float) -> None:
    """Append a spend entry and prune anything older than 25 hours."""
    with _lock:
        entries = _load_entries()
        entries.append({"ts": time.time(), "cost": cost_usd})
        cutoff = time.time() - 25 * 3600
        entries = [e for e in entries if e["ts"] >= cutoff]
        _save_entries(entries)


def get_daily_spend() -> float:
    cutoff = time.time() - 24 * 3600
    with _lock:
        entries = _load_entries()
    return sum(e["cost"] for e in entries if e["ts"] >= cutoff)


def get_hourly_spend() -> float:
    cutoff = time.time() - 3600
    with _lock:
        entries = _load_entries()
    return sum(e["cost"] for e in entries if e["ts"] >= cutoff)


def is_over_budget(daily_limit: float, hourly_limit: float) -> tuple[bool, str]:
    """
    Returns (over_budget, reason_string).
    Checks hourly first so the log message is specific.
    """
    with _lock:
        entries = _load_entries()

    now = time.time()
    daily_spend = sum(e["cost"] for e in entries if e["ts"] >= now - 24 * 3600)
    hourly_spend = sum(e["cost"] for e in entries if e["ts"] >= now - 3600)

    if hourly_spend >= hourly_limit:
        return True, (
            f"hourly limit ${hourly_limit:.2f} reached "
            f"(spent ${hourly_spend:.4f} in the last hour)"
        )
    if daily_spend >= daily_limit:
        return True, (
            f"daily limit ${daily_limit:.2f} reached "
            f"(spent ${daily_spend:.4f} today)"
        )
    return False, ""


def log_status() -> None:
    """Log current spend totals — handy on startup and after each call."""
    with _lock:
        entries = _load_entries()
    now = time.time()
    daily = sum(e["cost"] for e in entries if e["ts"] >= now - 24 * 3600)
    hourly = sum(e["cost"] for e in entries if e["ts"] >= now - 3600)
    logger.info("DeepSeek spend — last hour: $%.4f | last 24h: $%.4f", hourly, daily)


def _load_entries() -> list[dict]:
    if not BUDGET_FILE.exists():
        return []
    try:
        with BUDGET_FILE.open() as f:
            return json.load(f)
    except Exception:
        logger.warning("Could not read budget state file; starting fresh")
        return []


def _save_entries(entries: list[dict]) -> None:
    try:
        with BUDGET_FILE.open("w") as f:
            json.dump(entries, f)
    except Exception:
        logger.warning("Could not write budget state file")
