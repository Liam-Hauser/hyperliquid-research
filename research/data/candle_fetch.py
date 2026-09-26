"""Chunked candle fetching.

Hyperliquid's `candleSnapshot` returns at most the 5,000 MOST RECENT bars for
the requested range, so a wide range silently loses its OLDEST bars. Every
chunk here asks for at most 4,000 bars, which can never hit that cap, and a
response that reaches the cap anyway is an error, not something to trust.
Bar `t` is the bar OPEN time (epoch ms); see the basis-screener spec §6.1."""

from __future__ import annotations

INTERVAL_MS = {"1h": 3_600_000}   # Phase A supports 1h only (parent spec §10.7)
MAX_BARS_PER_REQUEST = 4_000
API_BAR_CAP = 5_000


def chunk_ranges(start_ms: int, end_ms: int, interval_ms: int,
                 max_bars: int = MAX_BARS_PER_REQUEST) -> list[tuple[int, int]]:
    """Consecutive [start, end) ranges, oldest first, each at most `max_bars` bars wide."""
    if end_ms <= start_ms:
        return []
    span = max_bars * interval_ms
    ranges, s = [], start_ms
    while s < end_ms:
        e = min(s + span, end_ms)
        ranges.append((s, e))
        s = e
    return ranges


def fetch_candles_chunked(client, dex: str, ticker: str, start_ms: int, end_ms: int,
                          interval: str = "1h") -> list[dict]:
    """Raw API candle records for [start_ms, end_ms], oldest first, de-duplicated
    on open time. An empty chunk is normal (range before the market listed)."""
    if interval not in INTERVAL_MS:
        raise ValueError(f"unsupported interval {interval!r}; Phase A supports {sorted(INTERVAL_MS)}")
    by_open: dict[int, dict] = {}
    for s, e in chunk_ranges(start_ms, end_ms, INTERVAL_MS[interval]):
        records = client.fetch_candles(dex, ticker, s, e, interval=interval)
        if len(records) >= API_BAR_CAP:
            raise RuntimeError(
                f"{dex}:{ticker} chunk [{s}, {e}] returned {len(records)} bars, the API cap "
                f"({API_BAR_CAP}); older bars may have been dropped -- refusing to continue")
        for r in records:
            by_open[int(r["t"])] = r
    return [by_open[t] for t in sorted(by_open)]
