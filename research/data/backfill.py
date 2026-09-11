"""Idempotent history pullers. Both ensure_asset() first, then upsert on
their respective unique constraints -- ON CONFLICT ... DO UPDATE ... WHERE
... IS DISTINCT FROM ... so re-running over unchanged data is a genuine
no-op write, not an unconditional overwrite."""

from __future__ import annotations

from sqlalchemy import or_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from research.data.hl_market_client import HyperliquidMarketClient
from research.data.repository import ensure_asset
from research.data.schema import Candle, FundingRateHistory


def backfill_funding(session: Session, client: HyperliquidMarketClient, dex: str, ticker: str,
                      start_ms: int, end_ms: int) -> int:
    coin_id = ensure_asset(session, client, dex, ticker)
    records = client.fetch_funding_history(dex, ticker, start_ms, end_ms)
    if not records:
        return 0

    rows = [
        {"coin_id": coin_id, "server_time": int(r["time"]), "funding_rate": float(r["fundingRate"])}
        for r in records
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
    records = client.fetch_candles(dex, ticker, start_ms, end_ms, interval=interval)
    if not records:
        return 0

    rows = [
        {"coin_id": coin_id, "server_time": int(r["t"]), "interval": interval,
         "open": float(r["o"]), "high": float(r["h"]), "low": float(r["l"]),
         "close": float(r["c"]), "volume": float(r["v"])}
        for r in records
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
