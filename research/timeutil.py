"""Small time helpers shared by every CLI subcommand and the research data API."""

from __future__ import annotations

import numbers
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:     # only a type: the collector and viewers must not pay for importing pandas
    import pandas as pd

DAY_MS = 86_400_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def now_ms() -> int:
    """Now, in epoch milliseconds."""
    return time.time_ns() // 1_000_000


def format_utc(ms: int, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Epoch milliseconds as UTC text (``fmt`` is a strftime format)."""
    return datetime.fromtimestamp(ms / 1000, UTC).strftime(fmt)


def parse_date_ms(date_str: str) -> int:
    """--start/--end are parsed as UTC midnight of the given date."""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def parse_time(value: str | int | datetime | pd.Timestamp) -> int:
    """Epoch milliseconds (UTC) of an epoch-ms int, a datetime or an ISO string such as
    "2026-11-26", "2026-11-26T12:00" or "2026-11-26 12:00Z" (also lowercase z). Naive times are UTC.
    Raises ValueError."""
    if isinstance(value, bool):
        raise ValueError(f"not a date/time: {value!r}")
    if isinstance(value, (int, numbers.Integral)):    # incl. numpy integers
        return int(value)
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.strip().upper().replace(" ", "T"))
        except ValueError:
            raise ValueError(f"not a date/time: {value!r} (use e.g. 2026-11-26T12:00, UTC)") from None
    else:
        moment = value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int((moment - _EPOCH) // timedelta(milliseconds=1))
