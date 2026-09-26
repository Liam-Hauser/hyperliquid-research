"""Pure: two venues' hourly candles -> a signed cross-venue gap path.

No I/O, no database, no network. Candle rows are the dicts returned by
research.data.repository.candle_series: {"server_time": <bar OPEN, epoch ms>,
"open", "high", "low", "close", "volume"} -- see the basis-screener spec §6.1
(server_time is the bar OPEN time; the bar closes at server_time + 1h).
"""

from __future__ import annotations

from dataclasses import dataclass

INTERVAL_MS = 3_600_000  # 1h -- the only interval this package supports


@dataclass(frozen=True)
class AlignedBar:
    open_time_ms: int
    close_a: float
    close_b: float
    vol_a: float
    vol_b: float


def gap_bps(price_a: float, price_b: float) -> float:
    """Signed gap in basis points, A-minus-B convention: positive means A is
    the richer venue. Example: A=100.20, B=100.00 -> +19.98 bps."""
    mid = (price_a + price_b) / 2.0
    return 1e4 * (price_a - price_b) / mid


def align_bars(rows_a: list[dict], rows_b: list[dict]) -> list[AlignedBar]:
    """Inner join on bar open time, oldest first."""
    by_time_b = {r["server_time"]: r for r in rows_b}
    aligned = []
    for ra in sorted(rows_a, key=lambda r: r["server_time"]):
        rb = by_time_b.get(ra["server_time"])
        if rb is None:
            continue
        aligned.append(AlignedBar(
            open_time_ms=ra["server_time"],
            close_a=float(ra["close"]), close_b=float(rb["close"]),
            vol_a=float(ra["volume"]), vol_b=float(rb["volume"]),
        ))
    return aligned


def build_gap_path(bars: list[AlignedBar], scale_a: float, scale_b: float,
                   min_bar_notional_usd: float) -> dict[int, float]:
    """{bar CLOSE time (ms): gap_bps}. A bar is usable only when BOTH legs
    traded at least `min_bar_notional_usd` (volume * close, in USD, using the
    raw un-scaled close) in that hour -- one tiny print is not a price.
    Unusable bars are simply absent (never interpolated). Prices are compared
    after applying each leg's scale (e.g. US500 on `km` is quoted at 1/10 of the
    index, so its scale is 10); USD notional always uses the raw close."""
    path: dict[int, float] = {}
    for b in bars:
        if b.close_a * b.vol_a < min_bar_notional_usd:
            continue
        if b.close_b * b.vol_b < min_bar_notional_usd:
            continue
        path[b.open_time_ms + INTERVAL_MS] = gap_bps(b.close_a * scale_a, b.close_b * scale_b)
    return path
