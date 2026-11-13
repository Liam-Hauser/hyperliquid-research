"""`python -m research.cli collect ...` : argument parsing, safety guards and wiring for one collection run.

Single responsibility: turn CLI arguments plus MARKET_DATA_DATABASE_URL into a configured
`MarketDataCollector` (session factory, market client, logging, quarantine and spill files) and run it.
All collection logic lives in `research.marketdata.collector`."""

from __future__ import annotations

import argparse
import functools
import shutil
import logging
import math
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import sessionmaker

from research.data.hl_market_client import HyperliquidMarketClient
from research.marketdata.collector import MarketDataCollector
from research.marketdata.diskguard import DiskGuard
from research.marketdata.dashboard import (
    EventBuffer, Extras, FOOTER_ROWS, HEADER_ROWS, RemoteFrame, TerminalDashboard, dashboard_supported,
    glyphs_for, render, windows_key,
)
from research.marketdata.inventory import InventoryView, load_inventory, print_plain, run_viewer
from research.marketdata import status_page
from research.marketdata.stablecoins import resolve_quotes
from research.marketdata.status_file import (
    DEFAULT_PATH as DEFAULT_STATUS_FILE, STALE_AFTER_S, StatusFileWriter, extras_from_json,
    read_status_file, snapshot_from_json,
)
from research.marketdata.parsers import DATA_CHANNELS
from research.marketdata.assets import NoAvailableCoins, find_unavailable, sync_perp_assets
from research.marketdata.selection import SelectionRow, read_selection, write_selection
from research.marketdata.universe import UNIVERSES, CoinVolume, list_perp_volumes, select_volume_ladder

load_dotenv()  # at import (like research.data.reference_db), so tests that unset the env var stay unset

DB_URL_ENV = "MARKET_DATA_DATABASE_URL"
# Databases that belong to other systems or are test databases: never collect into these.
DENIED_DATABASES = frozenset({
    "mm_test", "mm_test_pytest", "research_test", "perp_pairs", "perp_pairs_test", "hl_general_test",
})
# Sanity cap on a run's length (--hours or --until): 31 days.
MAX_HOURS = 744.0
# Exit code for configuration errors that need a person (the supervisor waits 15 min, then retries).
EXIT_CONFIG_ERROR = 3
# The disk guard stopped the run cleanly: the supervisor (scripts/collect_supervisor.ps1) waits
# 15 min before retrying.
EXIT_DISK_LOW = 4
LOG_KEEP_DAYS = 30
LOCK_NAME = "collect.lock"
# Overrides the machine-wide instance lock path (tests point it at a temp file).
LOCK_ENV = "HL_COLLECTOR_LOCK"
# Postgres connection settings for the collector's engine: fail a connect within 10 s and notice a
# dead server through TCP keepalives (~60 s) instead of hanging on a half-open socket. No
# statement_timeout: a large batch insert must never be cut off.
DB_CONNECT_ARGS = {"connect_timeout": 10, "keepalives": 1, "keepalives_idle": 30,
                   "keepalives_interval": 10, "keepalives_count": 3}
# The status page retries a failed bind this often (Tailscale's address appears only once it is up).
STATUS_PAGE_RETRY_S = 30.0
LOG_FORMAT = "%(asctime)sZ %(levelname)s %(name)s [%(threadName)s] %(message)s"

logger = logging.getLogger(__name__)


class _ConfigError(Exception):
    """A problem only a person can fix; becomes exit code EXIT_CONFIG_ERROR after an ERROR log."""


def _coin_list(value: str) -> list[str]:
    coins = list(dict.fromkeys(c.strip() for c in value.split(",") if c.strip()))  # dedupe, keep order
    if not coins:
        raise argparse.ArgumentTypeError("expected a comma-separated list of coins, e.g. BTC,ETH")
    return coins


def _channel_list(value: str) -> list[str]:
    channels = list(dict.fromkeys(c.strip() for c in value.split(",") if c.strip()))  # dedupe, keep order
    if not channels:
        raise argparse.ArgumentTypeError("expected a comma-separated list of channels")
    bad = [c for c in channels if c not in DATA_CHANNELS]
    if bad:
        raise argparse.ArgumentTypeError(
            f"unsupported channel(s): {', '.join(bad)} (supported: {', '.join(DATA_CHANNELS)})")
    return channels


def _hours(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not math.isfinite(number) or not number > 0:
        raise argparse.ArgumentTypeError(f"must be a finite number > 0, got {value}")
    if number > MAX_HOURS:
        raise argparse.ArgumentTypeError(
            f"must be at most {MAX_HOURS:g} (31 days), got {value}; start a new run instead")
    return number


def _until(value: str) -> datetime:
    """An end time like 2026-11-26T12:00 or "2026-11-26 12:00" (UTC unless it carries an offset/Z)."""
    text = value.strip().replace(" ", "T")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a date/time: {value!r} (use e.g. 2026-11-26T12:00, UTC)") from None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _duration_s(args, now: datetime) -> float:
    """Seconds to collect: --hours, or the time left until --until (refused if past or too far)."""
    if args.until is None:
        return args.hours * 3600
    left = (args.until - now).total_seconds()
    if left < 60:
        raise SystemExit(f"--until {args.until:%Y-%m-%d %H:%M} UTC is past (or under a minute away): "
                         "nothing to collect")
    if left > MAX_HOURS * 3600:
        raise SystemExit(f"--until is more than {MAX_HOURS:g} hours (31 days) away")
    return left


class _InstanceLock:
    """Exclusive lock file: one collector per machine (two would double the websocket subscriptions
    and break Hyperliquid's per-IP limit). Released when the process ends, even on a crash."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        """True if this process now holds the lock. False if another process holds it -- or if the
        file cannot even be opened: either way, do not start. A lock file this user may not write
        (created by an elevated process) is locked through a read-only handle."""
        fh = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fh = open(self.path, "a+")
            except PermissionError:
                # The file exists but this user may not write it (e.g. an elevated admin process
                # created it first: ProgramData gives Users read/execute only). A lock needs no
                # write access: lock a read-only handle (still excludes a second locker).
                if not self.path.is_file():
                    raise
                fh = open(self.path, "r")
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if fh is not None:
                fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self._fh.close()
        self._fh = None


def default_lock_path() -> Path:
    """The one-collector-per-machine lock file: ``$HL_COLLECTOR_LOCK`` if set, else
    ``%PROGRAMDATA%\\hl-collector\\collect.lock`` on Windows (``<tempdir>/hl-collector/collect.lock``
    elsewhere) -- the same file whichever folder a collector is started from."""
    override = os.environ.get(LOCK_ENV)
    if override:
        return Path(override)
    if os.name == "nt":
        base = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    else:
        base = tempfile.gettempdir()
    return Path(base) / "hl-collector" / LOCK_NAME


class DailyFileHandler(logging.FileHandler):
    """Log file per UTC day without renaming open files (a rename fails on Windows while another
    program, e.g. ``Get-Content -Wait``, has the file open). The first file is ``<base>.log``,
    later days ``<base>.<YYYY-MM-DD>.log``; files of this run older than ``keep_days`` are deleted."""

    def __init__(self, path: Path, keep_days: int = LOG_KEEP_DAYS,
                 today: "Callable[[], str] | None" = None) -> None:
        self._base = Path(path)
        self._keep_days = keep_days
        self._today = today or (lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        self._day = self._today()
        super().__init__(self._base, encoding="utf-8")

    def emit(self, record: logging.LogRecord) -> None:
        day = self._today()
        if day != self._day:
            self._day = day
            self.acquire()
            try:
                if self.stream is not None:
                    self.stream.close()
                    self.stream = None
                self.baseFilename = str(self._base.with_name(f"{self._base.stem}.{day}{self._base.suffix}"))
                self._prune()
            finally:
                self.release()
        super().emit(record)

    def _prune(self) -> None:
        # The new day's file is not created yet (the stream opens lazily): count it among the kept ones.
        files = sorted({*self._base.parent.glob(f"{self._base.stem}.*{self._base.suffix}"),
                        Path(self.baseFilename)})
        for old in files[:-self._keep_days] if len(files) > self._keep_days else []:
            try:
                old.unlink()
            except OSError:
                pass


def _ladder_size(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from None
    if number < 2:
        raise argparse.ArgumentTypeError(f"must be at least 2 to span a volume range, got {number}")
    return number


def _universe_list(value: str) -> list[str]:
    universes = list(dict.fromkeys(u.strip() for u in value.split(",") if u.strip()))
    bad = [u for u in universes if u not in UNIVERSES]
    if not universes or bad:
        raise argparse.ArgumentTypeError(
            f"expected a comma-separated subset of {','.join(UNIVERSES)}, got {value!r}")
    return universes


def _usd(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(f"must be a finite number >= 0, got {value}")
    return number


SELECTION_FLAGS = ("universe", "min_volume", "max_volume", "exclude")


def add_collect_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "collect", help="collect block-level BBO + trades into MARKET_DATA_DATABASE_URL (hl_general)")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--coins", type=_coin_list,
                       help="comma-separated perp names, exact and case-sensitive; HIP-3 names carry "
                            "their dex prefix (e.g. BTC,kPEPE,xyz:NVDA)")
    which.add_argument("--by-volume", type=_ladder_size, metavar="N",
                       help="pick N live perps spread evenly in log 24 h volume, from the most to the "
                            "least traded (both always included)")
    p.add_argument("--universe", type=_universe_list, default=None,
                   help=f"with --by-volume: which perps to pick from, subset of {','.join(UNIVERSES)} "
                        "(default: both)")
    p.add_argument("--min-volume", type=_usd, default=None, metavar="USD",
                   help="with --by-volume: ignore perps with less 24 h notional volume than this")
    p.add_argument("--max-volume", type=_usd, default=None, metavar="USD",
                   help="with --by-volume: ignore perps with more 24 h notional volume than this "
                        "(use it to target small coins)")
    p.add_argument("--no-dashboard", action="store_true",
                   help="start with the live terminal dashboard hidden (press d to show it); "
                        "it is never drawn when output is not an interactive terminal")
    p.add_argument("--exclude", type=_coin_list, default=None,
                   help="with --by-volume: comma-separated perp names never to pick")
    p.add_argument("--status-file", default=DEFAULT_STATUS_FILE, metavar="PATH",
                   help="write the live state here every 2 s for `research.cli watch` (also when no "
                        f"dashboard is shown, e.g. a headless server); default {DEFAULT_STATUS_FILE}, "
                        "'' disables")
    when = p.add_mutually_exclusive_group(required=True)
    when.add_argument("--hours", type=_hours,
                      help=f"how long to collect (hours, > 0, at most {MAX_HOURS:g} = 31 days)")
    when.add_argument("--until", type=_until, metavar="YYYY-MM-DDTHH:MM",
                      help="collect until this time (UTC unless it has an offset); a restarted "
                           "collector with the same --until continues to the same end")
    p.add_argument("--channels", default=list(DATA_CHANNELS), type=_channel_list,
                   help=f"comma-separated subset of {','.join(DATA_CHANNELS)} (default: all)")
    p.add_argument("--selection-file", type=Path, default=None, metavar="PATH",
                   help="keep a campaign's coins across restarts: if PATH exists, its coins are collected "
                        "(--coins/--by-volume are ignored); otherwise the selection is written there. "
                        "Coins delisted since are skipped instead of aborting the start")


def add_export_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "export", help="write one finished run, or a time range across runs, to Parquet/CSV files with a "
                       "README (to share the data)")
    p.add_argument("--run", type=int, default=None, help="run id (see the data overview or the run's log)")
    p.add_argument("--start", type=_until, default=None, metavar="YYYY-MM-DDTHH:MM",
                   help="with --end instead of --run: first moment to export (UTC unless it has an offset)")
    p.add_argument("--end", type=_until, default=None, metavar="YYYY-MM-DDTHH:MM",
                   help="end of the range, excluded; rows come from every run overlapping [start, end)")
    p.add_argument("--selection-file", type=Path, default=None, metavar="PATH",
                   help="the campaign's selection file: its volumes fill day_volume_usd_at_selection "
                        "(default: the earliest run's log)")
    p.add_argument("--out", default=None, help="output folder (default: export/run_<id>, or "
                                               "export/<start>_<end> for a range)")
    p.add_argument("--coins", type=_coin_list, default=None, help="only these coins (default: all in the run)")
    p.add_argument("--zip", action="store_true", help="also pack the folder into one .zip next to it")


def run_export(args) -> None:
    """Read-only export of a finished run or a time range (see research.marketdata.export)."""
    from research.marketdata.export import export_range, export_run
    from research.marketdata.inventory import load_stablecoins
    ranged = args.start is not None or args.end is not None
    if args.run is not None and ranged:
        raise SystemExit("use --run N, or --start and --end, not both")
    if args.run is None and not (args.start is not None and args.end is not None):
        raise SystemExit("give --run N, or both --start and --end")
    if ranged and args.end <= args.start:
        raise SystemExit(f"--end ({args.end:%Y-%m-%d %H:%M}) must be after --start ({args.start:%Y-%m-%d %H:%M})")
    url = os.environ.get(DB_URL_ENV)
    if not url:
        raise SystemExit(f"{DB_URL_ENV} is not set; point it at the hl_general database (see README)")
    session_factory = sessionmaker(bind=create_engine(url, pool_pre_ping=True), expire_on_commit=False)
    try:
        stablecoins = load_stablecoins(HyperliquidMarketClient(max_retries=2, min_interval_s=0.2))
    except Exception as exc:  # noqa: BLE001 - only fills the stablecoin column
        print(f"(stablecoin lookup failed: {exc}; that column stays blank)", file=sys.stderr)
        stablecoins = {}
    common = dict(coins=args.coins, stablecoins=stablecoins, make_zip=args.zip,
                  progress=lambda msg: print("\r  " + msg + "   ", end="", file=sys.stderr, flush=True))
    try:
        if ranged:
            out = args.out or f"export/{args.start:%Y%m%dT%H%M}_{args.end:%Y%m%dT%H%M}"
            summary = export_range(session_factory, int(args.start.timestamp() * 1000),
                                   int(args.end.timestamp() * 1000), out,
                                   selection_file=args.selection_file, **common)
        else:
            out = args.out or f"export/run_{args.run}"
            summary = export_run(session_factory, args.run, out, **common)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    print(file=sys.stderr)
    size = sum(f.stat().st_size for f in summary.out_dir.iterdir()) / 2**20
    label = f"runs {', '.join(map(str, summary.run_ids))}" if ranged else f"run {summary.run_ids[0]}"
    print(f"{label}: {summary.coins} coins, {summary.bbo_rows:,} bbo rows, "
          f"{summary.trade_rows:,} trades -> {summary.out_dir} ({size:.1f} MB)")
    for run_id in summary.unclosed_run_ids:
        print(f"run {run_id} was not closed; end derived from its last stored row")
    if summary.zip_path is not None:
        print(f"zip: {summary.zip_path} ({summary.zip_path.stat().st_size / 2**20:.1f} MB)")


def add_inventory_parser(subparsers) -> None:
    subparsers.add_parser(
        "inventory", help="show what market data is in MARKET_DATA_DATABASE_URL (per coin: how much, when)")


def run_inventory(args) -> None:
    """Read-only overview of the market-data database; safe to run while a collector runs."""
    url = os.environ.get(DB_URL_ENV)
    if not url:
        raise SystemExit(f"{DB_URL_ENV} is not set; point it at the hl_general database (see README)")
    session_factory = sessionmaker(bind=create_engine(url, pool_pre_ping=True), expire_on_commit=False)
    client = HyperliquidMarketClient(max_retries=2, min_interval_s=0.2)
    if not dashboard_supported(sys.stdout):
        print_plain(session_factory, client, sys.stdout)
        return
    view = InventoryView(functools.partial(load_inventory, session_factory, client))
    try:
        run_viewer(view, stream=sys.stdout, key_source=windows_key,
                   size=lambda: tuple(shutil.get_terminal_size((120, 40))),
                   glyphs=glyphs_for(sys.stdout), color=True)
    except KeyboardInterrupt:
        pass


def _database_url() -> str:
    url = os.environ.get(DB_URL_ENV)
    if not url:
        raise SystemExit(f"{DB_URL_ENV} is not set; point it at the hl_general database (see README)")
    try:
        database = make_url(url).database
    except ArgumentError:
        raise SystemExit(f"{DB_URL_ENV} is not a valid database URL") from None
    if not database:
        raise SystemExit(f"{DB_URL_ENV} names no database; it must end in /hl_general (see README)")
    if database in DENIED_DATABASES:
        raise SystemExit(f"refusing to collect into database {database!r} ({DB_URL_ENV}); "
                         f"it is on the deny-list {sorted(DENIED_DATABASES)}")
    return url


def _stderr_is_terminal() -> bool:
    try:
        return sys.stderr is not None and sys.stderr.isatty()
    except (AttributeError, ValueError):   # no stderr, or a closed one
        return False


def _setup_logging(log_path: Path) -> tuple[logging.Handler | None, list[logging.Handler]]:
    """(console handler or None, every handler added to the root logger). The console handler exists
    only when stderr is a terminal: under the supervisor stderr is a pipe into
    supervisor_collector.log, which would duplicate the daily log file line for line."""
    formatter = logging.Formatter(LOG_FORMAT)
    formatter.converter = time.gmtime
    console = logging.StreamHandler(sys.stderr) if _stderr_is_terminal() else None
    handlers: list[logging.Handler] = [h for h in (console, DailyFileHandler(log_path)) if h is not None]
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    return console, handlers


def _check_selection_flags(args) -> None:
    if args.by_volume is None:
        used = [f"--{f.replace('_', '-')}" for f in SELECTION_FLAGS if getattr(args, f, None) is not None]
        if used:
            raise SystemExit(f"{', '.join(used)} only apply with --by-volume")
    elif args.min_volume is not None and args.max_volume is not None and args.min_volume > args.max_volume:
        raise SystemExit(f"--min-volume {args.min_volume:g} is above --max-volume {args.max_volume:g}")


def _select_by_volume(args, client) -> tuple[list[CoinVolume], str]:
    """Return (picked coins, run-notes prefix) for --by-volume; exits cleanly if too few coins qualify."""
    universes = args.universe or list(UNIVERSES)
    available = list_perp_volumes(client, universes=universes)
    unmatched = sorted(set(args.exclude or ()) - {c.name for c in available})
    if unmatched:
        logger.warning("--exclude names matching no live perp (names are case-sensitive): %s",
                       ", ".join(unmatched))
    try:
        picked = select_volume_ladder(
            available, args.by_volume,
            min_volume_usd=args.min_volume, max_volume_usd=args.max_volume, exclude=args.exclude or ())
    except ValueError as exc:
        raise SystemExit(f"--by-volume: {exc}") from None
    if len(picked) < args.by_volume:
        logger.warning("only %d perps qualify; collecting all of them instead of %d",
                       len(picked), args.by_volume)
    logger.info("selected %d perps by 24 h volume (universe=%s):", len(picked), ",".join(universes))
    for coin in picked:
        logger.info("  %-16s %-6s $%s", coin.name, coin.universe, f"{coin.day_ntl_vlm:,.0f}")
    prefix = f"by_volume={args.by_volume} universe={','.join(universes)}"
    if args.min_volume is not None:
        prefix += f" min_volume={args.min_volume:g}"
    if args.max_volume is not None:
        prefix += f" max_volume={args.max_volume:g}"
    return picked, prefix


def _resolve_coins(args, client) -> tuple[list[str], str, bool]:
    """(coins to collect before stablecoin pairs, run-notes prefix, whether they came from an existing
    selection file). With --selection-file: an existing file wins over --coins/--by-volume; otherwise
    the fresh selection is validated strictly and only then written to it."""
    path = args.selection_file
    if path is not None and path.exists():
        try:
            rows = read_selection(path)
        except ValueError as exc:
            raise _ConfigError(str(exc)) from None
        logger.info("using %d coins from selection file %s (ignoring --coins/--by-volume)",
                    len(rows), path)
        return [r.coin for r in rows], f"selection_file={path.name}", True
    if args.by_volume is not None:
        picked, notes_prefix = _select_by_volume(args, client)
        selected = [(c.name, c.universe, c.day_ntl_vlm) for c in picked]
    else:
        notes_prefix = ""
        selected = [(c, "hip3" if ":" in c else "native", None) for c in args.coins]
        if path is not None:   # a typo must not become the campaign's coin list
            unknown, delisted = find_unavailable(client, [n for n, _, _ in selected])
            if unknown or delisted:
                parts = []
                if unknown:
                    parts.append(f"unknown coins: {', '.join(unknown)}")
                if delisted:
                    parts.append(f"delisted coins: {', '.join(delisted)}")
                raise _ConfigError("; ".join(parts) + f" (selection file {path} not written)")
    if path is not None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        write_selection(path, [SelectionRow(n, u, v, stamp) for n, u, v in selected])
        logger.info("wrote %d coins to selection file %s", len(selected), path)
    return [n for n, _, _ in selected], notes_prefix, False


def run_collect(args, log_dir: str | Path = "logs", lock_path: str | Path | None = None) -> int:
    _check_selection_flags(args)
    url = _database_url()   # fail before creating any file, engine or connection
    now = datetime.now(timezone.utc)
    duration_s = _duration_s(args, now)
    stamp = now.strftime("%Y%m%dT%H%M%S")
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    lock_path = Path(lock_path) if lock_path is not None else default_lock_path()
    lock = _InstanceLock(lock_path)
    if not lock.acquire():
        raise SystemExit(f"another collector is already running on this machine ({lock_path} is locked "
                         "or cannot be opened); stop it first")
    try:
        return _run_locked(args, url, duration_s, stamp, log_dir)
    finally:
        lock.release()


LOCAL_DB_HOSTS = {None, "", "localhost", "127.0.0.1", "::1"}


def _postgres_data_dir(engine) -> Path | None:
    """The local server's data directory (`SHOW data_directory`) if it exists, else None.

    Needs a superuser or pg_read_all_settings role; any failure (query, missing or unreadable
    directory) just means that drive goes unguarded, with a WARNING."""
    reason = "no directory returned"
    try:
        with engine.connect() as conn:
            value = conn.execute(text("SHOW data_directory")).scalar()
        if value:
            path = Path(value)
            if path.is_dir():
                return path
            reason = f"{path} is not a readable directory"
    except Exception as exc:  # noqa: BLE001 - a guard convenience, never a reason not to collect
        reason = str(exc) or type(exc).__name__
    logger.warning("Postgres data directory unknown; its drive is not disk-guarded (%s)", reason)
    return None


def _run_locked(args, url: str, duration_s: float, stamp: str, log_dir: Path) -> int:
    console, handlers = _setup_logging(log_dir / f"collect_{stamp}.log")
    ui = None
    low_disk = False
    events = None
    status_writer = None
    try:
        if args.until is not None:
            logger.info("collecting until %s UTC (%.1f h)", f"{args.until:%Y-%m-%d %H:%M}", duration_s / 3600)
        client = HyperliquidMarketClient(max_retries=5, min_interval_s=0.2)
        coins, notes_prefix, from_file = _resolve_coins(args, client)
        quotes, extra = None, []
        if "bbo" in args.channels:
            # Coins priced in another stablecoin also need that stablecoin's USDC spot pair, so the
            # dashboard can show USDC prices. Stored prices stay raw; the pairs are ordinary rows.
            try:
                quotes = resolve_quotes(client, coins)
            except Exception as exc:  # noqa: BLE001 - display-only: never abort a collection for it
                logger.warning("stablecoin lookup failed (%s); collecting without USDC conversion pairs",
                               exc)
                quotes = None
            extra = [p for p in quotes.pair_coins if p not in coins] if quotes is not None else []
            for pair in extra:
                logger.info("also collecting %s (%s) to convert prices to USDC", quotes.labels[pair], pair)
            if extra:
                coins = [*coins, *extra]
                notes_prefix = " ".join(filter(None, [notes_prefix, "stables=" + ",".join(
                    f"{quotes.labels[p].split('/')[0]}:{p}" for p in extra)]))
        engine = create_engine(url, pool_pre_ping=True, connect_args=dict(DB_CONNECT_ARGS))
        session_factory = sessionmaker(bind=engine, expire_on_commit=False)
        guarded = [log_dir]
        if make_url(url).host in LOCAL_DB_HOSTS:   # a remote server's disk is not ours to guard
            data_dir = _postgres_data_dir(engine)
            if data_dir is not None:
                guarded.append(data_dir)
        disk_guard = DiskGuard(guarded)
        if dashboard_supported(sys.stdout):
            # "i" opens the data overview: its own session and API client, loaded only while open.
            overview = InventoryView(functools.partial(
                load_inventory, session_factory, HyperliquidMarketClient(max_retries=2, min_interval_s=0.2)))
            ui = TerminalDashboard(console, visible=not args.no_dashboard, inventory=overview,
                                   quotes=quotes)
        collector_extra = {}
        status_path = getattr(args, "status_file", DEFAULT_STATUS_FILE)
        if status_path:   # written headless too: `watch` draws the same dashboard from this file
            events = EventBuffer()   # recent WARNING+ lines for the file (the log file has them all)
            logging.getLogger().addHandler(events)
            status_writer = StatusFileWriter(status_path, events=events)
            collector_extra["status_writer"] = status_writer
            collector_extra["quotes"] = quotes
        if from_file:   # a restart skips coins delisted since the selection; a first start is strict
            collector_extra["asset_sync"] = functools.partial(sync_perp_assets, skip_unavailable=True)
        collector = MarketDataCollector(
            coins, args.channels, session_factory, client,
            duration_s=duration_s,
            notes_prefix=notes_prefix,
            quarantine_path=log_dir / f"quarantine_{stamp}.jsonl",
            spill_path=log_dir / f"unwritten_{stamp}.jsonl",
            ui=ui,
            ui_interval_s=0.2,   # key polling; the dashboard still redraws once a second
            bbo_only=extra,      # stablecoin pairs: the conversion needs their book only
            disk_guard=disk_guard,
            **collector_extra,
        )
        try:
            run_id = collector.run()
            low_disk = collector.stopped_for_low_disk is True   # `is True`: stays False for test doubles
        except NoAvailableCoins as exc:
            if not from_file:
                raise
            raise _ConfigError(f"{exc} (selection file {args.selection_file})") from None
    except _ConfigError as exc:
        logger.error("configuration error, not restarting: %s", exc)
        raise SystemExit(EXIT_CONFIG_ERROR) from None
    except BaseException:
        logger.exception("collect failed")  # startup or top-level crash lands in the log file too
        raise
    finally:
        if ui is not None:
            ui.close()   # restore the terminal before anything else is printed
        root = logging.getLogger()
        if events is not None:
            root.removeHandler(events)
        if status_writer is not None:
            status_writer.close()   # the last state reaches the file (watch then shows it STALE)
        for handler in handlers:
            root.removeHandler(handler)
            handler.close()
    print(f"run_id={run_id}", flush=True)
    if low_disk:
        logger.error("run %d stopped for low disk space; exiting with code %d so it is not restarted "
                     "until space is freed", run_id, EXIT_DISK_LOW)
        raise SystemExit(EXIT_DISK_LOW)
    return run_id


# -- watch: the dashboard of a headless collector, drawn from its status file ---------------------

def add_watch_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "watch", help="live dashboard of a running collector, read from its status file "
                      "(works over SSH; the collector need not show a dashboard)")
    p.add_argument("--status-file", default=DEFAULT_STATUS_FILE, metavar="PATH",
                   help=f"the collector's --status-file (default {DEFAULT_STATUS_FILE})")


class StatusWatcher:
    """Callable for ``TerminalDashboard.tick``: the latest ``RemoteFrame`` from the status file, or a
    message string. Reads the file at most once per ``min_interval_s``; a missing or half-written
    file keeps the previous good frame (or a message) and is simply read again later."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic, min_interval_s: float = 1.0) -> None:
        self.path = Path(path)
        self._clock = clock
        self._monotonic = monotonic
        self._min_interval_s = min_interval_s
        self._read_at = float("-inf")
        self._written_at_ms: float | None = None
        self._parsed: tuple | None = None     # (snapshot, quotes, extras) of the last good file
        self._message = "no status file yet"

    def __call__(self) -> RemoteFrame | str:
        now = self._monotonic()
        if now - self._read_at >= self._min_interval_s:
            self._read_at = now
            self._refresh()
        if self._parsed is None:
            return self._message
        snap, quotes, extras = self._parsed
        age = self._clock() - self._written_at_ms / 1000
        return RemoteFrame(snap, quotes, extras, age if age > STALE_AFTER_S else None)

    def _refresh(self) -> None:
        doc = read_status_file(self.path)
        if doc is None:
            if self._parsed is None:
                self._message = (f"status file {self.path} unreadable, retrying" if self.path.exists()
                                 else f"no status file yet ({self.path}): is the collector running?")
            return
        try:
            snap, quotes = snapshot_from_json(doc)
            parsed = (snap, quotes, extras_from_json(doc))
            written_at = float(doc["written_at"])
        except (KeyError, TypeError, ValueError):
            if self._parsed is None:
                self._message = f"{self.path} is not a collector status file; waiting"
            return
        self._parsed, self._written_at_ms = parsed, written_at


# -- status-page: the same status file as a read-only web page for a phone (Tailscale) -------------

def _port(text: str) -> int:
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a port number: {text!r}") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"port must be 1-65535, got {port}")
    return port


def add_status_page_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "status-page", help="read-only web page of the collector's status file for a phone browser "
                            "(loopback or Tailscale address only)")
    p.add_argument("--host", default=status_page.DEFAULT_HOST,
                   help="address to listen on: 127.0.0.1/::1/localhost or a Tailscale 100.64.0.0/10 "
                        f"address; anything else is refused (default {status_page.DEFAULT_HOST})")
    p.add_argument("--port", type=_port, default=status_page.DEFAULT_PORT,
                   help=f"TCP port (default {status_page.DEFAULT_PORT})")
    p.add_argument("--status-file", default=DEFAULT_STATUS_FILE, metavar="PATH",
                   help=f"the collector's --status-file (default {DEFAULT_STATUS_FILE})")


def run_status_page(args, *, sleep: Callable[[float], None] = time.sleep,
                    retry_s: float = STATUS_PAGE_RETRY_S) -> int:
    """Serve the page until Ctrl+C. A host that is not loopback/Tailscale is refused at once (exit
    code 2, message on stderr). A failed bind (at boot the Tailscale address does not exist until
    Tailscale is up; or the port is taken) is retried every ``retry_s`` seconds forever, each
    distinct error reported once on stderr -- a scheduled task that exits might not be restarted."""
    if not status_page.allowed_bind(args.host):
        print(f"refusing to listen on {args.host!r}: the status page is only for this machine or "
              f"your Tailscale network. Use 127.0.0.1 (default) or this machine's Tailscale "
              f"address (100.x.y.z, see `tailscale ip -4`).", file=sys.stderr)
        return 2
    reported: tuple | None = None
    try:
        while True:
            try:
                srv = status_page.make_server(args.host, args.port, args.status_file)
                break
            except OSError as exc:
                key = (exc.errno, str(exc))
                if key != reported:
                    reported = key
                    print(f"cannot listen on {args.host}:{args.port}: {exc}; retrying every "
                          f"{retry_s:g} s (is Tailscale up? is the port free?)", file=sys.stderr, flush=True)
                sleep(retry_s)
    except KeyboardInterrupt:
        return 0
    if reported is not None:
        print(f"listening on {args.host}:{args.port} now", file=sys.stderr, flush=True)
    status_page.serve_server(srv)
    return 0


def _overview_view(environ=None) -> InventoryView:
    """InventoryView for the `i` key: reads MARKET_DATA_DATABASE_URL only when opened; without the
    variable it shows a message instead of loading."""
    url = (os.environ if environ is None else environ).get(DB_URL_ENV)
    if not url:
        def missing(**_kw):
            raise RuntimeError(f"{DB_URL_ENV} is not set: no database overview here")
        return InventoryView(missing)
    built: dict = {}

    def load(**kw):   # engine and API client are built on first use (nothing connects at startup)
        if not built:
            built["factory"] = sessionmaker(bind=create_engine(url, pool_pre_ping=True),
                                            expire_on_commit=False)
            built["client"] = HyperliquidMarketClient(max_retries=2, min_interval_s=0.2)
        return load_inventory(built["factory"], built["client"], **kw)
    return InventoryView(load)


_QUIT_KEYS = ("q", "Q", "\x1b", "\x03")


def run_watch(args, *, stream=None, key_source: Callable[[], str | None] = windows_key,
              size: Callable[[], tuple[int, int]] | None = None,
              source: Callable[[], "RemoteFrame | str"] | None = None, view: InventoryView | None = None,
              poll_s: float = 0.2, redraw_interval_s: float = 1.0,
              sleep: Callable[[float], None] = time.sleep) -> int:
    """Draw the collector's dashboard from its status file until q/Esc/Ctrl+C. Keys are polled every
    ``poll_s`` (0.2 s); the file is read and the screen redrawn about once a second. Not a terminal:
    print one plain frame and return (exit code 1 if there is no readable status file)."""
    stream = stream or sys.stdout
    source = source or StatusWatcher(args.status_file or DEFAULT_STATUS_FILE)
    if not dashboard_supported(stream):
        frame = source()
        if isinstance(frame, str):
            print(frame, file=stream)
            return 1
        ex = frame.extras
        lines = render(frame.snap, Extras({}, ex.cpu_pct, ex.rss_mb, ex.events, ex.errors),
                       width=shutil.get_terminal_size((120, 40)).columns,
                       height=len(frame.snap.coins) + HEADER_ROWS + FOOTER_ROWS, color=False,
                       glyphs=glyphs_for(stream), quotes=frame.quotes, stale_age_s=frame.stale_age_s,
                       remote=True)
        print("\n".join(line.rstrip() for line in lines), file=stream)
        return 0
    quit_requested = False

    def keys() -> str | None:
        nonlocal quit_requested
        key = key_source()
        if key in _QUIT_KEYS:
            quit_requested = True
            return None
        return key

    dash = TerminalDashboard(None, stream=stream, key_source=keys, size=size,
                             redraw_interval_s=redraw_interval_s, inventory=view if view is not None else _overview_view())
    try:
        while not quit_requested:
            dash.tick(source)
            if not quit_requested:
                sleep(poll_s)
    except KeyboardInterrupt:
        pass
    finally:
        dash.close()
    return 0
