"""Pure: US venue-calendar weekly closure anchors (America/New_York, DST-aware).

A "weekend" is defined by three instants, all converted from New York wall
time so they are exact across daylight-saving changes:
  anchor    Friday 17:00 ET   index futures close (the start of the closure)
  reopen    Sunday 18:00 ET   Globex reopen
  cash_open Monday 09:30 ET   US cash-equity open
Entry/exit are expressed as ELAPSED hours from these instants, never as fixed
UTC hours (the same New York hour is a different UTC hour in summer vs winter).
US holidays that lengthen a closure are not modelled (spec §8.2).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
HOUR_MS = 3_600_000
FRIDAY = 4

# NYSE full-day closures for 2026 (extend each year). A weekend "touches" a holiday when the Friday of the
# weekend or the following Monday is one: the closure is then longer than the normal Fri 17:00 - Sun 18:00.
US_MARKET_HOLIDAYS = frozenset({
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25),
    date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
})


@dataclass(frozen=True)
class Weekend:
    anchor_ms: int
    reopen_ms: int
    cash_open_ms: int


def _ny_ms(d: date, hour: int, minute: int = 0) -> int:
    return int(datetime(d.year, d.month, d.day, hour, minute, tzinfo=NY).timestamp() * 1000)


def weekends(start_ms: int, end_ms: int) -> list[Weekend]:
    """Every weekend whose anchor is at or after start_ms and whose Monday cash
    open is at or before end_ms (whole weekends only), oldest first."""
    first_day = datetime.fromtimestamp(start_ms / 1000, tz=NY).date() - timedelta(days=1)
    last_day = datetime.fromtimestamp(end_ms / 1000, tz=NY).date() + timedelta(days=1)
    out: list[Weekend] = []
    d = first_day
    while d <= last_day:
        if d.weekday() == FRIDAY:
            wk = Weekend(
                anchor_ms=_ny_ms(d, 17),
                reopen_ms=_ny_ms(d + timedelta(days=2), 18),
                cash_open_ms=_ny_ms(d + timedelta(days=3), 9, 30),
            )
            if wk.anchor_ms >= start_ms and wk.cash_open_ms <= end_ms:
                out.append(wk)
        d += timedelta(days=1)
    return out


def placebo_anchor_ms(wk: Weekend) -> int:
    """Tuesday 17:00 ET of the week after `wk`'s Friday: mid-week, US equities
    open, no closure. Used to run the identical procedure where no closure
    effect should exist."""
    friday = datetime.fromtimestamp(wk.anchor_ms / 1000, tz=NY).date()
    return _ny_ms(friday + timedelta(days=4), 17)


def fmt_utc(ms: int, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """Epoch ms -> a UTC timestamp string; the one place the basis package does this conversion."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(fmt)


def weekend_touches_holiday(wk: Weekend) -> bool:
    friday = datetime.fromtimestamp(wk.anchor_ms / 1000, tz=NY).date()
    return friday in US_MARKET_HOLIDAYS or (friday + timedelta(days=3)) in US_MARKET_HOLIDAYS
