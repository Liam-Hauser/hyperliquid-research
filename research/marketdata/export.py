"""Export one finished collection run, or any time range across runs, to portable files for someone
without our database.

    export/run_<id>/     (or export/<start>_<end>/ for a range)
      bbo.parquet       every stored best-bid/offer change of the run (+ is_snapshot flag)
      trades.parquet    every trade received on the run's connections
      coverage.csv      when each (coin, channel) was actually being collected -> gaps
      coins.csv         per coin: type, stablecoin, size decimals, row counts, 24 h volume at selection
      README.md         what the columns mean and how to read the data correctly

Prices and sizes are float64 in normal units (stored as exact 1e-8 fixed point; the float is the
nearest double). Times are epoch milliseconds, UTC. Rows are read in chunks, so memory stays flat
however large the run is. Every run involved must have ended (an active run would export a moving
target). A range ``[start, end)`` takes the rows whose ``server_time`` lies in it from every
connection of every run that overlaps it; ``coverage.csv`` is clipped to it, so the time between two
runs shows up as a gap.
"""

from __future__ import annotations

import csv
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from sqlalchemy import select, text

from research.marketdata.coins import dex_of, is_spot
from research.marketdata.coverage import RangeScope, gaps, merge_intervals, scope_range, scope_run, subscription_spans
from research.marketdata.schema import Asset, Bbo, Trade
from research.marketdata.units import SCALES, to_float

CHUNK_ROWS = 200_000
_SELECTION_LINE = re.compile(r"\]\s{3}(\S+)\s+(native|hip3)\s+\$([\d,]+)\s*$")


@dataclass(frozen=True)
class ExportSummary:
    run_ids: list[int]
    out_dir: Path
    coins: int
    bbo_rows: int
    trade_rows: int
    zip_path: Path | None = None
    unclosed_run_ids: list[int] = field(default_factory=list)   # end derived from the run's last row


def _utc(ms: int | None) -> str:
    return "" if ms is None else datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def selection_from_logs(run_id: int, log_dir: str | Path) -> dict[str, float]:
    """coin -> 24 h notional volume (USD) when ``collect --by-volume`` picked it, read from the run's
    log (the lines logged right before "run <id> started"). Empty if the log is gone or the run
    used --coins."""
    marker = f"run {run_id} started"
    for path in sorted(Path(log_dir).glob("collect_*.log"), reverse=True):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines):
            if f"{marker}:" in line:
                picked: dict[str, float] = {}
                for prior in lines[:i]:
                    m = _SELECTION_LINE.search(prior)
                    if m:
                        picked[m.group(1)] = float(m.group(3).replace(",", ""))
                    elif "selected" in prior and "perps by 24 h volume" in prior:
                        picked = {}        # a fresh selection block starts here
                return picked
    return {}


def _parquet_writer(path: Path, schema):
    import pyarrow.parquet as pq
    return pq.ParquetWriter(path, schema, compression="zstd")


def _stream(session, query, chunk_rows: int):
    result = session.execute(query.execution_options(yield_per=chunk_rows))
    while True:
        rows = result.fetchmany(chunk_rows)
        if not rows:
            return
        yield rows


def _float_column(values: list[int | None], column: str):
    """A fixed-point column as float64 in normal units; nulls stay null in the parquet file."""
    import pyarrow as pa
    return pa.array(to_float(values, SCALES[column]), from_pandas=True)


EXPORT_FILES = ("bbo.parquet", "trades.parquet", "coverage.csv", "coins.csv", "README.md")


def _refuse_live(scope: RangeScope) -> RangeScope:
    run_id = next(iter(scope.live), None)        # at most one: the latest collector run
    if run_id is not None:
        raise ValueError(f"run {run_id} is still running (its last stored row is from "
                         f"{_utc(scope.run_end[run_id])} UTC); export it after it ends")
    return scope


def _now(now_ms: int | None) -> int:
    return int(time.time() * 1000) if now_ms is None else now_ms


def export_run(session_factory, run_id: int, out_dir: str | Path, *, now_ms: int | None = None,
               **kwargs) -> ExportSummary:
    """Write the run's data to ``out_dir`` (created; existing export files are overwritten).

    ``coins`` limits the export to those coins; ``stablecoins`` maps dex prefix -> stablecoin
    ("" = native), as from ``inventory.load_stablecoins`` (unknown coins get a blank).
    If anything fails, the export's files are removed: never a half export that looks complete."""
    now = _now(now_ms)
    return _guarded(session_factory, lambda session: _refuse_live(scope_run(session, run_id, now)), None,
                    Path(out_dir), now_ms=now, **kwargs)


def export_range(session_factory, start_ms: int, end_ms: int, out_dir: str | Path, *,
                 now_ms: int | None = None, **kwargs) -> ExportSummary:
    """Write every row with ``start_ms <= server_time < end_ms`` of every run overlapping that range.

    Refused (ValueError) when ``end_ms <= start_ms``, when no connection overlaps the range, or when an
    overlapping run is still active. A run that was never closed (a crash) ends at its last stored row. ``selection_file`` (a campaign's selection CSV) supplies the 24 h
    volume at selection; without it the earliest run's log is read. Other options as `export_run`."""
    if end_ms <= start_ms:
        raise ValueError(f"the end ({_utc(end_ms)}) must be after the start ({_utc(start_ms)})")
    now = _now(now_ms)

    def scope(session) -> RangeScope:
        found = _refuse_live(scope_range(session, start_ms, end_ms, now))
        if not found.conns:
            raise ValueError(f"no collected data between {_utc(start_ms)} and {_utc(end_ms)} UTC "
                             f"(no run has a connection in that range)")
        return found
    return _guarded(session_factory, scope, (start_ms, end_ms), Path(out_dir), now_ms=now, **kwargs)


def _guarded(session_factory, scope_fn, window, out: Path, **kwargs) -> ExportSummary:
    try:
        return _export(session_factory, scope_fn, window, out, **kwargs)
    except BaseException:
        for name in EXPORT_FILES:
            try:
                (out / name).unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _selection_volumes(scope: RangeScope, selection_file, log_dir) -> dict[str, float]:
    if selection_file is not None:
        from research.marketdata.selection import read_selection
        return {r.coin: r.day_ntl_vlm for r in read_selection(selection_file) if r.day_ntl_vlm is not None}
    return selection_from_logs(next(iter(scope.runs)), log_dir)    # the earliest run


def _export(session_factory, scope_fn, window: tuple[int, int] | None, out: Path, *, now_ms: int,
            selection_file: str | Path | None = None,
            coins: list[str] | None = None, log_dir: str | Path = "logs",
            stablecoins: dict[str, str] | None = None, chunk_rows: int = CHUNK_ROWS, make_zip: bool = False,
            progress: Callable[[str], None] = lambda _msg: None) -> ExportSummary:
    import pyarrow as pa

    with session_factory() as session:
        scope = scope_fn(session)
        runs, conns = scope.runs, scope.conns
        by_coin: dict[int, list[tuple[int, str, int, int, int]]] = {}
        for span in subscription_spans(session, scope, None, now_ms, window):
            by_coin.setdefault(span[0], []).append(span)
        assets = {a.id: (a.name, a.asset_type, a.sz_decimals) for a in session.execute(
            select(Asset.id, Asset.name, Asset.asset_type, Asset.sz_decimals)
            .where(Asset.id.in_(list(by_coin) or [-1])).order_by(Asset.name))}
    out.mkdir(parents=True, exist_ok=True)
    lo_ms, hi_ms = window or (None, None)
    label = f"run {next(iter(runs))}" if window is None else f"runs {', '.join(map(str, runs))} in the range"

    if coins is not None:
        wanted = set(coins)
        missing = wanted - {a[0] for a in assets.values()}
        if missing:
            raise ValueError(f"not in {label}: {', '.join(sorted(missing))}")
        assets = {k: v for k, v in assets.items() if v[0] in wanted}
    coin_ids = list(assets)
    conn_ids = list(conns)
    name_of = {k: v[0] for k, v in assets.items()}
    in_range = (lambda col: [col >= lo_ms, col < hi_ms]) if lo_ms is not None else (lambda col: [])

    # -- coverage.csv ----------------------------------------------------------------------------
    with open(out / "coverage.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["coin", "channel", "connection_id", "start_ms", "end_ms", "start_utc", "end_utc"])
        for coin_id, (name, _kind, _szd) in assets.items():
            for _coin, channel, conn_id, begin, end in by_coin[coin_id]:
                w.writerow([name, channel, conn_id, begin, end, _utc(begin), _utc(end)])

    counts = {"bbo": {}, "trades": {}}
    bounds: dict[str, list[int]] = {}

    def _track_chunk(table: str, coin_col: list[str], times: list[int]) -> None:
        """Per-coin row counts and first/last time for one chunk (rows arrive sorted by coin)."""
        for coin, t in zip(coin_col, times):
            counts[table][coin] = counts[table].get(coin, 0) + 1
            b = bounds.get(coin)
            if b is None:
                bounds[coin] = [t, t]
            elif t < b[0]:
                b[0] = t
            elif t > b[1]:
                b[1] = t

    # -- bbo.parquet -----------------------------------------------------------------------------
    bbo_schema = pa.schema([
        ("coin", pa.string()), ("server_time", pa.int64()), ("local_recv_time", pa.int64()),
        ("connection_id", pa.int32()), ("bid_px", pa.float64()), ("bid_sz", pa.float64()),
        ("bid_n", pa.int32()), ("ask_px", pa.float64()), ("ask_sz", pa.float64()), ("ask_n", pa.int32()),
        ("is_snapshot", pa.bool_()),
    ])
    with session_factory() as session:
        # The first row of each (connection, coin) is the starting book snapshot, not a change.
        first_ids = set(session.execute(text(
            "SELECT DISTINCT ON (connection_id, coin_id) id FROM bbo "
            "WHERE connection_id = ANY(:conns) AND coin_id = ANY(:coins) "
            "ORDER BY connection_id, coin_id, server_time, id"),
            {"conns": conn_ids or [-1], "coins": coin_ids or [-1]}).scalars())
        query = (select(Bbo.id, Bbo.coin_id, Bbo.server_time, Bbo.local_recv_time, Bbo.connection_id,
                        Bbo.bid_px, Bbo.bid_sz, Bbo.bid_n, Bbo.ask_px, Bbo.ask_sz, Bbo.ask_n)
                 .where(Bbo.connection_id.in_(conn_ids or [-1]), Bbo.coin_id.in_(coin_ids or [-1]),
                        *in_range(Bbo.server_time))
                 .order_by(Bbo.coin_id, Bbo.server_time, Bbo.id))
        writer = _parquet_writer(out / "bbo.parquet", bbo_schema)
        try:
            n = 0
            for rows in _stream(session, query, chunk_rows):
                (ids, coin_ids_col, server, recv, conn, bid_px, bid_sz, bid_n, ask_px, ask_sz,
                 ask_n) = (list(c) for c in zip(*rows))
                coin_col = [name_of[c] for c in coin_ids_col]
                _track_chunk("bbo", coin_col, server)
                writer.write_table(pa.table({
                    "coin": coin_col, "server_time": server, "local_recv_time": recv, "connection_id": conn,
                    "bid_px": _float_column(bid_px, "bid_px"), "bid_sz": _float_column(bid_sz, "bid_sz"),
                    "bid_n": bid_n,
                    "ask_px": _float_column(ask_px, "ask_px"), "ask_sz": _float_column(ask_sz, "ask_sz"),
                    "ask_n": ask_n,
                    "is_snapshot": [i in first_ids for i in ids],
                }, schema=bbo_schema))
                n += len(rows)
                progress(f"bbo: {n:,} rows")
        finally:
            writer.close()

    # -- trades.parquet --------------------------------------------------------------------------
    trade_schema = pa.schema([
        ("coin", pa.string()), ("tid", pa.int64()), ("server_time", pa.int64()), ("local_recv_time", pa.int64()),
        ("connection_id", pa.int32()), ("side", pa.string()), ("px", pa.float64()), ("sz", pa.float64()),
        ("hash", pa.string()), ("buyer", pa.string()), ("seller", pa.string()),
        ("mid_at_recv", pa.float64()), ("best_bid_at_recv", pa.float64()), ("best_ask_at_recv", pa.float64()),
    ])
    with session_factory() as session:
        query = (select(Trade.coin_id, Trade.tid, Trade.server_time, Trade.local_recv_time, Trade.connection_id,
                        Trade.side, Trade.px, Trade.sz, Trade.hash, Trade.buyer, Trade.seller,
                        Trade.mid_at_recv, Trade.best_bid_at_recv, Trade.best_ask_at_recv)
                 .where(Trade.connection_id.in_(conn_ids or [-1]), Trade.coin_id.in_(coin_ids or [-1]),
                        *in_range(Trade.server_time))
                 .order_by(Trade.coin_id, Trade.server_time, Trade.tid))
        writer = _parquet_writer(out / "trades.parquet", trade_schema)
        try:
            n = 0
            for rows in _stream(session, query, chunk_rows):
                (coin_ids_col, tid, server, recv, conn, side, px, sz, hsh, buyer, seller, mid, bbid,
                 bask) = (list(c) for c in zip(*rows))
                coin_col = [name_of[c] for c in coin_ids_col]
                _track_chunk("trades", coin_col, server)
                writer.write_table(pa.table({
                    "coin": coin_col, "tid": tid, "server_time": server, "local_recv_time": recv,
                    "connection_id": conn, "side": side, "px": _float_column(px, "px"),
                    "sz": _float_column(sz, "sz"), "hash": hsh, "buyer": buyer, "seller": seller,
                    "mid_at_recv": _float_column(mid, "mid_at_recv"),
                    "best_bid_at_recv": _float_column(bbid, "best_bid_at_recv"),
                    "best_ask_at_recv": _float_column(bask, "best_ask_at_recv"),
                }, schema=trade_schema))
                n += len(rows)
                progress(f"trades: {n:,} rows")
        finally:
            writer.close()

    # -- coins.csv -------------------------------------------------------------------------------
    picked = _selection_volumes(scope, selection_file, log_dir)
    stable = stablecoins or {}
    with open(out / "coins.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["coin", "type", "stablecoin", "sz_decimals", "bbo_rows", "trade_rows", "first_utc",
                    "last_utc", "covered_minutes", "gaps", "day_volume_usd_at_selection"])
        for coin_id, (name, kind, szd) in sorted(assets.items(), key=lambda kv: (is_spot(kv[1][0]), kv[1][0].lower())):
            merged = merge_intervals((begin, end) for *_, begin, end in by_coin[coin_id])
            lo, hi = bounds.get(name, [None, None])
            w.writerow([name, {"perpetual": "native"}.get(kind, kind),
                        stable.get(name, "USDC") if is_spot(name) else stable.get(dex_of(name), ""), szd,
                        counts["bbo"].get(name, 0), counts["trades"].get(name, 0), _utc(lo), _utc(hi),
                        round(sum(e - s for s, e in merged) / 60_000, 1),
                        len(gaps(merged, *(window or (merged[0][0], merged[-1][1])))) if merged else 0,
                        "" if name not in picked else f"{picked[name]:.0f}"])

    summary = ExportSummary(list(runs), out, len(assets), sum(counts["bbo"].values()),
                            sum(counts["trades"].values()), unclosed_run_ids=[i for i in runs if i in scope.derived])
    (out / "README.md").write_text(_readme(scope, window, summary), encoding="utf-8")
    if make_zip:
        archive = Path(shutil.make_archive(str(out), "zip", root_dir=out.parent, base_dir=out.name))
        summary = ExportSummary(**{**summary.__dict__, "zip_path": archive})
    return summary


def _readme(scope: RangeScope, window: tuple[int, int] | None, s: ExportSummary) -> str:
    runs, conns = list(scope.runs.values()), scope.conns
    if window is None:
        run = runs[0]
        title = f"run {run.id}"
        run_end = scope.run_end[run.id]
        span = (f"from {_utc(run.init_time)} to {_utc(run_end)} UTC "
                f"({(run_end - run.init_time) / 3_600_000:.2f} h)")
        reconnects = max(0, len(conns) - 1)
        notes = f"Run notes: `{run.notes or ''}`"
    else:
        ids = ", ".join(str(r.id) for r in runs)
        start_ms, end_ms = window
        title = f"runs {ids}, {_utc(start_ms)} to {_utc(end_ms)} UTC"
        span = (f"from {_utc(start_ms)} to {_utc(end_ms)} UTC "
                f"({(end_ms - start_ms) / 3_600_000:.2f} h, end excluded), taken from "
                f"{len(runs)} run(s): {ids}")
        reconnects = max(0, len(conns) - len(runs))
        notes = "Run notes: " + "; ".join(f"run {r.id} `{r.notes or ''}`" for r in runs)
        if len(runs) > 1:
            notes += ("\n\nThe collector was restarted between runs: the time between one run's end and the "
                      "next run's start is a **gap** (see `coverage.csv`; `gaps` in `coins.csv` counts it).")
    for run_id in (i for i in scope.runs if i in scope.derived):
        notes += (f"\n\nRun {run_id} was not closed (the collector process ended abruptly); its end "
                  f"({_utc(scope.run_end[run_id])} UTC) is derived from its last stored row.")
    if window is not None:
        notes += ("\n\nThe range can start in the middle of a connection: such a connection has no starting-book "
                  "(`is_snapshot`) row, because its snapshot was taken before the range began.")
    return f"""# Hyperliquid market data — {title}

Collected from Hyperliquid's public websocket (`bbo` and `trades` channels) {span},
{s.coins} coins, {s.bbo_rows:,} best-bid/offer rows, {s.trade_rows:,} trades, {reconnects} reconnect(s).
{notes}

## Files

| file | what |
|---|---|
| `bbo.parquet` | every change of the best bid/offer, per coin |
| `trades.parquet` | every trade |
| `coverage.csv` | when each (coin, channel) was being collected — anything outside is a **gap**, not a quiet market |
| `coins.csv` | per coin: type (`native`, `hip3`, `spot`), stablecoin, size decimals, row counts, first/last row, minutes covered, gaps, 24 h volume when selected |

`first_utc` can be earlier than the collection start: on (re)subscribe Hyperliquid re-sends a coin's
last trades, which may be minutes or hours old on quiet coins. They are real trades, kept as received.

```python
import pandas as pd
bbo = pd.read_parquet("bbo.parquet")          # or polars.read_parquet / duckdb: SELECT * FROM 'bbo.parquet'
trades = pd.read_parquet("trades.parquet")
```

## Columns

All times are **epoch milliseconds, UTC**. `server_time` is Hyperliquid's block time; `local_recv_time`
is the collecting laptop's clock at receipt (it may be off by ~1 s; use `server_time` for analysis).
Prices and sizes are in normal units (stored exactly at 1e-8; here as the nearest float64).

**bbo**: `coin, server_time, local_recv_time, connection_id, bid_px, bid_sz, bid_n, ask_px, ask_sz, ask_n,
is_snapshot`. `*_n` is the number of orders at the level. A side is empty (NaN) when that side of the book
was empty.

**trades**: `coin, tid, server_time, local_recv_time, connection_id, side, px, sz, hash, buyer, seller,
mid_at_recv, best_bid_at_recv, best_ask_at_recv`. `side` is the aggressor: `B` = buyer took the ask,
`A` = seller hit the bid. `buyer`/`seller` are the public wallet addresses.

## Read it correctly

- **BBO rows are changes only.** A row is stored only when the best bid/offer changed; to get the book at
  any time, carry the last row forward per coin (several rows can share a `server_time`; keep the last):
  `bbo.drop_duplicates(["coin", "server_time"], keep="last")`, then forward-fill per coin.
- **`is_snapshot` rows are starting states, not changes.** On every (re)connect the collector records the
  current book once; drop these when counting changes or measuring update rates.
- **Gaps:** use `coverage.csv`. Between a disconnect and the reconnect nothing was received; carrying the
  BBO forward across such a gap is wrong.
- **`*_at_recv` on trades** is the collector's latest BBO when the trade arrived. It can already reflect the
  trade's own effect (post-trade mid), and it is empty for the trades Hyperliquid replays on (re)subscribe
  (those can also predate the connection). For pre-trade mids, look up the last `bbo` row with
  `server_time < trade.server_time` instead.
- **Stablecoins:** prices are in each coin's settlement stablecoin (see `coins.csv`; almost all are USDC).
  Coins of type `spot` (e.g. `@230`) are stablecoin/USDC pairs collected to convert non-USDC prices.
"""
