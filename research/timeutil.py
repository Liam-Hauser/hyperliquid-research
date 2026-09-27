"""Small, dependency-free time helpers shared by every CLI subcommand."""

from __future__ import annotations

from datetime import datetime, timezone


def parse_date_ms(date_str: str) -> int:
    """--start/--end are parsed as UTC midnight of the given date."""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)
