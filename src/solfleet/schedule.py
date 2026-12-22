"""Wake times for a mining PC.

The first start is 7:30 AM Sydney. After that the PC starts again every hour at
half past, through 11:30 AM. The next start after that is 7:30 AM the next day.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SYDNEY = ZoneInfo("Australia/Sydney")
FIRST_HOUR = 7
FIRST_MINUTE = 30
LAST_HOUR = 11


def next_wake(now: datetime) -> datetime:
    if now.tzinfo is None:
        raise ValueError("Wake schedule needs a timezone.")
    local = now.astimezone(SYDNEY)
    candidate = local.replace(minute=FIRST_MINUTE, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(hours=1)
    morning = candidate.replace(hour=FIRST_HOUR, minute=FIRST_MINUTE, second=0, microsecond=0)
    last = candidate.replace(hour=LAST_HOUR, minute=FIRST_MINUTE, second=0, microsecond=0)
    if candidate < morning:
        return morning
    if candidate > last:
        return morning + timedelta(days=1)
    return candidate


def next_wake_unix(now: datetime) -> int:
    return int(next_wake(now).timestamp())
