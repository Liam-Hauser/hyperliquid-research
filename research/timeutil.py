"""Small time helpers shared by every CLI subcommand and the research data API."""

from __future__ import annotations

import numbers
from datetime import datetime, timedelta, timezone

import pandas as pd

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def parse_date_ms(date_str: str) -> int:
    """--start/--end are parsed as UTC midnight of the given date."""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def parse_time(value: str | int | datetime | pd.Timestamp) -> int:
    """Epoch milliseconds (UTC) of an epoch-ms int, a datetime or an ISO string such as
    "2026-11-26", "2026-11-26T12:00" or "2026-11-26 12:00Z" (also lowercase z). Naive times are UTC.
    Raises ValueError."""
    if isinstance(value, bool):
        raise ValueError(f"not a date/time: {value!r}")
    if isinstance(value, numbers.Integral):    # incl. numpy integers
        return int(value)
    moment = value
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.strip().upper().replace(" ", "T"))
        except ValueError:
            raise ValueError(f"not a date/time: {value!r} (use e.g. 2026-11-26T12:00, UTC)") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int((moment - _EPOCH) // timedelta(milliseconds=1))
