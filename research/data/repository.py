"""Read-side query functions, plus ensure_asset -- the one write path in
this otherwise read-only module."""

from __future__ import annotations

import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from research.data.hl_market_client import HyperliquidMarketClient
from research.data.schema import Candle, FundingRateHistory
from research.domain.market_state import Bar


def resolve_asset_id(session: Session, dex: str, ticker: str, asset_type: str = "hip3") -> int | None:
    from sqlalchemy import text
    wire_name = f"{dex}:{ticker}"
    row = session.execute(
        text("SELECT id FROM assets WHERE asset_type = :asset_type AND name = :name"),
        {"asset_type": asset_type, "name": wire_name},
    ).first()
    return row[0] if row else None


def ensure_asset(session: Session, client: HyperliquidMarketClient, dex: str, ticker: str,
                  asset_type: str = "hip3") -> int:
    """Find-or-create, matching assets.py's own convention: `name` stored
    verbatim (already dex-prefixed for a HIP-3 dex, verified live), no
    schema change to `assets` needed. Computes asset_index per the
    documented offset formula (§10.1) rather than leaving it NULL -- an
    earlier draft left HyperliquidMarketClient.get_perp_dex_index/
    get_index_in_meta fully tested but never called from here, which
    independent review correctly flagged as dead code paired with an
    unset column the spec says should be populated.

    Only `asset_type="hip3"`/`"hip4"` (builder-deployed dexes) are
    supported -- Phase 1's own scope (§1, §3) is HIP-3 tickers like
    BIRD-USDC on para/xyz, and nothing calls this with `asset_type=
    "perpetual"` today. An earlier draft included a "perpetual" branch
    that was never exercised by any test and is actually broken: it still
    ran `client.get_universe_asset`/`get_index_in_meta`, both of which
    build `wire_name = f"{dex}:{ticker}"` unconditionally, but the native
    perp dex's `universe[i].name` is BARE (`"BTC"`, confirmed live per
    §10.1) -- that lookup would never match. Raising here instead of
    shipping a plausible-looking but unverified path; add real support
    (and a real test) if a native-dex asset is ever actually needed."""
    if asset_type not in ("hip3", "hip4"):
        raise NotImplementedError(
            f"ensure_asset only supports HIP-3/HIP-4 builder dexes today, "
            f"got asset_type={asset_type!r}. Native perp dex assets need "
            f"HyperliquidMarketClient support this doesn't have yet -- see "
            f"this function's docstring."
        )

    existing = resolve_asset_id(session, dex, ticker, asset_type)
    if existing is not None:
        return existing

    from sqlalchemy import text
    universe_asset = client.get_universe_asset(dex, ticker)
    if universe_asset is None:
        raise ValueError(f"{dex}:{ticker} not found in Hyperliquid's universe")

    index_in_meta = client.get_index_in_meta(dex, ticker)
    perp_dex_index = client.get_perp_dex_index(dex)
    asset_index = 100_000 + perp_dex_index * 10_000 + index_in_meta

    result = session.execute(
        text("""
            INSERT INTO assets (name, asset_type, sz_decimals, first_seen_at, asset_index)
            VALUES (:name, :asset_type, :sz_decimals, :first_seen_at, :asset_index)
            RETURNING id
        """),
        {
            "name": universe_asset["name"],
            "asset_type": asset_type,
            "sz_decimals": universe_asset["szDecimals"],
            "first_seen_at": int(time.time() * 1000),
            "asset_index": asset_index,
        },
    )
    return result.scalar_one()


def funding_series(session: Session, coin_id: int, start_ms: int, end_ms: int) -> list[tuple[int, float]]:
    rows = session.execute(
        select(FundingRateHistory.server_time, FundingRateHistory.funding_rate)
        .where(FundingRateHistory.coin_id == coin_id)
        .where(FundingRateHistory.server_time >= start_ms)
        .where(FundingRateHistory.server_time < end_ms)
        .order_by(FundingRateHistory.server_time)
    ).all()
    return [(t, rate) for t, rate in rows]


def candle_series(session: Session, coin_id: int, start_ms: int, end_ms: int,
                   interval: str) -> list[dict]:
    rows = session.execute(
        select(Candle)
        .where(Candle.coin_id == coin_id)
        .where(Candle.interval == interval)
        .where(Candle.server_time >= start_ms)
        .where(Candle.server_time < end_ms)
        .order_by(Candle.server_time)
    ).scalars().all()
    return [
        {"server_time": c.server_time, "open": c.open, "high": c.high,
         "low": c.low, "close": c.close, "volume": c.volume}
        for c in rows
    ]


INTERVAL_MS = {"1h": 3_600_000}  # Phase 1 only supports "1h" -- cli.py enforces choices=["1h"]


def _floor_to_interval(t_ms: int, interval: str) -> int:
    """Funding prints carry a few tens of ms of jitter past the hour
    boundary (Hyperliquid's own clock, not this platform's); floor to the
    interval grid so a print lands on the same grid the candle it belongs
    to sits on. Mirrors the removed historical_data.py's _floor_to_hour
    technique (§12, recreated not imported) -- an earlier draft of this
    function had NO flooring at all, which would have matched almost no
    real funding print to its candle and silently produced funding_rate=None
    everywhere, defeating the funding-skew experiment this platform exists
    to run. Caught by independent review, not by any test in this plan --
    every existing fixture used pre-aligned timestamps that happened to
    need no flooring to match, which is exactly how this kind of bug hides."""
    interval_ms = INTERVAL_MS[interval]
    return (t_ms // interval_ms) * interval_ms


def bar_series(session: Session, dex: str, ticker: str, coin_id: int, start_ms: int,
               end_ms: int, interval: str = "1h") -> list[Bar]:
    """Only correct for interval="1h" -- see spec §10.7. Floors each funding
    print to the candle interval and matches on equality; for anything
    wider than funding's own hourly cadence this misattributes prints."""
    candles = candle_series(session, coin_id, start_ms, end_ms, interval)
    # Query funding one interval earlier than start_ms too -- a print whose
    # RAW timestamp falls just before start_ms can still floor to a candle
    # inside [start_ms, end_ms).
    interval_ms = INTERVAL_MS[interval]
    raw_funding = funding_series(session, coin_id, start_ms - interval_ms, end_ms)
    funding_by_floored_time = {
        _floor_to_interval(t_ms, interval): rate for t_ms, rate in raw_funding
    }
    return [
        Bar(dex=dex, ticker=ticker, t_ms=c["server_time"], open=c["open"],
            high=c["high"], low=c["low"], close=c["close"], volume=c["volume"],
            funding_rate=funding_by_floored_time.get(c["server_time"]))
        for c in candles
    ]
