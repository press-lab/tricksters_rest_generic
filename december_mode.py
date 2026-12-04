"""December: winter visitors and winter trivia.

Two switches under [december] in bot_config.toml:
  test_channel_ids  Dry run. These channels get /event december (call any of the 31 December
                    visitors from guests/december.toml) and winter-only trivia, all year round.
  live              The real thing. When true, every day of December (US Pacific) the scheduled
                    event channel is hosted by that day's December visitor (Dec 25 = Santa), and
                    every trivia channel asks winter questions only. Off outside December.
Everything else behaves exactly as before.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from config import load_bot_config

_CONFIG = load_bot_config().get("december", {})
TEST_CHANNEL_IDS: frozenset[int] = frozenset(int(c) for c in _CONFIG.get("test_channel_ids", []))
LIVE: bool = bool(_CONFIG.get("live", False))
PACIFIC = ZoneInfo("America/Los_Angeles")


def is_test_channel(channel_id: int | None) -> bool:
    return channel_id in TEST_CHANNEL_IDS


def in_december(now: datetime | None = None, live: bool | None = None) -> bool:
    """True on December days (Pacific time) when the live switch is on."""
    if not (LIVE if live is None else live):
        return False
    if now is None:
        now = datetime.now(PACIFIC)
    elif now.utcoffset() is not None:
        now = now.astimezone(PACIFIC)
    return now.month == 12
