"""Stored market data as pandas frames for research (plain Python or Jupyter):

    from research.marketdata.data import load_bbo, load_trades, load_gaps, with_mid_before
    bbo = load_bbo("BTC", "2026-11-13", "2026-11-14")
    trades = with_mid_before(load_trades("BTC", "2026-11-13", "2026-11-14"), bbo)
    gaps = load_gaps("BTC", "2026-11-13", "2026-11-14")      # never carry the book across these

``load_asset_ctx`` (oracle/mark/funding context of perps) and ``load_funding`` (settled hourly funding rates) read
the other two stored channels the same way.

``coins`` is one wire name ("BTC", "xyz:NVDA", a stablecoin pair "@230") or a list; ``start``/``end`` are
anything ``parse_time`` accepts (naive times are UTC), and the range is ``[start, end)`` on exchange time (for
``load_asset_ctx``, which has none, on our receive time).
``source`` is None (the database in MARKET_DATA_DATABASE_URL), a path to an export folder (see
``research.marketdata.export``; zip archives must be unzipped first) or a SQLAlchemy session factory; all
three give the same frames for the same data, with one exception: an old export folder (``trades.parquet``
without a ``replay`` column) derives ``replay`` from the folder's own rows, so it can differ from the
database when a windowed export cut off a connection's first trades message; and reading it loads every
row of the requested coins from ``trades.parquet`` before windowing (memory is not bounded by the returned
frame there).

Times are ``datetime64[ns, UTC]``; prices and sizes float64 in normal units (stored as exact 1e-8 fixed
point; the float is the nearest double); a missing book side is NaN. Prices are in the coin's own
stablecoin (``stable``); when a loaded coin is not priced in USDC the frame also has ``usdc_rate``. Data of
a collection that is still running is readable. Database rows are streamed in chunks; peak memory is about twice
the returned frame (the chunks, then their concatenation), and for an old export folder's trades the whole
``trades.parquet`` of the requested coins (above).
"""

from __future__ import annotations

import csv
import functools
import logging
import os
import time
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from research.marketdata.coverage import (
    ACTIVITY_LOOKBACK_MS,
    gaps,
    merge_intervals,
    scope_range,
    subscription_intervals,
)
from research.marketdata.parsers import CTX_VALUES, DATA_CHANNELS
from research.marketdata.schema import Asset, AssetCtx, Bbo, FundingRate, Trade
from research.marketdata.stablecoins import USDC, StableMap, load_stablecoins
from research.marketdata.units import SCALES, to_float_array
from research.timeutil import now_ms, parse_time

logger = logging.getLogger(__name__)

CHUNK_ROWS = 200_000
CHANNELS = DATA_CHANNELS
AT_RECV = ("mid_at_recv", "best_bid_at_recv", "best_ask_at_recv")
# The exchange clock (server_time) and ours (local_recv_time, init_time) agree to well within this.
CLOCK_SLACK_MS = ACTIVITY_LOOKBACK_MS["bbo"]

BBO_COLUMNS = ["time", "recv_time", "coin", "stable", "bid_px", "bid_sz", "bid_n", "ask_px", "ask_sz", "ask_n",
               "mid", "spread", "seed", "connection_id"]
CTX_COLUMNS = ["recv_time", "coin", *CTX_VALUES, "seed", "connection_id"]
FUNDING_COLUMNS = ["time", "coin", "funding_rate", "premium"]
TRADE_COLUMNS = ["time", "recv_time", "coin", "stable", "tid", "side", "px", "sz", "replay", "connection_id",
                 "hash", "buyer", "seller"]


# -- the rules and the queries shared with export ---------------------------------------------------

# The arrow type of every stored column that is not fixed point (those are float64, see ``SCALES``).
ARROW_TYPES = {
    "id": pa.int64(), "coin_id": pa.int32(), "tid": pa.int64(), "server_time": pa.int64(),
    "local_recv_time": pa.int64(), "connection_id": pa.int32(), "bid_n": pa.int32(), "ask_n": pa.int32(),
    "side": pa.string(), "hash": pa.string(), "buyer": pa.string(), "seller": pa.string(),
}


def column_chunks(session, query, columns: list[str], chunk_rows: int = CHUNK_ROWS) -> Iterator[dict[str, pa.Array]]:
    """``query`` streamed from the server in chunks of up to ``chunk_rows`` rows, one arrow array per
    selected column (``columns`` name them in order): fixed-point columns (``SCALES``) as float64 in
    normal units, nulls kept."""
    result = session.connection().execute(query.execution_options(stream_results=True, yield_per=chunk_rows))
    while rows := result.fetchmany(chunk_rows):
        yield {name: to_float_array(values, SCALES[name]) if name in SCALES else pa.array(values, ARROW_TYPES[name])
               for name, values in zip(columns, zip(*rows, strict=True), strict=True)}


# The time column each connection-tagged table is ordered, windowed and seeded by.
TIME_COLUMN = {"bbo": "server_time", "asset_ctx": "local_recv_time"}


def first_row_ids(session, table: str, conn_ids: Iterable[int], coin_ids: Iterable[int],
                  hi_ms: int | None = None) -> set[int]:
    """Ids of the ``seed`` rows of ``table`` ("bbo" or "asset_ctx"): the first row (by its ``TIME_COLUMN``, then
    ``id``) of each (connection, coin) over the connection's whole data. ``hi_ms``: an exclusive time bound
    the caller knows those first rows lie under (e.g. the end of a window they were seen in).

    Each lookup is a short forward index scan from the connection's start to its end: a bbo row is never
    older than its connection (the bbo channel sends nothing on subscribe; the starting book is taken live),
    nor is a ctx row (stamped on receipt), give or take the clock slack between the exchange's clock and ours."""
    conn_ids, coin_ids = list(conn_ids), list(coin_ids)
    if not conn_ids or not coin_ids:
        return set()
    at = TIME_COLUMN[table]
    query = text(
        f"SELECT f.id FROM connections c CROSS JOIN unnest(:coins) AS k(coin_id) CROSS JOIN LATERAL ("
        f" SELECT b.id FROM {table} b WHERE b.coin_id = k.coin_id AND b.connection_id = c.id"
        f" AND b.{at} >= c.init_time - :slack AND b.{at} < LEAST(c.ended_time + :slack, :hi)"
        f" ORDER BY b.{at}, b.id LIMIT 1) f "
        "WHERE c.id = ANY(:conns)")
    return set(session.execute(query, {"coins": coin_ids, "conns": conn_ids, "slack": CLOCK_SLACK_MS,
                                       "hi": 2**62 if hi_ms is None else hi_ms}).scalars())


def first_trade_recv(session, pairs: Iterable[tuple[int, int]], hi_ms: int) -> dict[tuple[int, int], int]:
    """(connection_id, coin_id) -> the minimum ``local_recv_time`` of its stored trades, for ``replay_flags``.

    Rows with ``server_time >= hi_ms`` are skipped: pass ``hi_ms`` above the latest ``local_recv_time`` you
    test plus ``CLOCK_SLACK_MS``; such rows arrived later, so they cannot lower the minimum it is compared to.
    There is no lower bound: a replay can be hours older than its connection."""
    # shortcut: no connection_id index, so this scans every trade of the coin before ``hi_ms``, upgrade with an
    # index on (connection_id, coin_id) when a read over a long history is slow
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
    no_book = trades[list(AT_RECV)].isna().all(axis=1).to_numpy()
    return pd.Series(_replay(trades["local_recv_time"].to_numpy(), first_recv.to_numpy(dtype="float64"), no_book),
                     index=trades.index)


def _replay(recv: np.ndarray, first_recv: np.ndarray, no_book: np.ndarray) -> np.ndarray:
    """The two conditions of ``replay_flags`` on arrays (``first_recv`` is NaN where there is none). Both
    callers must derive ``no_book`` from ``AT_RECV``."""
    # shortcut: a live trade in a connection's first trades message that precedes any book is flagged replay too,
    # upgrade by storing the flag at collection time (a schema change) if that ever matters
    return (recv == first_recv) & no_book


def database_replay(session, columns: dict[str, pa.Array]) -> np.ndarray:
    """``replay_flags`` of trades read from the database (any slice of their connections' data). ``columns``:
    arrow arrays ``coin_id``, ``connection_id``, ``local_recv_time`` and the ``AT_RECV`` columns, as
    ``column_chunks`` gives them."""
    coin_ids, recv = _ints(columns["coin_id"]), _ints(columns["local_recv_time"])
    conn = columns["connection_id"].fill_null(0).to_numpy(zero_copy_only=False).astype("int64")
    no_book = np.logical_and.reduce([np.isnan(_numpy(columns[c])) for c in AT_RECV])
    candidate = no_book & columns["connection_id"].is_valid().to_numpy(zero_copy_only=False)
    pairs = set(zip(conn[candidate].tolist(), coin_ids[candidate].tolist(), strict=True))
    first = first_trade_recv(session, pairs, int(recv[candidate].max()) + CLOCK_SLACK_MS + 1 if pairs else 0)
    first_recv = np.full(len(recv), np.nan)
    for i in np.flatnonzero(candidate):
        first_recv[i] = first.get((int(conn[i]), int(coin_ids[i])), np.nan)
    return _replay(recv, first_recv, no_book)


# -- sources: the database and export folders -------------------------------------------------------
# Each answers the same questions in the same terms; the frames are built from the answers below.

def _unknown(names: list[str], known) -> None:
    missing = [n for n in names if n not in known]
    if missing:
        raise ValueError(f"unknown coin(s): {', '.join(map(repr, missing))}")


def _coin_ids(session, names: list[str]) -> dict[str, int]:
    """name -> asset id, in name order; a perp wins over a same-named spot asset. ValueError names unknown coins."""
    found: dict[str, int] = {}
    for name, coin_id, kind in session.execute(
            select(Asset.name, Asset.id, Asset.asset_type).where(Asset.name.in_(names))):
        if name not in found or kind != "spot":
            found[name] = coin_id
    _unknown(names, found)
    return {n: found[n] for n in sorted(names)}


def _read(session, query, columns: list[str]) -> dict[str, pa.Array]:
    """``query`` streamed into one arrow array per column (see ``column_chunks``)."""
    parts = list(column_chunks(session, query, columns))
    return {name: pa.chunked_array([p[name] for p in parts], pa.float64() if name in SCALES else ARROW_TYPES[name])
            .combine_chunks() for name in columns}


def _ints(values: pa.Array) -> np.ndarray:
    return values.cast(pa.int64()).to_numpy(zero_copy_only=False)


def _numpy(values: pa.Array) -> np.ndarray:
    return values.to_numpy(zero_copy_only=False)


def _nullable_ints(values: pa.Array) -> pd.arrays.IntegerArray:
    values = values.cast(pa.int64())
    return pd.arrays.IntegerArray(values.fill_null(0).to_numpy(zero_copy_only=False),
                                  values.is_null().to_numpy(zero_copy_only=False))


class _Database:
    def __init__(self, factory: sessionmaker):
        self.factory = factory

    def __enter__(self):
        self.session = self.factory()
        return self

    def __exit__(self, *exc):
        self.session.close()

    def bbo(self, names: list[str], lo: int, hi: int) -> dict:
        cols = ["id", "coin_id", "server_time", "local_recv_time", "connection_id",
                "bid_px", "bid_sz", "bid_n", "ask_px", "ask_sz", "ask_n"]
        ids = _coin_ids(self.session, names)
        got = _read(self.session, select(*(getattr(Bbo, c) for c in cols))
                    .where(Bbo.coin_id.in_(list(ids.values())), Bbo.server_time >= lo, Bbo.server_time < hi)
                    .order_by(Bbo.coin_id, Bbo.server_time, Bbo.id), cols)
        conn = _nullable_ints(got["connection_id"])
        seeds = first_row_ids(self.session, "bbo", {int(c) for c in conn.dropna()}, ids.values(), hi)
        return {**got, "ms": _ints(got["server_time"]), "recv": _ints(got["local_recv_time"]),
                "coin": _lookup(_ints(got["coin_id"]), {i: n for n, i in ids.items()}),
                "seed": np.isin(_ints(got["id"]), np.fromiter(seeds, "int64", len(seeds)))}

    def trades(self, names: list[str], lo: int, hi: int) -> dict:
        cols = ["coin_id", "tid", "server_time", "local_recv_time", "connection_id", "side", "px", "sz",
                "hash", "buyer", "seller", *AT_RECV]
        ids = _coin_ids(self.session, names)
        got = _read(self.session, select(*(getattr(Trade, c) for c in cols))
                    .where(Trade.coin_id.in_(list(ids.values())), Trade.server_time >= lo, Trade.server_time < hi)
                    .order_by(Trade.coin_id, Trade.server_time, Trade.tid), cols)
        return {**got, "ms": _ints(got["server_time"]), "recv": _ints(got["local_recv_time"]),
                "coin": _lookup(_ints(got["coin_id"]), {i: n for n, i in ids.items()}),
                "replay": database_replay(self.session, got)}

    def asset_ctx(self, names: list[str], lo: int, hi: int) -> dict:
        cols = ["id", "coin_id", "local_recv_time", "connection_id", *CTX_VALUES]
        ids = _coin_ids(self.session, names)
        got = _read(self.session, select(*(getattr(AssetCtx, c) for c in cols))
                    .where(AssetCtx.coin_id.in_(list(ids.values())), AssetCtx.local_recv_time >= lo,
                           AssetCtx.local_recv_time < hi)
                    .order_by(AssetCtx.coin_id, AssetCtx.local_recv_time, AssetCtx.id), cols)
        conn = _nullable_ints(got["connection_id"])
        seeds = first_row_ids(self.session, "asset_ctx", {int(c) for c in conn.dropna()}, ids.values(), hi)
        return {**got, "recv": _ints(got["local_recv_time"]),
                "coin": _lookup(_ints(got["coin_id"]), {i: n for n, i in ids.items()}),
                "seed": np.isin(_ints(got["id"]), np.fromiter(seeds, "int64", len(seeds)))}

    def funding(self, names: list[str], lo: int, hi: int) -> dict:
        cols = ["coin_id", "server_time", "funding_rate", "premium"]
        ids = _coin_ids(self.session, names)
        got = _read(self.session, select(*(getattr(FundingRate, c) for c in cols))
                    .where(FundingRate.coin_id.in_(list(ids.values())), FundingRate.server_time >= lo,
                           FundingRate.server_time < hi)
                    .order_by(FundingRate.coin_id, FundingRate.server_time), cols)
        return {**got, "ms": _ints(got["server_time"]),
                "coin": _lookup(_ints(got["coin_id"]), {i: n for n, i in ids.items()})}

    def stables(self, names: list[str]) -> tuple[dict[str, str], dict[str, str]]:
        """(coin -> the stablecoin it is priced in, non-USDC stablecoin -> its spot pair vs USDC)."""
        stables = _stable_map()
        return {n: stables.stable_of(n) for n in names}, stables.pair_of

    def pair_quotes(self, pair: str, lo: int, hi: int) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
        """(time ms, receive time ms, mid) of the pair's bbo rows: the last one before ``lo``, then those in ``[lo, hi)``;
        None if the pair was never collected."""
        pair_id = self.session.scalar(select(Asset.id).where(Asset.name == pair, Asset.asset_type == "spot"))
        if pair_id is None:
            return None
        cols = ["server_time", "local_recv_time", "bid_px", "ask_px"]
        last_before = (select(*(getattr(Bbo, c) for c in cols))
                       .where(Bbo.coin_id == pair_id, Bbo.server_time < lo)
                       .order_by(Bbo.server_time.desc(), Bbo.id.desc()).limit(1))
        inside = (select(*(getattr(Bbo, c) for c in cols))
                  .where(Bbo.coin_id == pair_id, Bbo.server_time >= lo, Bbo.server_time < hi)
                  .order_by(Bbo.server_time, Bbo.id))
        quotes = [_read(self.session, q, cols) for q in (last_before, inside)]
        return (np.concatenate([_ints(q["server_time"]) for q in quotes]),
                np.concatenate([_ints(q["local_recv_time"]) for q in quotes]),
                np.concatenate([(_numpy(q["bid_px"]) + _numpy(q["ask_px"])) / 2 for q in quotes]))

    def intervals(self, names: list[str], lo: int, top: int) -> dict[tuple[str, str], list[tuple[int, int]]]:
        """(coin, channel) -> the merged intervals inside ``[lo, top)`` during which it was being collected."""
        ids = _coin_ids(self.session, names)
        if top <= lo:
            return {}
        now = now_ms()
        found = subscription_intervals(self.session, scope_range(self.session, lo, top, now), ids.values(), now,
                                       (lo, top))
        name_of = {i: n for n, i in ids.items()}
        return {(name_of[coin_id], channel): spans for (coin_id, channel), spans in found.items()}


class _Folder:
    """An export folder: bbo.parquet, trades.parquet, asset_ctx.parquet, funding.parquet, coverage.csv, coins.csv
    (older folders have no ``replay`` column, nor the ctx and funding files). Coins are known by name only, so a perp
    and a spot asset of one name would be mixed (Hyperliquid's spot pairs are named "@230" or "PURR/USDC", never like a
    perp). If the stablecoin lookup failed at export time, that column is blank: every ``stable`` is "?".
    Folders written before 2026-12-22 call every spot pair USDC-priced, also one quoted in USDH, USDE or USDT0: export
    those again."""

    def __init__(self, path: Path):
        if not (path / "coins.csv").is_file():
            raise ValueError(f"{path} is not an export folder (no coins.csv there; unzip an archive first)")
        self.path = path
        with open(path / "coins.csv", newline="", encoding="utf-8") as f:
            self.coins = {row["coin"]: row for row in csv.DictReader(f)}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def _table(self, file: str, names: list[str], lo: int | None = None, hi: int | None = None, columns=None,
               time: str = "server_time"):
        """The rows of ``names`` (and, with ``lo``/``hi``, with ``lo <= time < hi``) as a dict of arrays."""
        _unknown(names, self.coins)
        if not (self.path / file).is_file():
            raise ValueError(f"{self.path} has no {file}: it was exported before that channel was stored; re-export it")
        filters: list[tuple[str, str, Any]] = [("coin", "in", names)]
        if lo is not None:
            filters += [(time, ">=", lo), (time, "<", hi)]
        table = pq.read_table(self.path / file, columns=columns, filters=filters)
        return {name: table[name].combine_chunks() for name in table.column_names}

    def bbo(self, names: list[str], lo: int, hi: int) -> dict:
        got = self._table("bbo.parquet", names, lo, hi)
        return {**got, "ms": _ints(got["server_time"]), "recv": _ints(got["local_recv_time"]),
                "coin": got["coin"], "seed": _numpy(got["is_snapshot"])}

    def asset_ctx(self, names: list[str], lo: int, hi: int) -> dict:
        got = self._table("asset_ctx.parquet", names, lo, hi, time="local_recv_time")
        return {**got, "recv": _ints(got["local_recv_time"]), "seed": _numpy(got["is_snapshot"])}

    def funding(self, names: list[str], lo: int, hi: int) -> dict:
        got = self._table("funding.parquet", names, lo, hi)
        return {**got, "ms": _ints(got["server_time"])}

    def trades(self, names: list[str], lo: int, hi: int) -> dict:
        # shortcut: an old folder (no replay column) is read whole before windowing, upgrade by re-exporting it
        old = "replay" not in pq.read_schema(self.path / "trades.parquet").names
        got = self._table("trades.parquet", names, *((None, None) if old else (lo, hi)))
        ms = _ints(got["server_time"])
        if old:      # the rule over the folder's own rows of these coins (every row is read, then windowed):
            #           a windowed export that cut off a connection's first message can differ from the database
            book = pd.DataFrame({"connection_id": _nullable_ints(got["connection_id"]), "coin": _numpy(got["coin"]),
                                 "local_recv_time": _ints(got["local_recv_time"]),
                                 **{c: _numpy(got[c]) for c in AT_RECV}})
            got["replay"] = pa.array(replay_flags(book).to_numpy())
            keep = (ms >= lo) & (ms < hi)
            got, ms = {name: array.filter(pa.array(keep)) for name, array in got.items()}, ms[keep]
        return {**got, "ms": ms, "recv": _ints(got["local_recv_time"]), "replay": _numpy(got["replay"])}

    def stables(self, names: list[str]) -> tuple[dict[str, str], dict[str, str]]:
        """As ``_Database.stables``, from coins.csv: a blank cell is an unknown stablecoin ("?"), the cell of a
        stablecoin's own pair reads "USDH/USDC" (priced in USDC)."""
        _unknown(names, self.coins)
        cell = {coin: row["stablecoin"] for coin, row in self.coins.items()}
        return ({n: cell[n].split("/")[-1] or "?" for n in names},
                {c.split("/")[0]: coin for coin, c in cell.items() if "/" in c})

    def pair_quotes(self, pair: str, lo: int, hi: int) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
        if pair not in self.coins:
            return None
        got = self._table("bbo.parquet", [pair], 0, hi, ["server_time", "local_recv_time", "bid_px", "ask_px"])
        t = _ints(got["server_time"])
        mid = (_numpy(got["bid_px"]) + _numpy(got["ask_px"])) / 2
        keep = np.concatenate([np.flatnonzero(t < lo)[-1:], np.flatnonzero(t >= lo)])
        return t[keep], _ints(got["local_recv_time"])[keep], mid[keep]

    def intervals(self, names: list[str], lo: int, top: int) -> dict[tuple[str, str], list[tuple[int, int]]]:
        _unknown(names, self.coins)
        raw: dict[tuple[str, str], list[tuple[int, int]]] = {}
        with open(self.path / "coverage.csv", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                begin, end = max(int(row["start_ms"]), lo), min(int(row["end_ms"]), top)
                if row["coin"] in names and begin < end:
                    raw.setdefault((row["coin"], row["channel"]), []).append((begin, end))
        return {key: merge_intervals(spans) for key, spans in raw.items()}


# -- loading --------------------------------------------------------------------------------------

@functools.cache
def _default_factory() -> sessionmaker:
    from research.db import session_factory
    return session_factory()


_STABLECOIN_RETRY_S = 60.0         # an unreachable API costs each try a timeout: one per minute, not one per read
_stablecoin_lookup_failed_s: float | None = None        # time.monotonic() of the last failure


@functools.cache      # a failure raises, so it is not cached
def _loaded_stable_map() -> StableMap:
    from research.data.hl_market_client import default_client
    return load_stablecoins(default_client())


def _stable_map() -> StableMap:
    """Coin -> stablecoin, from the Hyperliquid API once per process. API unreachable: one WARNING and the
    map that needs no lookup (native perps in USDC; HIP-3 dexes and spot pairs are "?", so their ``usdc_rate``
    is NaN, never guessed), for ``_STABLECOIN_RETRY_S`` before the next try."""
    global _stablecoin_lookup_failed_s
    offline = StableMap({"": USDC}, {})
    looked_up = _loaded_stable_map.cache_info().currsize > 0        # perhaps by another thread since the failure
    if (not looked_up and _stablecoin_lookup_failed_s is not None
            and time.monotonic() - _stablecoin_lookup_failed_s < _STABLECOIN_RETRY_S):
        return offline
    try:
        return _loaded_stable_map()
    except Exception as exc:  # noqa: BLE001 - stored data stays readable offline
        logger.warning("could not look up the stablecoins (%s); HIP-3 coins and spot pairs get stable '?' and a NaN usdc_rate "
                       "until the Hyperliquid API is reachable (asked again after %g s)", exc, _STABLECOIN_RETRY_S)
        _stablecoin_lookup_failed_s = time.monotonic()
        return offline


def _source(source) -> _Database | _Folder:
    if source is None:
        return _Database(_default_factory())
    if isinstance(source, (str, os.PathLike)):
        return _Folder(Path(source))
    return _Database(source)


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


def _covered_until(ms: np.ndarray, intervals: list[tuple[int, int]]) -> np.ndarray:
    """For each time (epoch ms), the end of the last merged, sorted interval that starts at or before it; -1 if none."""
    starts = [start for start, _ in intervals]
    ends = np.array([-1, *(end for _, end in intervals)], dtype="int64")
    return ends[np.searchsorted(starts, ms, side="right")]


def _with_usdc_rate(src, df: pd.DataFrame, ms: np.ndarray, stables: set[str], pair_of: dict[str, str],
                    lo: int, hi: int) -> pd.DataFrame:
    """Adds ``usdc_rate`` when one of the loaded coins is not priced in USDC (see ``load_bbo``)."""
    wanted = stables - {USDC}
    if not wanted:
        return df
    stable = df["stable"].to_numpy()
    rate = np.where(stable == USDC, 1.0, np.nan)
    for coin in sorted(wanted):
        rows = np.flatnonzero(stable == coin)
        pair = pair_of.get(coin)
        quotes = None if pair is None or not len(rows) else src.pair_quotes(pair, lo, hi)
        if quotes is None:
            continue
        pair_t, pair_recv, pair_mid = quotes
        # A pair row counts until the end of the covered stretch it was received in: never a mid from before a pair
        # gap. By receive time, as the coverage is on our clock: the starting book's exchange time is a bit earlier.
        # (Our clock can also run behind the exchange's: then the exchange time is the better bound.)
        right = pd.DataFrame({"t": pair_t, "pair_recv": np.maximum(pair_recv, pair_t), "rate": pair_mid})
        left = pd.DataFrame({"t": ms[rows], "row": rows}).sort_values("t", kind="stable")
        matched = pd.merge_asof(left, right, on="t", direction="backward", allow_exact_matches=True)
        first = min(lo, int(pair_t[0])) if len(pair_t) else lo
        covered = src.intervals([pair], first, min(hi, now_ms())).get((pair, "bbo"), [])
        known = matched["t"].to_numpy() < _covered_until(matched["pair_recv"].fillna(-1).to_numpy("int64"), covered)
        rate[matched["row"].to_numpy()] = np.where(known, matched["rate"].to_numpy(), np.nan)
    return df.assign(usdc_rate=rate)


def _coin_order(coins: pd.Series) -> np.ndarray:
    """The order that sorts rows by coin, stable: rows arrive in time order per coin."""
    return np.argsort(coins.to_numpy().astype(str), kind="stable")


def _finish(src, df: pd.DataFrame, ms: np.ndarray, names: list[str], lo: int, hi: int,
            columns: list[str]) -> pd.DataFrame:
    """Sort by coin (stable: rows arrive in time order per coin), add ``stable`` and ``usdc_rate``."""
    order = _coin_order(df["coin"])
    df, ms = df.iloc[order].reset_index(drop=True), ms[order]
    stable_of, pair_of = src.stables(names)
    df["stable"] = _lookup(df["coin"].to_numpy(), stable_of)
    df = _with_usdc_rate(src, df, ms, set(stable_of.values()), pair_of, lo, hi)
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
    pair's first row, in a gap of the pair's bbo coverage and after it until the pair's next row, or when the
    pair was not collected
    (never guessed). The coin -> stablecoin map comes from the Hyperliquid API, once per process; when the API is
    unreachable a WARNING is logged and the ``stable`` of a HIP-3 coin or spot pair is "?" with a NaN ``usdc_rate``, also for the
    reads in the minute after it (then the API is asked again)."""
    lo, hi = _range(start, end)
    names = _names(coins)
    with _source(source) as src:
        got = src.bbo(names, lo, hi)
        bid_px, ask_px = _numpy(got["bid_px"]), _numpy(got["ask_px"])
        df = pd.DataFrame({
            "time": _times(got["ms"]), "recv_time": _times(got["recv"]), "coin": _objects(got["coin"]),
            "bid_px": bid_px, "bid_sz": _numpy(got["bid_sz"]), "bid_n": _nullable_ints(got["bid_n"]),
            "ask_px": ask_px, "ask_sz": _numpy(got["ask_sz"]), "ask_n": _nullable_ints(got["ask_n"]),
            "mid": (bid_px + ask_px) / 2, "spread": ask_px - bid_px, "seed": got["seed"],
            "connection_id": _nullable_ints(got["connection_id"]),
        })
        return _finish(src, df, got["ms"], names, lo, hi, BBO_COLUMNS)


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
    first message that arrives before any book on the connection is flagged too (rare). From an old export
    folder (no ``replay`` column) it is derived from the folder's own rows instead, which differs from the
    database when a windowed export cut off a connection's first message; that read also loads every row
    of the requested coins before windowing."""
    lo, hi = _range(start, end)
    names = _names(coins)
    with _source(source) as src:
        got = src.trades(names, lo, hi)
        df = pd.DataFrame({
            "time": _times(got["ms"]), "recv_time": _times(got["recv"]), "coin": _objects(got["coin"]),
            "tid": _ints(got["tid"]), "side": _objects(got["side"]), "px": _numpy(got["px"]), "sz": _numpy(got["sz"]),
            "replay": got["replay"], "connection_id": _nullable_ints(got["connection_id"]),
            **{c: _objects(got[c]) for c in ("hash", "buyer", "seller")},
        })
        return _finish(src, df, got["ms"], names, lo, hi, TRADE_COLUMNS)


def load_asset_ctx(coins: str | Sequence[str], start, end, *, source=None) -> pd.DataFrame:
    """The stored oracle/mark/funding context (``activeAssetCtx``, perps only) of ``coins`` with
    ``start <= recv_time < end``, sorted by coin, recv_time, stored id. Columns: recv_time, coin, oracle_px,
    mark_px, mid_px, impact_bid_px, impact_ask_px, premium, funding, open_interest, seed, connection_id.

    ``recv_time`` is OUR receive time: the stream has no exchange time, so it includes network latency, the
    exchange's ~1 s push batching and our clock offset. Align it with ``load_bbo``/``load_trades`` on their
    ``recv_time``, not their exchange ``time``. Prices (``*_px``) are in the coin's stablecoin as for
    ``load_bbo``; ``premium`` and ``funding`` (the rate predicted for the current hour) are fractions per hour;
    ``mid_px``, the impact prices and ``premium`` are NaN when the exchange sent none.

    Rows are change-only: one is stored when any field differs from the last stored row on its connection.
    ``seed``: the starting state, the first row of its (connection_id, coin) over the connection's whole data
    (not a change; a window that starts after a connection's first row has no seed row for it). Check
    ``load_coverage(..., channel="activeAssetCtx")`` before carrying a row forward: never across a gap."""
    lo, hi = _range(start, end)
    names = _names(coins)
    with _source(source) as src:
        got = src.asset_ctx(names, lo, hi)
    df = pd.DataFrame({
        "recv_time": _times(got["recv"]), "coin": _objects(got["coin"]), **{c: _numpy(got[c]) for c in CTX_VALUES},
        "seed": got["seed"], "connection_id": _nullable_ints(got["connection_id"]),
    })
    return df.iloc[_coin_order(df["coin"])].reset_index(drop=True)[CTX_COLUMNS]


def load_funding(coins: str | Sequence[str], start, end, *, source=None) -> pd.DataFrame:
    """The settled hourly funding rates of ``coins`` with ``start <= time < end``, sorted by coin, time.
    Columns: time (the exchange's settlement time, UTC), coin, funding_rate, premium (fractions per hour).

    Exchange records, not something we observed: a settled hour is present or missing whatever the collector's
    gaps were (a missing hour was never synced or not yet published)."""
    lo, hi = _range(start, end)
    names = _names(coins)
    with _source(source) as src:
        got = src.funding(names, lo, hi)
    df = pd.DataFrame({"time": _times(got["ms"]), "coin": _objects(got["coin"]),
                       "funding_rate": _numpy(got["funding_rate"]), "premium": _numpy(got["premium"])})
    return df.iloc[_coin_order(df["coin"])].reset_index(drop=True)[FUNDING_COLUMNS]


def _spans(coins, start, end, channel: str | None, source, complement: bool) -> pd.DataFrame:
    lo, hi = _range(start, end)
    names = _names(coins)
    if channel is not None and channel not in CHANNELS:
        raise ValueError(f"channel must be one of {', '.join(CHANNELS)}, not {channel!r}")
    top = min(hi, now_ms())
    with _source(source) as src:
        found = src.intervals(names, lo, top)
    rows = [(name, ch, s, e) for name in sorted(names) for ch in ([channel] if channel else CHANNELS)
            for s, e in (gaps(found.get((name, ch), []), lo, top) if complement and top > lo
                         else found.get((name, ch), []))]
    cols = list(zip(*rows, strict=True)) or [(), (), (), ()]
    return pd.DataFrame({"coin": _objects(cols[0]), "channel": _objects(cols[1]),
                         "start": _times(np.array(cols[2], dtype="int64")),
                         "end": _times(np.array(cols[3], dtype="int64"))})


def load_coverage(coins: str | Sequence[str], start, end, *, channel: str | None = None,
                  source=None) -> pd.DataFrame:
    """When each coin was being collected inside ``[start, min(end, now))``: one row per interval (coin,
    channel, start, end), merged per coin and channel across connections and runs, sorted by coin, channel
    (bbo, trades, activeAssetCtx), start. ``channel``: one of those (default all; a spot pair never has
    activeAssetCtx coverage, so its default gaps include the whole range for that channel). A subscription
    still open counts as covered up to now."""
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
