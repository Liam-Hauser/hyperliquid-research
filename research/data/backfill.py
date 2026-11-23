"""Idempotent history pullers. Both ensure_asset() first, then upsert on
their respective unique constraints -- ON CONFLICT ... DO UPDATE ... WHERE
... IS DISTINCT FROM ... so re-running over unchanged data is a genuine
no-op write, not an unconditional overwrite."""

from __future__ import annotations

from sqlalchemy import or_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from research.data.candle_fetch import fetch_candles_chunked
from research.data.funding_fetch import fetch_funding_paged
from research.data.hl_market_client import HyperliquidMarketClient
from research.data.repository import ensure_asset
from research.data.schema import Candle, FundingRateHistory


def backfill_funding(session: Session, client: HyperliquidMarketClient, dex: str, ticker: str,
                      start_ms: int, end_ms: int) -> int:
    coin_id = ensure_asset(session, client, dex, ticker)
    # Paged: fundingHistory returns only the 500 OLDEST records per request (funding_fetch).
    records = fetch_funding_paged(client, dex, ticker, start_ms, end_ms)
    if not records:
        return 0

    # ON CONFLICT DO UPDATE can't affect the same row twice in one
    # statement -- dedupe by the conflict key first, keeping the last
    # occurrence, in case the API ever returns two records for the same
    # (coin_id, server_time) in one response.
    by_key = {int(r["time"]): r for r in records}
    rows = [
        {"coin_id": coin_id, "server_time": t, "funding_rate": float(r["fundingRate"])}
        for t, r in by_key.items()
    ]
    stmt = insert(FundingRateHistory).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["coin_id", "server_time"],
        set_={"funding_rate": stmt.excluded.funding_rate},
        where=FundingRateHistory.funding_rate.is_distinct_from(stmt.excluded.funding_rate),
    )
    result = session.execute(stmt)
    return result.rowcount


def backfill_candles(session: Session, client: HyperliquidMarketClient, dex: str, ticker: str,
                      start_ms: int, end_ms: int, interval: str = "1h") -> int:
    coin_id = ensure_asset(session, client, dex, ticker)
    # Chunked: candleSnapshot returns only the 5,000 MOST RECENT bars, so one wide request would
    # silently drop the oldest ones. `t` below is the bar OPEN time (basis-screener spec §6.1).
    records = fetch_candles_chunked(client, dex, ticker, start_ms, end_ms, interval)
    if not records:
        return 0

    # ON CONFLICT DO UPDATE can't affect the same row twice in one
    # statement -- dedupe by the conflict key first, keeping the last
    # occurrence, in case the API ever returns two records for the same
    # (coin_id, interval, server_time) in one response.
    by_key = {int(r["t"]): r for r in records}
    rows = [
        {"coin_id": coin_id, "server_time": t, "interval": interval,
         "open": float(r["o"]), "high": float(r["h"]), "low": float(r["l"]),
         "close": float(r["c"]), "volume": float(r["v"])}
        for t, r in by_key.items()
    ]
    stmt = insert(Candle).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["coin_id", "interval", "server_time"],
        set_={"open": stmt.excluded.open, "high": stmt.excluded.high,
              "low": stmt.excluded.low, "close": stmt.excluded.close,
              "volume": stmt.excluded.volume},
        # Fires (and updates ALL five value columns together, never just
        # the one that changed) if ANY of open/high/low/close differs --
        # never a per-column partial update, which would leave the row
        # internally inconsistent between old and new values.
        where=or_(
            Candle.open.is_distinct_from(stmt.excluded.open),
            Candle.high.is_distinct_from(stmt.excluded.high),
            Candle.low.is_distinct_from(stmt.excluded.low),
            Candle.close.is_distinct_from(stmt.excluded.close),
        ),
    )
    result = session.execute(stmt)
    return result.rowcount
