"""Read-side query functions, plus ensure_asset -- the one write path in
this otherwise read-only module. Both now go through the ORM `Asset`
model (research/data/schema.py) rather than raw SQL -- see that module's
docstring and alembic_research/env.py for why `assets` is modeled here
despite not being migrated by this chain."""

from __future__ import annotations

import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from research.data.hl_market_client import HyperliquidMarketClient
from research.data.schema import Asset, Candle, FundingRateHistory
from research.domain.market_state import Bar


def resolve_asset_id(session: Session, dex: str, ticker: str, asset_type: str = "hip3") -> int | None:
    wire_name = f"{dex}:{ticker}"
    return session.execute(
        select(Asset.id).where(Asset.asset_type == asset_type, Asset.name == wire_name)
    ).scalar_one_or_none()


def ensure_asset(session: Session, client: HyperliquidMarketClient, dex: str, ticker: str,
                  asset_type: str = "hip3") -> int:
    """Find-or-create, matching assets.py's own convention: `name` stored
    verbatim (already dex-prefixed for a HIP-3 dex, verified live), no
    schema change to `assets` needed -- this chain still doesn't own that
    table (see schema.py/env.py), it just writes through the ORM mapping
    now instead of raw SQL. Computes asset_index per the documented
    offset formula (§10.1).

    Only `asset_type="hip3"`/`"hip4"` (builder-deployed dexes) are
    supported -- see the original docstring history in git blame for why
    a "perpetual" branch was deliberately never added: the native perp
    dex's `universe[i].name` is bare, not dex-prefixed, and
    HyperliquidMarketClient has no support for that lookup shape yet."""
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

    universe_asset = client.get_universe_asset(dex, ticker)
    if universe_asset is None:
        raise ValueError(f"{dex}:{ticker} not found in Hyperliquid's universe")

    index_in_meta = client.get_index_in_meta(dex, ticker)
    perp_dex_index = client.get_perp_dex_index(dex)
    asset_index = 100_000 + perp_dex_index * 10_000 + index_in_meta

    asset = Asset(
        name=universe_asset["name"],
        asset_type=asset_type,
        sz_decimals=universe_asset["szDecimals"],
        first_seen_at=int(time.time() * 1000),
        asset_index=asset_index,
    )
    session.add(asset)
    session.flush()  # assigns asset.id via the identity column, without committing
    return asset.id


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
    boundary; floor to the interval grid so a print lands on the same
    grid the candle it belongs to sits on."""
    interval_ms = INTERVAL_MS[interval]
    return (t_ms // interval_ms) * interval_ms


def bar_series(session: Session, dex: str, ticker: str, coin_id: int, start_ms: int,
               end_ms: int, interval: str = "1h") -> list[Bar]:
    """Only correct for interval="1h" -- see spec §10.7."""
    candles = candle_series(session, coin_id, start_ms, end_ms, interval)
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
