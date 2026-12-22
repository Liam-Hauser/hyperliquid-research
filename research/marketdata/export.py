"""Export one collection run, or any time range across runs, to portable files for someone without our
database.

    export/run_<id>/     (or export/<start>_<end>/ for a range)
      bbo.parquet       every stored best-bid/offer change of the run (+ is_snapshot flag)
      trades.parquet    every trade received on the run's connections (+ replay flag)
      asset_ctx.parquet every oracle/mark/funding context change of the run, on our receive time (+ is_snapshot flag)
      funding.parquet   the settled hourly funding rates inside the run's (or range's) time span
      coverage.csv      when each (coin, channel) was actually being collected -> gaps
      coins.csv         per coin: type, stablecoin, size decimals, row counts, 24 h volume at selection
      README.md         what the columns mean and how to read the data correctly

Prices and sizes are float64 in normal units (stored as exact 1e-8 fixed point; the float is the
nearest double). Times are epoch milliseconds, UTC. Rows are read in chunks, so memory stays flat
however large the run is. A run that is still collecting is exported as a snapshot: only rows with
``server_time`` before a fixed cutoff (``LIVE_RUN_LAG_MS`` before its newest stored row, see
`_live_run_cutoff`), so the rows it keeps writing during the export do not make a moving target.
Everything is read from one snapshot of the database, so the files agree whatever a collector writes meanwhile.
A range ``[start, end)`` takes the rows whose ``server_time`` lies in it from every
connection (also the trades in it that a later connection replayed);
``coverage.csv`` is clipped to it, so the time between two runs shows up as a gap. The one addition: each
stablecoin/USDC pair also brings its last bbo row before the start and its coverage from there (see
``_quotes_in_force``), so ``usdc_rate`` reads the same as from the database.
``research.marketdata.data`` reads these folders back (``source=<folder>``).
"""

from __future__ import annotations

import csv
import logging
import re
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import and_, or_, select, text

from research import db
from research.cli_types import csv_list, utc_time
from research.data.hl_market_client import default_client
from research.marketdata.coins import is_spot, kind_of
from research.marketdata.coverage import ACTIVE_WINDOW_MS, RangeScope, gaps, merge_intervals, scope_range, scope_run, subscription_spans
from research.marketdata.data import ARROW_TYPES, CHUNK_ROWS, CLOCK_SLACK_MS, column_chunks, database_replay, first_row_ids
from research.marketdata.parsers import CTX_VALUES
from research.marketdata.schema import Asset, AssetCtx, Bbo, Connection, FundingRate, Trade
from research.marketdata.selection import LOG_DIR, read_selection
from research.marketdata.stablecoins import StableMap, load_stablecoins
from research.marketdata.units import SCALES
from research.timeutil import format_utc, now_ms, parse_time

logger = logging.getLogger(__name__)

# the run-notes entry naming the run's own selection file (collect_cli._keep_volumes)
_VOLUMES_NOTE = re.compile(r"\bvolumes=(selection_\S+\.csv)")


@dataclass(frozen=True)
class ExportSummary:
    run_ids: list[int]
    out_dir: Path
    coins: int
    bbo_rows: int
    trade_rows: int
    ctx_rows: int = 0
    funding_rows: int = 0
    zip_path: Path | None = None
    unclosed_run_ids: list[int] = field(default_factory=list)   # end derived from the run's last row
    cutoff_ms: int | None = None    # a snapshot: rows end before this time, because run
    live_run_id: int | None = None  # this run was still collecting


def _utc(ms: int | None) -> str:
    return "" if ms is None else format_utc(ms, "%Y-%m-%d %H:%M:%S.%f")[:-3]


@dataclass(frozen=True)
class _Table:
    name: str                    # the file stem
    model: Any                   # the ORM class
    columns: tuple[str, ...]     # written after ``coin``, in file order
    flag: str | None             # the computed bool column, written last
    order: tuple[str, ...]       # row order, coin first
    extra: tuple[str, ...] = ()  # read but not written
    time: str = "server_time"    # the column the export range and the cutoff of a live run cut by


_TABLES = (
    _Table("bbo", Bbo, ("server_time", "local_recv_time", "connection_id", "bid_px", "bid_sz", "bid_n", "ask_px",
                        "ask_sz", "ask_n"), "is_snapshot", ("coin_id", "server_time", "id"), extra=("id",)),
    _Table("trades", Trade, ("tid", "server_time", "local_recv_time", "connection_id", "side", "px", "sz", "hash",
                             "buyer", "seller", "mid_at_recv", "best_bid_at_recv", "best_ask_at_recv"),
           "replay", ("coin_id", "server_time", "tid")),
    # no exchange time on the ctx stream: it is windowed on our receive time
    _Table("asset_ctx", AssetCtx, ("local_recv_time", "connection_id", *CTX_VALUES),
           "is_snapshot", ("coin_id", "local_recv_time", "id"), extra=("id",), time="local_recv_time"),
    # an exchange record, tied to no connection: cut by the span of the run or range, not by its connections
    _Table("funding", FundingRate, ("server_time", "funding_rate", "premium"), None, ("coin_id", "server_time")),
)


def _schema(table: _Table) -> pa.Schema:
    return pa.schema([("coin", pa.string()),
                      *((c, pa.float64() if c in SCALES else ARROW_TYPES[c]) for c in table.columns),
                      *([(table.flag, pa.bool_())] if table.flag else [])])


EXPORT_FILES = ("bbo.parquet", "trades.parquet", "asset_ctx.parquet", "funding.parquet", "coverage.csv", "coins.csv",
                "README.md")


# One thread receives and one writer commits in receive order, in batches at most ~2 s old, so once a row is stored
# every row received well before it is stored too. The newest row's time is mostly our clock (local_recv_time) while
# the cutoff filters on server_time: the margin also assumes our clock is within seconds of the exchange's (w32tm).
LIVE_RUN_LAG_MS = 60_000


def _live_run_cutoff(scope: RangeScope, window: tuple[int, int] | None) -> int | None:
    """The ``server_time`` the export must stop before because a run in scope is still collecting: its newest
    stored row minus ``LIVE_RUN_LAG_MS`` (not the wall clock, so a writer backlog moves the cutoff back instead of
    leaving holes). None when no run is collecting or the range ends before the cutoff anyway. ValueError when
    nothing of the run or range is complete yet."""
    run_id = next(iter(scope.live), None)        # at most one: the latest collector run
    if run_id is None:
        return None
    cutoff_ms = scope.run_end[run_id] - LIVE_RUN_LAG_MS
    start_ms = scope.runs[run_id].init_time if window is None else window[0]
    if cutoff_ms <= start_ms:
        raise ValueError(f"run {run_id} is still collecting and its rows are complete up to {_utc(cutoff_ms)} UTC, "
                         f"before the {'run' if window is None else 'range'} starts; export again in a minute")
    return cutoff_ms if window is None or cutoff_ms < window[1] else None


def _is_seed(seed_ids: np.ndarray, chunk: dict[str, pa.Array]) -> np.ndarray:
    return np.isin(chunk["id"].to_numpy(), seed_ids)


def export_run(session_factory, run_id: int, out_dir: str | Path, **kwargs) -> ExportSummary:
    """Write the run's data to ``out_dir`` (created; existing export files are overwritten). A run still
    collecting gives a snapshot up to `_live_run_cutoff` (``ExportSummary.cutoff_ms``).

    ``coins`` limits the export to those coins; ``stablecoins`` (``stablecoins.load_stablecoins``) fills
    coins.csv's stablecoin column (blank without it); ``selection_file`` (a campaign's selection CSV)
    supplies the 24 h volume at selection, else the run's own copy in ``LOG_DIR``.
    If anything fails, the export's files are removed: never a half export that looks complete."""
    now = now_ms()
    return _guarded(session_factory, lambda session: scope_run(session, run_id, now), None, Path(out_dir),
                    now_ms=now, **kwargs)


def export_range(session_factory, start_ms: int, end_ms: int, out_dir: str | Path,
                 **kwargs) -> ExportSummary:
    """Write every row with ``start_ms <= server_time < end_ms`` of the coins collected in that range.

    Refused (ValueError) when ``end_ms <= start_ms``, when no connection overlaps the range, or when the range
    starts after the cutoff of a run still collecting (the end is clipped to that cutoff, for every
    run in the range). A run that was never closed (a crash) ends at its last stored row.
    Without ``selection_file`` the earliest run's copy supplies the 24 h volumes. Other options as `export_run`."""
    if end_ms <= start_ms:
        raise ValueError(f"the end ({_utc(end_ms)}) must be after the start ({_utc(start_ms)})")
    now = now_ms()

    def scope(session) -> RangeScope:
        found = scope_range(session, start_ms, end_ms, now)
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


def _selection_volumes(scope: RangeScope, selection_file) -> dict[str, float]:
    """coin -> 24 h notional volume (USD) when it was picked, from ``selection_file``, else from the earliest
    run's own copy in ``LOG_DIR``. Without a readable copy the column stays blank: it is only a note on the data."""
    if selection_file is not None:
        rows = read_selection(selection_file)
    else:
        note = _VOLUMES_NOTE.search(next(iter(scope.runs.values())).notes or "")
        if note is None:
            return {}
        try:
            rows = read_selection(LOG_DIR / note.group(1))
        except ValueError as exc:
            logger.warning("no volumes at selection in coins.csv: %s", exc)
            return {}
    return {r.coin: r.day_ntl_vlm for r in rows if r.day_ntl_vlm is not None}


def _quotes_in_force(session, pair_ids: list[int], lo_ms: int, now_ms: int) -> tuple[list[int], list[tuple]]:
    """What ``data.load_bbo`` needs of each stablecoin/USDC pair (they price the non-USDC coins) to
    know its ``usdc_rate`` from the first row of a range: the id of the pair's last bbo row before ``lo_ms`` and
    the pair's coverage spans from that row to ``lo_ms``. Only when the pair was covered without a gap from
    that row to ``lo_ms``: otherwise the rate is unknown there (the database reads NaN too) and the pair's
    first row inside the range is the first to count."""
    ids: list[int] = []
    spans: list[tuple] = []
    for pair_id in pair_ids:
        last = session.execute(select(Bbo.id, Bbo.server_time, Bbo.local_recv_time)
                               .where(Bbo.coin_id == pair_id, Bbo.server_time < lo_ms)
                               .order_by(Bbo.server_time.desc(), Bbo.id.desc()).limit(1)).first()
        if last is None:
            continue
        # as in data._with_usdc_rate: it was in force at ``lo_ms`` if the coverage it was received in goes on past that
        row_id, at, received = last
        received = max(received, at)
        past = max(lo_ms, received) + 1
        found = [s for s in subscription_spans(session, scope_range(session, at, past, now_ms), [pair_id], now_ms,
                                               (at, past)) if s[1] == "bbo"]
        covered = merge_intervals((s[3], s[4]) for s in found)
        if any(start <= received and end > lo_ms for start, end in covered):
            ids.append(row_id)
            spans.extend((*s[:3], s[3], min(s[4], lo_ms)) for s in found if s[3] < lo_ms)
    return ids, spans


def _partly_compressed_days(session_factory) -> set[str]:
    """The compressed chunks that got rows afterwards (status bit 8), each with the version of its catalog row, so that
    one compressed and then given another late row counts as changed. Once TimescaleDB's daily job has compressed those
    rows too, a query in an older snapshot no longer finds them: it is planned from the newest catalog, which says that
    the uncompressed part is empty. A lock does not stop the job (seen on 2.21.4 and 2.32.3)."""
    with session_factory() as session:
        return set(session.scalars(text(
            "SELECT id || ' ' || xmin FROM _timescaledb_catalog.chunk WHERE status & 8 <> 0")))


def _export(session_factory, scope_fn, window: tuple[int, int] | None, out: Path, *, now_ms: int,
            selection_file: str | Path | None = None,
            coins: list[str] | None = None,
            stablecoins: StableMap | None = None, make_zip: bool = False,
            progress: Callable[[str], None] = lambda _msg: None) -> ExportSummary:
    partial_before = _partly_compressed_days(session_factory)
    with session_factory() as session:
        # One snapshot of the database for everything read below: whatever a collector writes meanwhile, also one
        # that stalled so long that its run counts as crashed, the files and the coverage agree.
        session.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
        scope = scope_fn(session)
        runs, conns = scope.runs, scope.conns
        cutoff_ms = _live_run_cutoff(scope, window)
        if cutoff_ms is not None and window is not None:
            window = (window[0], cutoff_ms)
        clip = window if window is not None or cutoff_ms is None else (next(iter(runs.values())).init_time, cutoff_ms)
        by_coin: dict[int, list[tuple[int, str, int, int, int]]] = {}
        for span in subscription_spans(session, scope, None, now_ms, clip):
            by_coin.setdefault(span[0], []).append(span)
        assets = {a.id: (a.name, a.sz_decimals) for a in session.execute(
            select(Asset.id, Asset.name, Asset.sz_decimals)
            .where(Asset.id.in_(list(by_coin) or [-1])).order_by(Asset.name))}
        out.mkdir(parents=True, exist_ok=True)
        lo_ms, hi_ms = window or (None, cutoff_ms)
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
        # A range takes every row in it, whatever its connection: one that started after the range can have replayed
        # trades from inside it, and its starting book can carry a slightly earlier exchange time.
        seeding_conn_ids = conn_ids if window is None else [*conn_ids, *session.scalars(
            select(Connection.id).where(Connection.init_time >= window[1], Connection.id.not_in(conn_ids),
                                        Connection.init_time < window[1] + CLOCK_SLACK_MS))]

        def in_range(col, lo, hi) -> list:
            return [*([col >= lo] if lo is not None else []), *([col < hi] if hi is not None else [])]
        first_run = next(iter(runs.values()))
        funding_span = clip or (first_run.init_time, scope.run_end[first_run.id])
        quote_ids: list[int] = []
        quote_spans: list[tuple] = []
        if lo_ms is not None:
            pairs = set(stablecoins.pair_of.values()) if stablecoins is not None else set()
            quote_ids, quote_spans = _quotes_in_force(
                session, [i for i, (name, _szd) in assets.items() if name in pairs], lo_ms, now_ms)

        # -- coverage.csv ----------------------------------------------------------------------------
        with open(out / "coverage.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["coin", "channel", "connection_id", "start_ms", "end_ms", "start_utc", "end_utc"])
            for coin_id, (name, _szd) in assets.items():
                spans = [*(s for s in quote_spans if s[0] == coin_id), *by_coin[coin_id]]
                for _coin, channel, conn_id, begin, end in spans:
                    w.writerow([name, channel, conn_id, begin, end, _utc(begin), _utc(end)])

        counts: dict[str, dict[str, int]] = {t.name: {} for t in _TABLES}
        bounds: dict[str, list[int]] = {}
        ids = np.array(sorted(name_of), dtype="int64")
        names = pa.array([name_of[i] for i in ids.tolist()], pa.string())
        for table in _TABLES:
            read = ["coin_id", *table.extra, *table.columns]
            model = table.model
            observed = "connection_id" in table.columns         # received by the collector, so it has gaps
            if observed:
                wanted_rows = and_(model.coin_id.in_(coin_ids or [-1]),
                                   *in_range(getattr(model, table.time), lo_ms, hi_ms))
                if window is None:
                    wanted_rows = and_(wanted_rows, model.connection_id.in_(conn_ids or [-1]))
            else:
                wanted_rows = and_(model.coin_id.in_(coin_ids or [-1]),
                                   *in_range(getattr(model, table.time), *funding_span))
            if table.flag == "is_snapshot":     # the first row of each (connection, coin) is its starting state
                seed_ids = first_row_ids(session, table.name, seeding_conn_ids, coin_ids, hi_ms)
                seeds = np.fromiter(seed_ids, "int64", len(seed_ids))
                flag = partial(_is_seed, seeds)
            elif table.flag == "replay":
                flag = partial(database_replay, session)
            if table.name == "bbo" and quote_ids:      # rows before the range, whatever their connection
                wanted_rows = or_(wanted_rows, Bbo.id.in_(quote_ids))
            query = (select(*(getattr(model, c) for c in read)).where(wanted_rows)
                     .order_by(*(getattr(model, c) for c in table.order)))
            schema = _schema(table)
            writer = pq.ParquetWriter(out / f"{table.name}.parquet", schema, compression="zstd")
            try:
                n = 0
                for chunk in column_chunks(session, query, read, CHUNK_ROWS):
                    coin_id = chunk["coin_id"].to_numpy()
                    at = chunk[table.time].to_numpy()
                    # sorted by coin, then time: each coin is one run of rows, first and last time at its ends
                    present, start, count = np.unique(coin_id, return_index=True, return_counts=True)
                    for cid, i, k in zip(present.tolist(), start.tolist(), count.tolist(), strict=True):
                        name = name_of[cid]
                        counts[table.name][name] = counts[table.name].get(name, 0) + k
                        if observed:
                            seen = bounds.setdefault(name, [int(at[i]), int(at[i + k - 1])])
                            seen[0], seen[1] = min(seen[0], int(at[i])), max(seen[1], int(at[i + k - 1]))
                    writer.write_table(pa.table({
                        "coin": names.take(np.searchsorted(ids, coin_id)),
                        **{c: chunk[c] for c in table.columns},
                        **({table.flag: pa.array(flag(chunk))} if table.flag else {}),
                    }, schema=schema))
                    n += len(coin_id)
                    progress(f"{table.name}: {n:,} rows")
            finally:
                writer.close()
    if not partial_before <= _partly_compressed_days(session_factory):
        raise ValueError("TimescaleDB compressed late rows while they were being exported, so some can be missing from "
                         f"{out}. The job runs once a day and takes minutes: run the same export again")

    # -- coins.csv -------------------------------------------------------------------------------
    picked = _selection_volumes(scope, selection_file)
    with open(out / "coins.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["coin", "type", "stablecoin", "sz_decimals", "bbo_rows", "trade_rows", "ctx_rows",
                    "funding_rows", "first_utc", "last_utc", "covered_minutes", "gaps", "day_volume_usd_at_selection"])
        for coin_id, (name, szd) in sorted(assets.items(), key=lambda kv: (is_spot(kv[1][0]), kv[1][0].lower())):
            merged = merge_intervals((begin, end) for *_, begin, end in by_coin[coin_id])
            lo, hi = bounds.get(name, [None, None])
            w.writerow([name, kind_of(name),
                        _stablecoin_cell(name, stablecoins), szd,
                        counts["bbo"].get(name, 0), counts["trades"].get(name, 0), counts["asset_ctx"].get(name, 0),
                        counts["funding"].get(name, 0), _utc(lo), _utc(hi),
                        round(sum(e - s for s, e in merged) / 60_000, 1),
                        len(gaps(merged, *(window or (merged[0][0], merged[-1][1])))) if merged else 0,
                        "" if name not in picked else f"{picked[name]:.0f}"])

    summary = ExportSummary(list(runs), out, len(assets), sum(counts["bbo"].values()),
                            sum(counts["trades"].values()), sum(counts["asset_ctx"].values()),
                            sum(counts["funding"].values()), unclosed_run_ids=[i for i in runs if i in scope.derived],
                            cutoff_ms=cutoff_ms, live_run_id=None if cutoff_ms is None else next(iter(scope.live)))
    (out / "README.md").write_text(_readme(scope, window, summary), encoding="utf-8")
    if make_zip:
        archive = Path(shutil.make_archive(str(out), "zip", root_dir=out.parent, base_dir=out.name))
        summary = replace(summary, zip_path=archive)
    return summary


def add_export_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "export", help="write one run, or a time range across runs, to Parquet/CSV files with a README (to share "
                       "the data); a run still collecting gives a snapshot up to about a minute ago")
    p.add_argument("--run", type=int, default=None, help="run id (see the data overview or the run's log)")
    p.add_argument("--start", type=utc_time, default=None, metavar="YYYY-MM-DDTHH:MM",
                   help="with --end instead of --run: first moment to export (UTC unless it has an offset)")
    p.add_argument("--end", type=utc_time, default=None, metavar="YYYY-MM-DDTHH:MM",
                   help="end of the range, excluded; rows come from every run overlapping [start, end)")
    p.add_argument("--selection-file", type=Path, default=None, metavar="PATH",
                   help="the campaign's selection file: its volumes fill day_volume_usd_at_selection "
                        "(default: the copy the earliest run left in logs/)")
    p.add_argument("--out", default=None, help="output folder (default: export/run_<id>, or "
                                               "export/<start>_<end> for a range)")
    p.add_argument("--coins", type=csv_list(what="coins"), default=None, help="only these coins (default: all in the run)")
    p.add_argument("--zip", action="store_true", help="also pack the folder into one .zip next to it")
    p.set_defaults(func=run_export)


def run_export(args) -> None:
    """Read-only export of a run or a time range (see research.marketdata.export)."""
    ranged = args.start is not None or args.end is not None
    if args.run is not None and ranged:
        raise SystemExit("use --run N, or --start and --end, not both")
    if args.run is None and not (args.start is not None and args.end is not None):
        raise SystemExit("give --run N, or both --start and --end")
    if ranged and args.end <= args.start:
        raise SystemExit(f"--end ({args.end:%Y-%m-%d %H:%M}) must be after --start ({args.start:%Y-%m-%d %H:%M})")
    session_factory = db.session_factory()
    try:
        stablecoins = load_stablecoins(default_client())
    except Exception as exc:  # noqa: BLE001 - only fills the stablecoin column
        print(f"(stablecoin lookup failed: {exc}; that column stays blank)", file=sys.stderr)
        stablecoins = None
    common = dict(coins=args.coins, stablecoins=stablecoins, make_zip=args.zip, selection_file=args.selection_file,
                  progress=lambda msg: print("\r  " + msg + "   ", end="", file=sys.stderr, flush=True))
    try:
        if ranged:
            out = args.out or f"export/{args.start:%Y%m%dT%H%M}_{args.end:%Y%m%dT%H%M}"
            summary = export_range(session_factory, parse_time(args.start), parse_time(args.end), out, **common)
        else:
            out = args.out or f"export/run_{args.run}"
            summary = export_run(session_factory, args.run, out, **common)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    print(file=sys.stderr)
    size = sum(f.stat().st_size for f in summary.out_dir.iterdir()) / 2**20
    label = f"runs {', '.join(map(str, summary.run_ids))}" if ranged else f"run {summary.run_ids[0]}"
    print(f"{label}: {summary.coins} coins, {summary.bbo_rows:,} bbo rows, {summary.trade_rows:,} trades, "
          f"{summary.ctx_rows:,} ctx rows, {summary.funding_rows:,} funding rates -> {summary.out_dir} ({size:.1f} MB)")
    for run_id in summary.unclosed_run_ids:
        print(f"run {run_id} was not closed; end derived from its last stored row")
    if summary.cutoff_ms is not None:
        print(f"run {summary.live_run_id} is still collecting: a snapshot of the rows up to "
              f"{_utc(summary.cutoff_ms)} UTC (export again later for more)")
    if summary.zip_path is not None:
        print(f"zip: {summary.zip_path} ({summary.zip_path.stat().st_size / 2**20:.1f} MB)")


def _stablecoin_cell(coin: str, stables: StableMap | None) -> str:
    """The stablecoin a coin is priced in (blank if unknown); a stablecoin's own pair reads "USDH/USDC"."""
    if stables is None:
        return ""
    label = stables.label(coin)
    return label if label != coin else stables.stable_of(coin).replace("?", "")


def _readme(scope: RangeScope, window: tuple[int, int] | None, s: ExportSummary) -> str:
    runs, conns = list(scope.runs.values()), scope.conns
    if window is None:
        run = runs[0]
        title = f"run {run.id}"
        run_end = s.cutoff_ms if s.cutoff_ms is not None else scope.run_end[run.id]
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
        notes += (f"\n\nRun {run_id} was not closed: the collector process ended abruptly, or had stored nothing for "
                  f"{ACTIVE_WINDOW_MS // 60_000} minutes when this was exported. Its end "
                  f"({_utc(scope.run_end[run_id])} UTC) is derived from its last stored row.")
    if s.cutoff_ms is not None:
        notes += (f"\n\nThis export is a snapshot: run {s.live_run_id} was still collecting, so the rows of every "
                  f"run end at {_utc(s.cutoff_ms)} UTC, a minute before that run's newest stored row (every earlier "
                  "row had been written). `coverage.csv` ends there too; a later export has more.")
    if window is not None:
        notes += ("\n\nThe range can start in the middle of a connection: such a connection has no starting-book "
                  "(`is_snapshot`) row, because its snapshot was taken before the range began."
                  "\n\nFor each stablecoin/USDC pair (e.g. `@230`, USDH/USDC) that was collected without a gap up to the "
                  "start, `bbo.parquet` also holds the pair's last row before the start (the pair's quote in force "
                  "at the start) and `coverage.csv` its coverage from that row, so a non-USDC coin's `usdc_rate` is "
                  "known from its first row. That row counts in `bbo_rows` and `first_utc` of the pair.")
    return f"""# Hyperliquid market data — {title}

Collected from Hyperliquid's public websocket (`bbo`, `trades` and `activeAssetCtx` channels) {span},
{s.coins} coins, {s.bbo_rows:,} best-bid/offer rows, {s.trade_rows:,} trades,
{s.ctx_rows:,} asset-context rows, {s.funding_rows:,} funding rates, {reconnects} reconnect(s).
{notes}

## Files

| file | what |
|---|---|
| `bbo.parquet` | every change of the best bid/offer, per coin |
| `trades.parquet` | every trade |
| `asset_ctx.parquet` | every change of a perp's oracle/mark/funding context (empty for spot pairs) |
| `funding.parquet` | the settled hourly funding rates inside the span above (from the exchange's history) |
| `coverage.csv` | when each (coin, channel) was being collected — anything outside is a **gap**, not a quiet market |
| `coins.csv` | per coin: type (`native`, `hip3`, `spot`), stablecoin, size decimals, row counts per file, first/last \
row, minutes covered, gaps, 24 h volume when selected |

`first_utc` can be earlier than the collection start: on (re)subscribe Hyperliquid re-sends a coin's
last trades, which may be minutes or hours old on quiet coins. They are real trades, kept as received.

```python
import pandas as pd
bbo = pd.read_parquet("bbo.parquet")          # or polars.read_parquet / duckdb: SELECT * FROM 'bbo.parquet'
trades = pd.read_parquet("trades.parquet")
ctx = pd.read_parquet("asset_ctx.parquet")
funding = pd.read_parquet("funding.parquet")
```

## Columns

All times are **epoch milliseconds, UTC**. `server_time` is Hyperliquid's block time; `local_recv_time`
is the collecting laptop's clock at receipt (it may be off by ~1 s; use `server_time` for analysis).
Prices and sizes are in normal units (stored exactly at 1e-8; here as the nearest float64).

**bbo**: `coin, server_time, local_recv_time, connection_id, bid_px, bid_sz, bid_n, ask_px, ask_sz, ask_n,
is_snapshot`. `*_n` is the number of orders at the level. A side is empty (NaN) when that side of the book
was empty.

**trades**: `coin, tid, server_time, local_recv_time, connection_id, side, px, sz, hash, buyer, seller,
mid_at_recv, best_bid_at_recv, best_ask_at_recv, replay`. `side` is the aggressor: `B` = buyer took the ask,
`A` = seller hit the bid. `buyer`/`seller` are the public wallet addresses. `replay` is true for the trades
Hyperliquid re-sent on (re)subscribe (not live): they can predate the connection by hours, so leave them out
of any live-flow statistic.

**asset_ctx**: `coin, local_recv_time, connection_id, oracle_px, mark_px, mid_px, impact_bid_px, impact_ask_px,
premium, funding, open_interest, is_snapshot`. The stream has no exchange time: `local_recv_time` is the
collecting laptop's clock at receipt, so it includes network latency, the exchange's ~1 s push batching and the
clock offset. Prices are in the coin's stablecoin; `premium` and `funding` (the current predicted rate) are
fractions per hour; `mid_px`, the impact prices and `premium` are empty when the exchange sent none.

**funding**: `coin, server_time, funding_rate, premium`. One row per settled hour, `server_time` the exchange's
settlement time, rates as fractions per hour (exact decimals in the database, float64 here). It is the
exchange's record, not something the collector observed: gaps in `coverage.csv` do not apply to it.

## Read it correctly

- **BBO rows are changes only.** A row is stored only when the best bid/offer changed; to get the book at
  any time, carry the last row forward per coin (several rows can share a `server_time`; keep the last):
  `bbo.drop_duplicates(["coin", "server_time"], keep="last")`, then forward-fill per coin.
- **`is_snapshot` rows are starting states, not changes.** On every (re)connect the collector records the
  current book once; drop these when counting changes or measuring update rates.
- **`asset_ctx` rows are changes only**, per connection and coin; `is_snapshot` marks the starting state taken
  on (re)connect. Align them with `bbo`/`trades` on `local_recv_time`, never on `server_time` (ctx has none).
- **Gaps:** use `coverage.csv`. Between a disconnect and the reconnect nothing was received; carrying the
  BBO forward across such a gap is wrong.
- **`*_at_recv` on trades** is the collector's latest BBO when the trade arrived. It can already reflect the
  trade's own effect (post-trade mid), and it is empty for the trades Hyperliquid replays on (re)subscribe
  (those can also predate the connection). For pre-trade mids, look up the last `bbo` row with
  `server_time < trade.server_time` instead.
- **Stablecoins:** prices are in each coin's settlement stablecoin (see `coins.csv`; almost all are USDC).
  A `spot` coin whose stablecoin cell reads like `USDH/USDC` is the pair that converts such prices to USDC.
"""
