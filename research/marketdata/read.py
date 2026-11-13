"""Read stored market data back as pandas DataFrames for research: BBO and
trade frames for a native or HIP-3 perp over a time window, and per-run subscription
coverage. Fixed-point prices/sizes are converted to float; missing values
become NaN (including nullable integer columns such as connection_id and bid_n)."""

from __future__ import annotations

import pandas as pd
from sqlalchemy import String, func, select, tuple_
from sqlalchemy.orm import Session

from research.marketdata.schema import Asset, Bbo, Connection, ConnectionSubscription, Trade
from research.marketdata.units import PX_SCALE, SZ_SCALE, to_float

# server_time (exchange clock) vs Connection.init_time (our clock) tolerance.
_CLOCK_SKEW_MS = 60_000

# column -> (dtype, fixed-point scale or None)
_BBO_COLUMNS: dict[str, tuple[str, int | None]] = {
    "server_time": ("int64", None),
    "local_recv_time": ("int64", None),
    "connection_id": ("float64", None),
    "bid_px": ("float64", PX_SCALE),
    "bid_sz": ("float64", SZ_SCALE),
    "bid_n": ("float64", None),
    "ask_px": ("float64", PX_SCALE),
    "ask_sz": ("float64", SZ_SCALE),
    "ask_n": ("float64", None),
}
_TRADES_COLUMNS: dict[str, tuple[str, int | None]] = {
    "server_time": ("int64", None),
    "local_recv_time": ("int64", None),
    "connection_id": ("float64", None),
    "tid": ("int64", None),
    "side": ("object", None),
    "px": ("float64", PX_SCALE),
    "sz": ("float64", SZ_SCALE),
    "hash": ("object", None),
    "buyer": ("object", None),
    "seller": ("object", None),
    "mid_at_recv": ("float64", PX_SCALE),
    "best_bid_at_recv": ("float64", PX_SCALE),
    "best_ask_at_recv": ("float64", PX_SCALE),
}
_COVERAGE_COLUMNS: dict[str, tuple[str, int | None]] = {
    "coin": ("object", None),
    "channel": ("object", None),
    "connection_id": ("int64", None),
    "start_ms": ("int64", None),
    "end_ms": ("float64", None),
}


# Native perps ("BTC") and HIP-3 perps ("xyz:NVDA"); their names never collide (HIP-3 names are prefixed).
PERP_ASSET_TYPES = ("perpetual", "hip3", "spot")   # spot: the stablecoin/USDC pairs (e.g. "@230")


def _coin_id(session: Session, coin: str) -> int:
    coin_id = session.scalar(   # a perp wins over a same-named spot asset (real spot names never clash)
        select(Asset.id).where(Asset.name == coin, Asset.asset_type.in_(PERP_ASSET_TYPES))
        .order_by(Asset.asset_type == "spot").limit(1)
    )
    if coin_id is None:
        raise ValueError(f"unknown perp coin: {coin!r}")
    return coin_id


def _frame(rows, columns: dict[str, tuple[str, int | None]]) -> pd.DataFrame:
    """Build a typed DataFrame from result rows (tuples in `columns` order)."""
    data = {}
    for i, (name, (dtype, scale)) in enumerate(columns.items()):
        values = [row[i] for row in rows]
        data[name] = pd.Series(values, dtype=dtype) if scale is None else pd.Series(to_float(values, scale))
    return pd.DataFrame(data, columns=list(columns))


def bbo_frame(
    session: Session,
    coin: str,
    start_ms: int,
    end_ms: int,
    *,
    exclude_subscribe_snapshots: bool = False,
) -> pd.DataFrame:
    """BBO updates for perp `coin` (native or HIP-3) with ``start_ms <= server_time < end_ms``,
    sorted by (server_time, id). ``mid`` is NaN when either side is missing.

    With ``exclude_subscribe_snapshots`` the first row ever stored for each
    connection_id is dropped: normally the l2Book top-of-book the collector stores
    on (re)subscribe (the bbo channel itself sends nothing on subscribe), which is a
    known state, not a change. If a bbo change lands in an earlier block than that
    snapshot, the change is the row dropped instead. The first row is identified from
    the connection's start, not just the window. Rows with a
    NULL connection_id are always kept. connection_id is float64 (NaN if NULL)."""
    coin_id = _coin_id(session, coin)
    query = select(Bbo.id, *(getattr(Bbo, name) for name in _BBO_COLUMNS)).where(
        Bbo.coin_id == coin_id, Bbo.server_time >= start_ms, Bbo.server_time < end_ms
    )
    if exclude_subscribe_snapshots:
        # Bound the first-row search so its cost follows the window, not the
        # coin's whole history: only connections seen in the window can have a
        # snapshot there, a connection's first row precedes end_ms, and it
        # cannot precede the earliest such connection's start (minus a
        # clock-skew margin between server_time and our local init_time).
        window_conns = (
            select(Bbo.connection_id)
            .where(
                Bbo.coin_id == coin_id,
                Bbo.server_time >= start_ms,
                Bbo.server_time < end_ms,
                Bbo.connection_id.is_not(None),
            )
            .distinct()
        )
        earliest_init = (
            select(func.min(Connection.init_time))
            .where(Connection.id.in_(window_conns))
            .scalar_subquery()
        )
        first_rows = (
            select(Bbo.id, Bbo.server_time)
            .where(
                Bbo.coin_id == coin_id,
                Bbo.connection_id.in_(window_conns),
                Bbo.server_time < end_ms,
                Bbo.server_time >= earliest_init - _CLOCK_SKEW_MS,
            )
            .distinct(Bbo.connection_id)
            .order_by(Bbo.connection_id, Bbo.server_time, Bbo.id)
        )
        query = query.where(tuple_(Bbo.id, Bbo.server_time).not_in(first_rows))
    query = query.order_by(Bbo.server_time, Bbo.id)

    rows = [row[1:] for row in session.execute(query)]
    df = _frame(rows, _BBO_COLUMNS)
    df["mid"] = (df["bid_px"] + df["ask_px"]) / 2
    return df


def trades_frame(session: Session, coin: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    """Trades for perp `coin` (native or HIP-3) with ``start_ms <= server_time < end_ms``,
    sorted by (server_time, tid). connection_id is float64 (NaN if NULL)."""
    coin_id = _coin_id(session, coin)
    query = (
        select(*(getattr(Trade, name) for name in _TRADES_COLUMNS))
        .where(Trade.coin_id == coin_id, Trade.server_time >= start_ms, Trade.server_time < end_ms)
        .order_by(Trade.server_time, Trade.tid)
    )
    return _frame(list(session.execute(query)), _TRADES_COLUMNS)


def coverage(session: Session, run_id: int) -> pd.DataFrame:
    """One row per subscription of the run: coin, channel, connection_id,
    start_ms (subscribed_at) and end_ms (unsubscribed_at, NaN while open),
    sorted by coin, channel, start_ms. Subscriptions without a coin are
    omitted."""
    query = (
        select(
            Asset.name,
            ConnectionSubscription.channel,
            ConnectionSubscription.connection_id,
            ConnectionSubscription.subscribed_at,
            ConnectionSubscription.unsubscribed_at,
        )
        .join(Connection, Connection.id == ConnectionSubscription.connection_id)
        .join(Asset, Asset.id == ConnectionSubscription.coin_id)
        .where(Connection.run_id == run_id)
        # channel is a native enum: cast so it sorts alphabetically, not by declaration order.
        .order_by(
            Asset.name,
            ConnectionSubscription.channel.cast(String),
            ConnectionSubscription.subscribed_at,
        )
    )
    return _frame(list(session.execute(query)), _COVERAGE_COLUMNS)
