"""
Tracks DeepSeek API spend across daily and hourly windows.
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

# USD per million tokens for each DeepSeek model (cache-miss rates)
MODEL_PRICING: dict[str, dict[str, float]] = {
    "deepseek-v4-flash": {"input": 0.14, "output": 0.28},
    "deepseek-v4-pro": {"input": 0.435, "output": 0.87},
    "deepseek-chat": {"input": 0.27, "output": 1.10},
    "deepseek-reasoner": {"input": 0.55, "output": 2.19},
}
_DEFAULT_PRICING: dict[str, float] = {"input": 0.14, "output": 0.28}


def cost_for_usage(model: str, input_tokens: int, output_tokens: int) -> float:
    """Return USD cost for a single API call."""
    pricing = MODEL_PRICING.get(model, _DEFAULT_PRICING)
    return (input_tokens * pricing["input"] + output_tokens * pricing["output"]) / 1_000_000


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
