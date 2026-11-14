"""Stored market data as pandas frames for research (plain Python or Jupyter):

    from research.marketdata.data import load_bbo, load_trades, load_gaps, with_mid_before
    bbo = load_bbo("BTC", "2026-11-13", "2026-11-14")
    trades = with_mid_before(load_trades("BTC", "2026-11-13", "2026-11-14"), bbo)
    gaps = load_gaps("BTC", "2026-11-13", "2026-11-14")      # never carry the book across these

``coins`` is one wire name ("BTC", "xyz:NVDA", a stablecoin pair "@230") or a list; ``start``/``end`` are
anything ``parse_time`` accepts (naive times are UTC), and the range is ``[start, end)`` on exchange time.
``source`` is None (the database in MARKET_DATA_DATABASE_URL) or a SQLAlchemy session factory.

Times are ``datetime64[ns, UTC]``; prices and sizes float64 in normal units (stored as exact 1e-8 fixed
point; the float is the nearest double); a missing book side is NaN. Prices are in the coin's own
stablecoin (``stable``); when a loaded coin is not priced in USDC the frame also has ``usdc_rate``. Data of
a collection that is still running is readable. Rows are streamed in chunks; memory is the size of the
returned frame.
"""

from __future__ import annotations

import functools
import os
import time
from collections.abc import Iterable, Sequence

import numpy as np
import pandas as pd
import pyarrow as pa
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from research.marketdata.coverage import gaps, scope_range, subscription_intervals
from research.marketdata.schema import Asset, Bbo, Trade
from research.marketdata.stablecoins import USDC, StableMap, load_stablecoins
from research.marketdata.tracker import ACTIVITY_LOOKBACK_MS
from research.marketdata.units import SCALES, to_float
from research.timeutil import parse_time

CHUNK_ROWS = 200_000
CHANNELS = ("bbo", "trades")
AT_RECV = ("mid_at_recv", "best_bid_at_recv", "best_ask_at_recv")
# The exchange clock (server_time) and ours (local_recv_time, init_time) agree to well within this.
CLOCK_SLACK_MS = ACTIVITY_LOOKBACK_MS["bbo"]

BBO_COLUMNS = ["time", "recv_time", "coin", "stable", "bid_px", "bid_sz", "bid_n", "ask_px", "ask_sz", "ask_n",
               "mid", "spread", "seed", "connection_id"]
TRADE_COLUMNS = ["time", "recv_time", "coin", "stable", "tid", "side", "px", "sz", "replay", "connection_id",
                 "hash", "buyer", "seller"]


# -- the rules and the queries shared with export ---------------------------------------------------

def stream(session, query, chunk_rows: int = CHUNK_ROWS):
    """The rows of ``query`` in lists of up to ``chunk_rows``, streamed from the server."""
    result = session.execute(query.execution_options(yield_per=chunk_rows))
    while rows := result.fetchmany(chunk_rows):
        yield rows


def first_bbo_ids(session, conn_ids: Iterable[int], coin_ids: Iterable[int], hi_ms: int | None = None) -> set[int]:
    """Ids of the ``seed`` rows: the first bbo row (by ``server_time``, then ``id``) of each (connection, coin)
    over the connection's whole data. ``hi_ms``: an exclusive ``server_time`` bound the caller knows those
    first rows lie under (e.g. the end of a window they were seen in).

    Each lookup is a short forward index scan from the connection's start to its end: a bbo row is never
    older than its connection (the bbo channel sends nothing on subscribe; the starting book is taken live),
    give or take the clock slack between the exchange's clock and ours."""
    conn_ids, coin_ids = list(conn_ids), list(coin_ids)
    if not conn_ids or not coin_ids:
        return set()
    query = text(
        "SELECT f.id FROM connections c CROSS JOIN unnest(:coins) AS k(coin_id) CROSS JOIN LATERAL ("
        " SELECT b.id FROM bbo b WHERE b.coin_id = k.coin_id AND b.connection_id = c.id"
        " AND b.server_time >= c.init_time - :slack AND b.server_time < LEAST(c.ended_time + :slack, :hi)"
        " ORDER BY b.server_time, b.id LIMIT 1) f "
        "WHERE c.id = ANY(:conns)")
    return set(session.execute(query, {"coins": coin_ids, "conns": conn_ids, "slack": CLOCK_SLACK_MS,
                                       "hi": 2**62 if hi_ms is None else hi_ms}).scalars())


def first_trade_recv(session, pairs: Iterable[tuple[int, int]], hi_ms: int) -> dict[tuple[int, int], int]:
    """(connection_id, coin_id) -> the minimum ``local_recv_time`` of its stored trades, for ``replay_flags``.

    Rows with ``server_time >= hi_ms`` are skipped: pass ``hi_ms`` above the latest ``local_recv_time`` you
    test plus ``CLOCK_SLACK_MS``; such rows arrived later, so they cannot lower the minimum it is compared to.
    There is no lower bound: a replay can be hours older than its connection."""
    pairs = set(pairs)
    if not pairs:
        return {}
    query = (select(Trade.connection_id, Trade.coin_id, func.min(Trade.local_recv_time))
             .where(Trade.connection_id.in_({p[0] for p in pairs}), Trade.coin_id.in_({p[1] for p in pairs}),
                    Trade.server_time < hi_ms)
             .group_by(Trade.connection_id, Trade.coin_id))
    return {(conn, coin): low for conn, coin, low in session.execute(query)}


def replay_flags(trades: pd.DataFrame, first_recv: pd.Series | None = None) -> pd.Series:
    """THE replay rule (the one definition: the database, exports and old export folders all use it).

    A trade is a replay (re-sent by Hyperliquid on subscribe, not live) when its ``local_recv_time`` equals
    the minimum ``local_recv_time`` of its (connection_id, coin) over the connection's whole data, i.e. it is
    in the first trades message stored on that connection, AND its ``mid_at_recv``, ``best_bid_at_recv`` and
    ``best_ask_at_recv`` are all null (the collector stores replays without a book; this stops a connection
    whose replay was entirely de-duplicated from flagging its first live message). Known limit: a live trade
    in the first stored message that arrives before any book on that connection is flagged too (rare: the
    starting book arrives within the first second). A trade without a connection is never a replay.

    ``trades`` needs ``connection_id``, ``coin``, ``local_recv_time`` (epoch ms) and the ``*_at_recv``
    columns. ``first_recv`` (aligned with ``trades``) is that minimum per row; by default it is taken from
    ``trades`` itself, which is right only when the frame holds each connection's whole data."""
    if first_recv is None:
        first_recv = trades.groupby(["connection_id", "coin"])["local_recv_time"].transform("min")
    first = (trades["local_recv_time"] == first_recv).fillna(False).astype(bool)
    return first & trades[list(AT_RECV)].isna().all(axis=1)


# -- loading --------------------------------------------------------------------------------------

@functools.cache
def _default_factory() -> sessionmaker:
    from research.db import session_factory
    return session_factory()


@functools.cache
def _stable_map() -> StableMap:
    """Coin -> stablecoin, from the Hyperliquid API once per process."""
    from research.data.hl_market_client import default_client
    return load_stablecoins(default_client())


def _factory(source) -> sessionmaker:
    if source is None:
        return _default_factory()
    if isinstance(source, (str, os.PathLike)):
        raise NotImplementedError("export folders cannot be read yet; use the database (source=None)")
    return source


def _now() -> int:
    return int(time.time() * 1000)


def _names(coins: str | Sequence[str]) -> list[str]:
    names = list(dict.fromkeys([coins] if isinstance(coins, str) else coins))
    if not names:
        raise ValueError("no coins given")
    return names


def _range(start, end) -> tuple[int, int]:
    lo, hi = parse_time(start), parse_time(end)
    if hi <= lo:
        raise ValueError(f"the end ({end!r}) must be after the start ({start!r})")
    return lo, hi


def _coin_ids(session, names: list[str]) -> dict[str, int]:
    """name -> asset id, in name order; a perp wins over a same-named spot asset. ValueError names unknown coins."""
    found: dict[str, int] = {}
    for name, coin_id, kind in session.execute(
            select(Asset.name, Asset.id, Asset.asset_type).where(Asset.name.in_(names))):
        if name not in found or kind != "spot":
            found[name] = coin_id
    missing = [n for n in names if n not in found]
    if missing:
        raise ValueError(f"unknown coin(s): {', '.join(map(repr, missing))}")
    return {n: found[n] for n in sorted(names)}


def _read(session, query, columns: list[str]) -> dict[str, np.ndarray | pa.Array]:
    """``query`` streamed into one array per column (``columns`` name the selected columns in order):
    fixed-point columns (``SCALES``) as float64 in normal units, the others as arrow arrays (nulls kept)."""
    parts: list[list] = [[] for _ in columns]
    for rows in stream(session, query):
        for name, part, values in zip(columns, parts, zip(*rows)):
            part.append(to_float(values, SCALES[name]) if name in SCALES else pa.array(values))
    out: dict[str, np.ndarray | pa.Array] = {}
    for name, part in zip(columns, parts):
        if name in SCALES:
            out[name] = np.concatenate(part) if part else np.empty(0)
        else:       # a chunk of nulls only has the null type
            kind = next((a.type for a in part if a.type != pa.null()), pa.int64())
            out[name] = pa.concat_arrays([a.cast(kind) for a in part]) if part else pa.array([], kind)
    return out


def _ints(values: pa.Array) -> np.ndarray:
    return values.cast(pa.int64()).to_numpy(zero_copy_only=False)


def _nullable_ints(values: pa.Array) -> pd.arrays.IntegerArray:
    values = values.cast(pa.int64())
    return pd.arrays.IntegerArray(values.fill_null(0).to_numpy(zero_copy_only=False),
                                  values.is_null().to_numpy(zero_copy_only=False))


def _times(ms: np.ndarray) -> pd.DatetimeIndex:
    return pd.to_datetime(ms, unit="ms", utc=True).as_unit("ns")


def _objects(values) -> pd.Series:
    """An object column (pandas would otherwise infer its own string dtype)."""
    if isinstance(values, pa.Array):
        values = values.to_numpy(zero_copy_only=False)
    return pd.Series(values, dtype=object)


def _lookup(keys: np.ndarray, mapping: dict) -> pd.Series:
    """``mapping[k]`` for each of ``keys`` (all present), vectorised, as an object column."""
    known = np.array(sorted(mapping))
    values = np.array([mapping[k] for k in known], dtype=object)
    return _objects(values[np.searchsorted(known, keys)] if len(known) else np.empty(0, dtype=object))


def _interval_of(ms: np.ndarray, intervals: list[tuple[int, int]]) -> np.ndarray:
    """For each time (epoch ms), the index of the merged, sorted ``[start, end)`` interval holding it; -1 if none."""
    if not intervals:
        return np.full(len(ms), -1)
    starts, ends = (np.array(col, dtype="int64") for col in zip(*intervals))
    i = np.searchsorted(starts, ms, side="right") - 1
    return np.where((i >= 0) & (ms < ends[np.maximum(i, 0)]), i, -1)


def _with_usdc_rate(session, df: pd.DataFrame, ms: np.ndarray, stables: StableMap, names: Iterable[str],
                    lo: int, hi: int) -> pd.DataFrame:
    """Adds ``usdc_rate`` when one of ``names`` is not priced in USDC (see ``load_bbo``)."""
    wanted = {stables.stable_of(n) for n in names} - {USDC}
    if not wanted:
        return df
    stable = df["stable"].to_numpy()
    rate = np.where(stable == USDC, 1.0, np.nan)
    now = _now()
    for coin in sorted(wanted):
        rows = np.flatnonzero(stable == coin)
        pair = stables.pair_of.get(coin)
        pair_id = None if pair is None or not len(rows) else session.scalar(
            select(Asset.id).where(Asset.name == pair, Asset.asset_type == "spot"))
        if pair_id is None:
            continue
        cols = ["server_time", "bid_px", "ask_px"]
        last_before = (select(Bbo.server_time, Bbo.bid_px, Bbo.ask_px)
                       .where(Bbo.coin_id == pair_id, Bbo.server_time < lo)
                       .order_by(Bbo.server_time.desc(), Bbo.id.desc()).limit(1))
        inside = (select(Bbo.server_time, Bbo.bid_px, Bbo.ask_px)
                  .where(Bbo.coin_id == pair_id, Bbo.server_time >= lo, Bbo.server_time < hi)
                  .order_by(Bbo.server_time, Bbo.id))
        quotes = [_read(session, q, cols) for q in (last_before, inside)]
        pair_t = np.concatenate([_ints(q["server_time"]) for q in quotes])
        right = pd.DataFrame({"t": pair_t, "pair_t": pair_t,
                              "rate": np.concatenate([(q["bid_px"] + q["ask_px"]) / 2 for q in quotes])})
        left = pd.DataFrame({"t": ms[rows], "row": rows}).sort_values("t", kind="stable")
        matched = pd.merge_asof(left, right, on="t", direction="backward", allow_exact_matches=True)
        # The pair row must lie in the same covered stretch as the row: never a mid from before a pair gap.
        first = min(lo, int(pair_t[0])) if len(pair_t) else lo
        top = min(hi, now)
        covered = [] if top <= first else subscription_intervals(
            session, scope_range(session, first, top, now), [pair_id], now, (first, top)).get((pair_id, "bbo"), [])
        at_row = _interval_of(matched["t"].to_numpy(), covered)
        at_pair = _interval_of(matched["pair_t"].fillna(-1).to_numpy("int64"), covered)
        same = (at_row >= 0) & (at_row == at_pair)
        rate[matched["row"].to_numpy()] = np.where(same, matched["rate"].to_numpy(), np.nan)
    return df.assign(usdc_rate=rate)


def _finish(session, df: pd.DataFrame, ms: np.ndarray, names: list[str], lo: int, hi: int,
            columns: list[str]) -> pd.DataFrame:
    """Sort by coin (stable: rows arrive in time order per coin), add ``stable`` and ``usdc_rate``."""
    order = np.argsort(df["coin"].to_numpy().astype(str), kind="stable")
    df, ms = df.iloc[order].reset_index(drop=True), ms[order]
    stables = _stable_map()
    df["stable"] = _lookup(df["coin"].to_numpy(), {n: stables.stable_of(n) for n in names})
    df = _with_usdc_rate(session, df, ms, stables, names, lo, hi)
    return df[columns + [c for c in ("usdc_rate",) if c in df]]


def load_bbo(coins: str | Sequence[str], start, end, *, source=None) -> pd.DataFrame:
    """Every stored best bid/offer change of ``coins`` with ``start <= time < end``, sorted by coin, time (ties
    in stored order). Columns: time, recv_time (our receive time), coin, stable, bid_px, bid_sz, bid_n, ask_px,
    ask_sz, ask_n (``*_n``: orders at the level), mid, spread (ask - bid; both NaN if a side is missing),
    seed, connection_id, then usdc_rate if a loaded coin is not priced in USDC.

    ``seed``: the starting book the collector records on each (re)connect, not a book change. It is the first
    bbo row (by server_time, then id) of its (connection_id, coin) over the connection's whole data, not just
    the window: a window that starts after a connection's first row has no seed row for it.

    ``usdc_rate``: the value of one unit of the row's stablecoin in USDC (``px * usdc_rate`` is the USDC
    price). 1.0 for USDC coins; otherwise the mid of the stablecoin/USDC spot pair from the last pair bbo row
    at or before the row's time (read over the range plus the pair's last row before it); NaN before the
    pair's first row, where the row's time is in a gap of the pair's bbo coverage, when that pair row is from
    before such a gap (after a re-subscribe, until the pair's next row), or when the pair was not collected
    (never guessed). The coin -> stablecoin map comes from the Hyperliquid API, once per process."""
    lo, hi = _range(start, end)
    names = _names(coins)
    cols = ["id", "coin_id", "server_time", "local_recv_time", "connection_id",
            "bid_px", "bid_sz", "bid_n", "ask_px", "ask_sz", "ask_n"]
    with _factory(source)() as session:
        ids = _coin_ids(session, names)
        got = _read(session, select(*(getattr(Bbo, c) for c in cols))
                    .where(Bbo.coin_id.in_(list(ids.values())), Bbo.server_time >= lo, Bbo.server_time < hi)
                    .order_by(Bbo.coin_id, Bbo.server_time, Bbo.id), cols)
        conn = _nullable_ints(got["connection_id"])
        seeds = first_bbo_ids(session, {int(c) for c in conn.dropna()}, ids.values(), hi)
        name_of = {i: n for n, i in ids.items()}
        ms = _ints(got["server_time"])
        df = pd.DataFrame({
            "time": _times(ms), "recv_time": _times(_ints(got["local_recv_time"])),
            "coin": _lookup(_ints(got["coin_id"]), name_of),
            "bid_px": got["bid_px"], "bid_sz": got["bid_sz"], "bid_n": _nullable_ints(got["bid_n"]),
            "ask_px": got["ask_px"], "ask_sz": got["ask_sz"], "ask_n": _nullable_ints(got["ask_n"]),
            "mid": (got["bid_px"] + got["ask_px"]) / 2, "spread": got["ask_px"] - got["bid_px"],
            "seed": np.isin(_ints(got["id"]), np.fromiter(seeds, "int64", len(seeds))),
            "connection_id": conn,
        })
        return _finish(session, df, ms, names, lo, hi, BBO_COLUMNS)


def load_trades(coins: str | Sequence[str], start, end, *, source=None) -> pd.DataFrame:
    """Every stored trade of ``coins`` with ``start <= time < end``, sorted by coin, time, tid. Columns: time,
    recv_time, coin, stable, tid, side (the aggressor: "B" buyer lifted the ask, "A" seller hit the bid), px,
    sz, replay, connection_id, hash, buyer, seller, then usdc_rate as in ``load_bbo``. The stored ``*_at_recv``
    book is left out (it can already include the trade's own effect); ``with_mid_before`` gives the pre-trade
    mid.

    ``replay``: re-sent by Hyperliquid on (re)subscribe, not live; such trades can predate the connection by
    hours. The rule (see ``replay_flags``): the trade is in the first trades message stored for its
    (connection_id, coin) over the connection's whole data (its local_recv_time is that pair's minimum), and
    its mid_at_recv, best_bid_at_recv and best_ask_at_recv are all null. Known limit: a live trade in that
    first message that arrives before any book on the connection is flagged too (rare)."""
    lo, hi = _range(start, end)
    names = _names(coins)
    cols = ["coin_id", "tid", "server_time", "local_recv_time", "connection_id", "side", "px", "sz",
            "hash", "buyer", "seller", *AT_RECV]
    with _factory(source)() as session:
        ids = _coin_ids(session, names)
        got = _read(session, select(*(getattr(Trade, c) for c in cols))
                    .where(Trade.coin_id.in_(list(ids.values())), Trade.server_time >= lo, Trade.server_time < hi)
                    .order_by(Trade.coin_id, Trade.server_time, Trade.tid), cols)
        coin_ids, recv, conn = _ints(got["coin_id"]), _ints(got["local_recv_time"]), _nullable_ints(got["connection_id"])
        name_of = {i: n for n, i in ids.items()}
        book = pd.DataFrame({"connection_id": conn, "coin": coin_ids, "local_recv_time": recv,
                             **{c: got[c] for c in AT_RECV}})
        candidate = (book[list(AT_RECV)].isna().all(axis=1) & book["connection_id"].notna()).to_numpy()
        pairs = set(zip(conn[candidate].astype("int64").tolist(), coin_ids[candidate].tolist()))
        first = first_trade_recv(session, pairs, int(recv[candidate].max()) + CLOCK_SLACK_MS + 1 if pairs else 0)
        first_recv = np.full(len(book), np.nan)
        for i in np.flatnonzero(candidate):
            first_recv[i] = first.get((int(conn[i]), int(coin_ids[i])), np.nan)
        ms = _ints(got["server_time"])
        df = pd.DataFrame({
            "time": _times(ms), "recv_time": _times(recv), "coin": _lookup(coin_ids, name_of),
            "tid": _ints(got["tid"]), "side": _objects(got["side"]), "px": got["px"], "sz": got["sz"],
            "replay": replay_flags(book, pd.Series(first_recv)).to_numpy(), "connection_id": conn,
            **{c: _objects(got[c]) for c in ("hash", "buyer", "seller")},
        })
        return _finish(session, df, ms, names, lo, hi, TRADE_COLUMNS)


def _spans(coins, start, end, channel: str | None, source, complement: bool) -> pd.DataFrame:
    lo, hi = _range(start, end)
    names = _names(coins)
    if channel is not None and channel not in CHANNELS:
        raise ValueError(f"channel must be one of {', '.join(CHANNELS)}, not {channel!r}")
    now = _now()
    top = min(hi, now)
    with _factory(source)() as session:
        ids = _coin_ids(session, names)
        found = {} if top <= lo else subscription_intervals(
            session, scope_range(session, lo, top, now), ids.values(), now, (lo, top))
    rows = [(name, ch, s, e) for name, coin_id in ids.items() for ch in ([channel] if channel else CHANNELS)
            for s, e in (gaps(found.get((coin_id, ch), []), lo, top) if complement and top > lo
                         else found.get((coin_id, ch), []))]
    cols = list(zip(*rows)) or [(), (), (), ()]
    return pd.DataFrame({"coin": _objects(cols[0]), "channel": _objects(cols[1]),
                         "start": _times(np.array(cols[2], dtype="int64")),
                         "end": _times(np.array(cols[3], dtype="int64"))})


def load_coverage(coins: str | Sequence[str], start, end, *, channel: str | None = None,
                  source=None) -> pd.DataFrame:
    """When each coin was being collected inside ``[start, min(end, now))``: one row per interval (coin,
    channel, start, end), merged per coin and channel across connections and runs, sorted by coin, channel,
    start. ``channel``: "bbo" or "trades" (default both). A subscription still open counts as covered up to
    now."""
    return _spans(coins, start, end, channel, source, complement=False)


def load_gaps(coins: str | Sequence[str], start, end, *, channel: str | None = None,
              source=None) -> pd.DataFrame:
    """The complement of ``load_coverage`` inside ``[start, min(end, now))``, same columns: when nothing was
    collected (a coin and channel never covered is one gap over the whole range). Carrying a book forward
    across a gap is wrong: nothing was received then."""
    return _spans(coins, start, end, channel, source, complement=True)


def with_mid_before(trades: pd.DataFrame, bbo: pd.DataFrame) -> pd.DataFrame:
    """A copy of ``trades`` with ``mid_before`` (the mid of the last bbo row strictly before the trade, on the
    same coin and connection) and ``dist = px - mid_before`` (positive when a buyer pays above mid). NaN when
    the trade's connection has no earlier bbo row or the trade has no connection. Matching only within a
    connection never crosses a gap: a gap always starts a new connection."""
    out = trades.copy()
    mid = np.full(len(out), np.nan)

    def side(frame: pd.DataFrame, **extra) -> pd.DataFrame:
        has = frame["connection_id"].notna().to_numpy()
        return pd.DataFrame({"time": frame["time"].to_numpy("datetime64[ns]")[has], "coin": frame["coin"].to_numpy()[has],
                             "connection_id": frame["connection_id"].to_numpy(dtype="int64", na_value=0)[has],
                             **{k: v[has] for k, v in extra.items()}}).sort_values("time", kind="stable")

    left = side(out, row=np.arange(len(out)))
    right = side(bbo, mid_before=bbo["mid"].to_numpy())
    matched = pd.merge_asof(left, right, on="time", by=["coin", "connection_id"], direction="backward",
                            allow_exact_matches=False)
    mid[matched["row"].to_numpy()] = matched["mid_before"].to_numpy()
    out["mid_before"] = mid
    out["dist"] = out["px"].to_numpy() - mid
    return out
