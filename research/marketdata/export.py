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
from sqlalchemy.exc import DBAPIError

from research.marketdata.inventory import merge_intervals
from research.marketdata.schema import Asset, Bbo, Connection, ConnectionSubscription, Run, Trade
from research.marketdata.stablecoins import is_spot
from research.marketdata.tracker import last_activity
from research.marketdata.units import PX_SCALE, SZ_SCALE

CHUNK_ROWS = 200_000
ACTIVE_WINDOW_MS = 5 * 60_000     # a collector run with a row this recent is still running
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


def _scaled(values: list[int | None], scale: int):
    """Fixed-point ints -> float64 in normal units, vectorised (nulls stay null).

    Split into whole and fractional parts first: a large size (e.g. 97,248,586 units =
    9.7e15 at 1e-8, above 2**53) does not convert to float exactly, but both parts do, so the
    result is the float nearest the true value (and pyarrow's safe cast never refuses it)."""
    import pyarrow as pa
    import pyarrow.compute as pc
    ints = pa.array(values, pa.int64())
    whole = pc.divide(ints, scale)                      # integer division: values are >= 0
    frac = pc.subtract(ints, pc.multiply(whole, scale))
    return pc.add(whole.cast(pa.float64()), pc.divide(frac.cast(pa.float64()), float(scale)))


EXPORT_FILES = ("bbo.parquet", "trades.parquet", "coverage.csv", "coins.csv", "README.md")


@dataclass(frozen=True)
class _Scope:
    """What one export covers: runs, their connections, optional ``[start_ms, end_ms)`` bounds."""
    runs: dict[int, Run]
    conns: dict[int, Connection]
    start_ms: int | None            # None: the whole run, unclipped (a run export)
    end_ms: int | None
    label: str                      # "run 7" / "runs 7, 9 in the range", for messages
    selection_run_id: int           # the run whose log holds the volume-at-selection block
    run_end: dict[int, int]         # effective end of each run (derived when it was never closed)
    conn_end: dict[int, int]        # effective end of each connection
    derived: dict[int, int]         # run id -> derived end, for the runs that were never closed


def _derive_ends(session, runs: list[Run], now_ms: int) -> tuple[dict[int, int], dict[int, int]]:
    """For runs never closed (a crash): run id -> derived end and connection id -> end, from the last stored
    row (as `CollectionTracker.close_stale` would set them). Refuses the latest collector run when its last
    row is recent: that one is genuinely running."""
    unclosed = [r for r in runs if r.ended_time is None]
    if not unclosed:
        return {}, {}
    latest = session.scalar(
        select(Run.id).where(Run.kind == "collector").order_by(Run.init_time.desc(), Run.id.desc()).limit(1))
    conns = list(session.scalars(select(Connection).where(Connection.run_id.in_([r.id for r in unclosed]))))
    try:
        seen = last_activity(session, [c for c in conns if c.ended_time is None], now_ms)
    except DBAPIError as exc:
        raise ValueError(f"could not find the last stored row of the unclosed run(s) "
                         f"{', '.join(str(r.id) for r in unclosed)} ({getattr(exc, 'orig', exc)}); start "
                         f"`collect` once to close them, then export again") from None
    conn_end = {c.id: (c.ended_time if c.ended_time is not None else seen[c.id]) for c in conns}
    run_end: dict[int, int] = {}
    for run in unclosed:
        run_end[run.id] = max([run.init_time, *(conn_end[c.id] for c in conns if c.run_id == run.id)])
        if run.id == latest and run_end[run.id] > now_ms - ACTIVE_WINDOW_MS:
            raise ValueError(f"run {run.id} is still running (its last stored row is from "
                             f"{_utc(run_end[run.id])} UTC); export it after it ends")
    return run_end, conn_end


def _effective_ends(runs: dict[int, Run], conns: dict[int, Connection], d_run: dict[int, int],
                    d_conn: dict[int, int]) -> tuple[dict[int, int], dict[int, int]]:
    run_end = {i: (r.ended_time if r.ended_time is not None else d_run[i]) for i, r in runs.items()}
    conn_end = {i: (c.ended_time if c.ended_time is not None else d_conn.get(i, run_end[c.run_id]))
                for i, c in conns.items()}
    return run_end, conn_end


def export_run(session_factory, run_id: int, out_dir: str | Path, *, now_ms: int | None = None,
               **kwargs) -> ExportSummary:
    """Write the run's data to ``out_dir`` (created; existing export files are overwritten).

    ``coins`` limits the export to those coins; ``stablecoins`` maps dex prefix -> stablecoin
    ("" = native), as from ``inventory.load_stablecoins`` (unknown coins get a blank).
    If anything fails, the export's files are removed: never a half export that looks complete."""
    def scope(session) -> _Scope:
        run = session.get(Run, run_id)
        if run is None:
            raise ValueError(f"run {run_id} does not exist")
        d_run, d_conn = _derive_ends(session, [run], _now(now_ms))
        conns = {c.id: c for c in session.scalars(select(Connection).where(Connection.run_id == run_id))}
        run_end, conn_end = _effective_ends({run.id: run}, conns, d_run, d_conn)
        return _Scope({run.id: run}, conns, None, None, f"run {run_id}", run_id, run_end, conn_end, d_run)
    return _guarded(session_factory, scope, Path(out_dir), **kwargs)


def _now(now_ms: int | None) -> int:
    return int(time.time() * 1000) if now_ms is None else now_ms


def export_range(session_factory, start_ms: int, end_ms: int, out_dir: str | Path, *,
                 now_ms: int | None = None, **kwargs) -> ExportSummary:
    """Write every row with ``start_ms <= server_time < end_ms`` of every run overlapping that range.

    Refused (ValueError) when ``end_ms <= start_ms``, when no connection overlaps the range, or when an
    overlapping run is still active. A run that was never closed (a crash) ends at its last stored row. ``selection_file`` (a campaign's selection CSV) supplies the 24 h
    volume at selection; without it the earliest run's log is read. Other options as `export_run`."""
    if end_ms <= start_ms:
        raise ValueError(f"the end ({_utc(end_ms)}) must be after the start ({_utc(start_ms)})")

    def scope(session) -> _Scope:
        candidates = list(session.scalars(select(Run).where(Run.init_time < end_ms).order_by(Run.init_time, Run.id)))
        d_run, d_conn = _derive_ends(session, [r for r in candidates if r.ended_time is None], _now(now_ms))
        runs = {r.id: r for r in candidates
                if (r.ended_time if r.ended_time is not None else d_run[r.id]) > start_ms}
        all_conns = {c.id: c for c in session.scalars(
            select(Connection).where(Connection.run_id.in_(list(runs) or [-1])).order_by(Connection.id))}
        run_end, conn_end = _effective_ends(runs, all_conns, d_run, d_conn)
        conns = {i: c for i, c in all_conns.items() if c.init_time < end_ms and conn_end[i] > start_ms}
        if not conns:
            raise ValueError(f"no collected data between {_utc(start_ms)} and {_utc(end_ms)} UTC "
                             f"(no run has a connection in that range)")
        used = {c.run_id for c in conns.values()}
        runs = {i: r for i, r in runs.items() if i in used}       # still ordered by start time
        return _Scope(runs, conns, start_ms, end_ms, f"runs {', '.join(map(str, runs))} in the range",
                      next(iter(runs)), run_end, conn_end, {i: d_run[i] for i in runs if i in d_run})
    return _guarded(session_factory, scope, Path(out_dir), **kwargs)


def _guarded(session_factory, scope_fn, out: Path, **kwargs) -> ExportSummary:
    try:
        return _export(session_factory, scope_fn, out, **kwargs)
    except BaseException:
        for name in EXPORT_FILES:
            try:
                (out / name).unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _gaps(merged: list[tuple[int, int]], lo_ms: int | None, hi_ms: int | None) -> int:
    """Interruptions in a coin's collection: holes between intervals, plus (for a range) an uncovered
    stretch at its start or end."""
    gaps = max(0, len(merged) - 1)
    if lo_ms is not None and merged:
        gaps += (merged[0][0] > lo_ms) + (merged[-1][1] < hi_ms)
    return gaps


def _selection_volumes(scope: _Scope, selection_file, log_dir) -> dict[str, float]:
    if selection_file is not None:
        from research.marketdata.selection import read_selection
        return {r.coin: r.day_ntl_vlm for r in read_selection(selection_file) if r.day_ntl_vlm is not None}
    return selection_from_logs(scope.selection_run_id, log_dir)


def _export(session_factory, scope_fn, out: Path, *, selection_file: str | Path | None = None,
            coins: list[str] | None = None, log_dir: str | Path = "logs",
            stablecoins: dict[str, str] | None = None, chunk_rows: int = CHUNK_ROWS, make_zip: bool = False,
            progress: Callable[[str], None] = lambda _msg: None) -> ExportSummary:
    import pyarrow as pa

    with session_factory() as session:
        scope = scope_fn(session)
        runs, conns, lo_ms, hi_ms = scope.runs, scope.conns, scope.start_ms, scope.end_ms
        subs = session.execute(
            select(Asset.id, Asset.name, Asset.asset_type, Asset.sz_decimals, ConnectionSubscription.channel,
                   ConnectionSubscription.connection_id, ConnectionSubscription.subscribed_at,
                   ConnectionSubscription.unsubscribed_at)
            .join(Asset, Asset.id == ConnectionSubscription.coin_id)
            .where(ConnectionSubscription.connection_id.in_(list(conns) or [-1]))
            .order_by(Asset.name, ConnectionSubscription.subscribed_at)
        ).all()
    out.mkdir(parents=True, exist_ok=True)

    def collecting(s) -> tuple[int, int] | None:
        """The subscription's collecting interval, clipped to the range; None if outside it."""
        conn = conns[s.connection_id]
        begin = s.subscribed_at
        end = s.unsubscribed_at if s.unsubscribed_at is not None else scope.conn_end[conn.id]
        if lo_ms is not None:
            begin, end = max(begin, lo_ms), min(end, hi_ms)
            if end <= begin:
                return None
        return begin, end

    kept = [(s, iv) for s in subs if (iv := collecting(s)) is not None]
    assets = {s.id: (s.name, s.asset_type, s.sz_decimals) for s, _ in kept}
    if coins is not None:
        wanted = set(coins)
        missing = wanted - {a[0] for a in assets.values()}
        if missing:
            raise ValueError(f"not in {scope.label}: {', '.join(sorted(missing))}")
        assets = {k: v for k, v in assets.items() if v[0] in wanted}
    coin_ids = list(assets)
    conn_ids = list(conns)
    name_of = {k: v[0] for k, v in assets.items()}
    in_range = (lambda col: [col >= lo_ms, col < hi_ms]) if lo_ms is not None else (lambda col: [])

    # -- coverage.csv ----------------------------------------------------------------------------
    intervals: dict[str, list[tuple[int, int]]] = {}
    with open(out / "coverage.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["coin", "channel", "connection_id", "start_ms", "end_ms", "start_utc", "end_utc"])
        for s, (begin, end) in kept:
            if s.id not in assets:
                continue
            w.writerow([s.name, s.channel, s.connection_id, begin, end, _utc(begin), _utc(end)])
            intervals.setdefault(s.name, []).append((begin, end))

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
                    "bid_px": _scaled(bid_px, PX_SCALE), "bid_sz": _scaled(bid_sz, SZ_SCALE), "bid_n": bid_n,
                    "ask_px": _scaled(ask_px, PX_SCALE), "ask_sz": _scaled(ask_sz, SZ_SCALE), "ask_n": ask_n,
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
                    "connection_id": conn, "side": side, "px": _scaled(px, PX_SCALE),
                    "sz": _scaled(sz, SZ_SCALE), "hash": hsh, "buyer": buyer, "seller": seller,
                    "mid_at_recv": _scaled(mid, PX_SCALE), "best_bid_at_recv": _scaled(bbid, PX_SCALE),
                    "best_ask_at_recv": _scaled(bask, PX_SCALE),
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
            merged = merge_intervals(intervals.get(name, []))
            lo, hi = bounds.get(name, [None, None])
            dex = name.split(":", 1)[0] if ":" in name else ""
            w.writerow([name, {"perpetual": "native"}.get(kind, kind),
                        stable.get(name, "USDC") if is_spot(name) else stable.get(dex, ""), szd,
                        counts["bbo"].get(name, 0), counts["trades"].get(name, 0), _utc(lo), _utc(hi),
                        round(sum(e - s for s, e in merged) / 60_000, 1), _gaps(merged, lo_ms, hi_ms),
                        "" if name not in picked else f"{picked[name]:.0f}"])

    summary = ExportSummary(list(runs), out, len(assets), sum(counts["bbo"].values()),
                            sum(counts["trades"].values()), unclosed_run_ids=list(scope.derived))
    (out / "README.md").write_text(_readme(scope, summary), encoding="utf-8")
    if make_zip:
        archive = Path(shutil.make_archive(str(out), "zip", root_dir=out.parent, base_dir=out.name))
        summary = ExportSummary(**{**summary.__dict__, "zip_path": archive})
    return summary


def _readme(scope: _Scope, s: ExportSummary) -> str:
    runs, conns = list(scope.runs.values()), scope.conns
    if scope.start_ms is None:
        run = runs[0]
        title = f"run {run.id}"
        run_end = scope.run_end[run.id]
        span = (f"from {_utc(run.init_time)} to {_utc(run_end)} UTC "
                f"({(run_end - run.init_time) / 3_600_000:.2f} h)")
        reconnects = max(0, len(conns) - 1)
        notes = f"Run notes: `{run.notes or ''}`"
    else:
        ids = ", ".join(str(r.id) for r in runs)
        title = f"runs {ids}, {_utc(scope.start_ms)} to {_utc(scope.end_ms)} UTC"
        span = (f"from {_utc(scope.start_ms)} to {_utc(scope.end_ms)} UTC "
                f"({(scope.end_ms - scope.start_ms) / 3_600_000:.2f} h, end excluded), taken from "
                f"{len(runs)} run(s): {ids}")
        reconnects = max(0, len(conns) - len(runs))
        notes = "Run notes: " + "; ".join(f"run {r.id} `{r.notes or ''}`" for r in runs)
        if len(runs) > 1:
            notes += ("\n\nThe collector was restarted between runs: the time between one run's end and the "
                      "next run's start is a **gap** (see `coverage.csv`; `gaps` in `coins.csv` counts it).")
    for run_id, end in scope.derived.items():
        notes += (f"\n\nRun {run_id} was not closed (the collector process ended abruptly); its end "
                  f"({_utc(end)} UTC) is derived from its last stored row.")
    if scope.start_ms is not None:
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
