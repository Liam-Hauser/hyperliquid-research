"""Paged funding-history fetching.

Hyperliquid's `fundingHistory` returns at most the 500 OLDEST records in the
requested range (oldest first), so a wide range silently loses its NEWEST
records -- the opposite end from candleSnapshot (see candle_fetch). Here each
page restarts 1 ms after the last record seen, until a page comes back short."""

from __future__ import annotations

API_PAGE_CAP = 500


def fetch_funding_paged(client, dex: str, ticker: str, start_ms: int, end_ms: int) -> list[dict]:
    """Raw API funding records for [start_ms, end_ms], oldest first, de-duplicated on time."""
    by_time: dict[int, dict] = {}
    s = start_ms
    while s <= end_ms:
        page = client.fetch_funding_history(dex, ticker, s, end_ms)
        for r in page:
            by_time[int(r["time"])] = r
        if len(page) < API_PAGE_CAP:
            break
        s = int(page[-1]["time"]) + 1
    return [by_time[t] for t in sorted(by_time)]
