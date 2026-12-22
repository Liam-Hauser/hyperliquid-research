"""`python -m research.cli collect ...`: argument parsing, safety guards and wiring for one collection run.

Single responsibility: turn CLI arguments plus MARKET_DATA_DATABASE_URL into a configured
`MarketDataCollector` (session factory, market client, logging, batch writer with quarantine and spill
files) and run it, asking the machine not to sleep meanwhile.
All collection logic lives in `research.marketdata.collector`; the viewing commands in `viewer_cli`."""

from __future__ import annotations

import functools
import logging
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from sqlalchemy import text
from sqlalchemy.engine import make_url

from research import db
from research.cli_types import csv_list, number, utc_time
from research.data.hl_market_client import default_client
from research.marketdata.assets import NoAvailableCoins, describe_unavailable, find_unavailable, sync_perp_assets
from research.marketdata.coins import is_spot, kind_of
from research.marketdata.collector import MarketDataCollector
from research.marketdata.dashboard import EventBuffer, TerminalDashboard, dashboard_supported
from research.marketdata.diskguard import STOP_GB, DiskGuard
from research.marketdata.funding_sync import funding_client
from research.marketdata.inventory import InventoryView, make_loader
from research.marketdata.keepawake import keep_awake
from research.marketdata.parsers import ASSET_CTX_CHANNEL, DATA_CHANNELS
from research.marketdata.selection import LOG_DIR, SelectionRow, read_selection, write_selection
from research.marketdata.stablecoins import NO_QUOTES, resolve_quotes
from research.marketdata.status_file import DEFAULT_PATH as DEFAULT_STATUS_FILE
from research.marketdata.status_file import StatusFileWriter
from research.marketdata.universe import UNIVERSES, CoinVolume, list_perp_volumes, select_volume_ladder
from research.marketdata.writer import BatchWriter

MAX_HOURS = 744.0        # sanity cap on a run's length (--hours or --until): 31 days
EXIT_CONFIG_ERROR = 3    # needs a person: the supervisor waits 15 min, then retries
EXIT_DISK_LOW = 4        # the disk guard stopped the run cleanly: the supervisor waits 15 min, then retries
LOG_KEEP_DAYS = 30
LOCK_NAME = "collect.lock"
LOCK_ENV = "HL_COLLECTOR_LOCK"   # overrides the machine-wide lock path (tests point it at a temp file)
LOG_FORMAT = "%(asctime)sZ %(levelname)s %(name)s [%(threadName)s] %(message)s"
LOCAL_DB_HOSTS = {None, "", "localhost", "127.0.0.1", "::1"}

logger = logging.getLogger(__name__)


class _ConfigError(Exception):
    """A problem only a person can fix; becomes exit code EXIT_CONFIG_ERROR after an ERROR log."""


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


def _lock_exclusively(fh: TextIO) -> None:
    """Take the OS lock on an open file without waiting; OSError when another handle holds it."""
    if sys.platform == "win32":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)


class InstanceLock:
    """Exclusive lock file: one collector per machine (two would double the websocket subscriptions
    and break Hyperliquid's per-IP limit). Closing the handle, or the process ending even on a crash,
    releases it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: TextIO | None = None

    def acquire(self) -> bool:
        """True if this process now holds the lock. False if another process holds it, or if the
        file cannot even be opened: either way, do not start."""
        fh: TextIO | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fh = open(self.path, "a+")
            except PermissionError:
                fh = open(self.path)   # created by an elevated process: a read-only handle locks just as well
            _lock_exclusively(fh)
        except OSError:
            if fh is not None:
                fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def default_lock_path() -> Path:
    """The one-collector-per-machine lock file: ``$HL_COLLECTOR_LOCK`` if set, else
    ``hl-collector/collect.lock`` in ``%PROGRAMDATA%`` (Windows) or ``/var/tmp`` (macOS, Linux) -- the same
    file whichever folder a collector starts in and whoever starts it."""
    override = os.environ.get(LOCK_ENV)
    if override:
        return Path(override)
    shared = Path(os.environ.get("PROGRAMDATA") or r"C:\ProgramData") if os.name == "nt" else Path("/var/tmp")
    return shared / "hl-collector" / LOCK_NAME


def _utc_day() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


class DailyFileHandler(logging.FileHandler):
    """Log file per UTC day without renaming open files (a rename fails on Windows while another
    program, e.g. ``Get-Content -Wait``, has the file open). The first file is ``<base>.log``,
    later days ``<base>.<YYYY-MM-DD>.log``; of this run's dated files only the newest LOG_KEEP_DAYS are kept."""

    def __init__(self, path: Path) -> None:
        self._base = Path(path)
        self._day = _utc_day()
        super().__init__(self._base, encoding="utf-8")

    def emit(self, record: logging.LogRecord) -> None:
        day = _utc_day()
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
        for old in files[:-LOG_KEEP_DAYS] if len(files) > LOG_KEEP_DAYS else []:
            try:
                old.unlink()
            except OSError:
                pass


SELECTION_FLAGS = ("universe", "min_volume", "max_volume", "exclude")
_COIN_LIST = csv_list(what="coins")


def _ctx_coins(value: str) -> list[str] | None:
    """--ctx-coins: ``all`` is None (every perp of the run), otherwise a coin list."""
    return None if value.strip() == "all" else _COIN_LIST(value)


def add_collect_parser(subparsers) -> None:
    p = subparsers.add_parser("collect", help="collect block-level BBO + trades into MARKET_DATA_DATABASE_URL")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--coins", type=csv_list(what="coins"),
                       help="comma-separated perp names, case-sensitive; HIP-3 as dex:COIN (BTC,kPEPE,xyz:NVDA)")
    which.add_argument("--by-volume", type=number(int, lo=2), metavar="N",
                       help="pick N live perps spread evenly in log 24 h volume, most to least traded")
    p.add_argument("--universe", type=csv_list(UNIVERSES, "universes"),
                   help=f"with --by-volume: perps to pick from, subset of {','.join(UNIVERSES)} (default both)")
    p.add_argument("--min-volume", type=number(float, lo=0), metavar="USD",
                   help="with --by-volume: ignore perps with less 24 h notional volume")
    p.add_argument("--max-volume", type=number(float, lo=0), metavar="USD",
                   help="with --by-volume: ignore perps with more 24 h notional volume")
    p.add_argument("--exclude", type=csv_list(what="coins"), help="with --by-volume: perps never to pick")
    p.add_argument("--no-dashboard", action="store_true",
                   help="start with the terminal dashboard hidden (key d shows it)")
    p.add_argument("--status-file", default=DEFAULT_STATUS_FILE, metavar="PATH",
                   help=f"state file for `research.cli watch`, written every 2 s (default {DEFAULT_STATUS_FILE}; "
                        "'' disables)")
    when = p.add_mutually_exclusive_group(required=True)
    when.add_argument("--hours", type=number(float, lo=0, hi=MAX_HOURS, lo_open=True),
                      help=f"how long to collect (> 0, at most {MAX_HOURS:g} = 31 days)")
    when.add_argument("--until", type=utc_time, metavar="YYYY-MM-DDTHH:MM",
                      help="collect until this time (UTC unless it has an offset); a restart with the same "
                           "--until continues to the same end")
    p.add_argument("--min-free-gb", type=number(float, lo=0, lo_open=True), default=STOP_GB, metavar="GB",
                   help=f"stop the run cleanly when a guarded drive has less free space (default {STOP_GB:g}; "
                        "warns below four times this): raise it on a disk shared with other programs")
    p.add_argument("--channels", type=csv_list(DATA_CHANNELS, "channels"), default=list(DATA_CHANNELS),
                   help=f"subset of {','.join(DATA_CHANNELS)} (default all)")
    p.add_argument("--ctx-coins", type=_ctx_coins, metavar="COIN,...|all",
                   help="perps whose oracle/mark/funding context (activeAssetCtx) is stored; each must be a perp "
                        "of this run (default all)")
    p.add_argument("--selection-file", type=Path, metavar="PATH",
                   help="keep a campaign's coins across restarts: an existing file's coins are collected "
                        "(--coins/--by-volume ignored), otherwise the selection is written there")
    p.set_defaults(func=run_collect)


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
        used = [f"--{f.replace('_', '-')}" for f in SELECTION_FLAGS if getattr(args, f) is not None]
        if used:
            raise SystemExit(f"{', '.join(used)} only apply with --by-volume")
    elif args.min_volume is not None and args.max_volume is not None and args.min_volume > args.max_volume:
        raise SystemExit(f"--min-volume {args.min_volume:g} is above --max-volume {args.max_volume:g}")


def _check_ctx_channel(args) -> None:
    if args.ctx_coins is not None and ASSET_CTX_CHANNEL not in args.channels:
        raise SystemExit(f"--ctx-coins needs the {ASSET_CTX_CHANNEL} channel in --channels")


def _check_ctx_coins(args, coins: list[str]) -> None:
    if args.ctx_coins is None:
        return
    not_perps = [c for c in args.ctx_coins if c not in coins or is_spot(c)]
    if not_perps:
        raise SystemExit(f"--ctx-coins names coins that are not perps of this run: {', '.join(not_perps)}")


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


def _keep_volumes(rows: list[SelectionRow], stamp: str) -> str:
    """Write the run's own copy of its selection next to its log and return the run-notes entry by which `export`
    finds the volumes; "" when there are none, or the copy cannot be written (never a reason not to collect)."""
    if all(r.day_ntl_vlm is None for r in rows):
        return ""
    copy = LOG_DIR / f"selection_{stamp}.csv"
    try:
        write_selection(copy, rows)
    except OSError as exc:
        logger.warning("could not write %s (%s): exports of this run will not show the volumes at selection", copy, exc)
        return ""
    return f" volumes={copy.name}"


def _resolve_coins(args, client, stamp: str) -> tuple[list[str], str, bool]:
    """(coins to collect before stablecoin pairs, run-notes prefix, whether they came from an existing
    selection file). With --selection-file: an existing file wins over --coins/--by-volume; otherwise
    the fresh selection is validated strictly and only then written to it."""
    path = args.selection_file
    selected: list[tuple[str, str, float | None]]
    if path is not None and path.exists():
        try:
            rows = read_selection(path)
        except ValueError as exc:
            raise _ConfigError(str(exc)) from None
        logger.info("using %d coins from selection file %s (ignoring --coins/--by-volume)",
                    len(rows), path)
        return [r.coin for r in rows], f"selection_file={path.name}" + _keep_volumes(rows, stamp), True
    if args.by_volume is not None:
        picked, notes_prefix = _select_by_volume(args, client)
        selected = [(c.name, c.universe, c.day_ntl_vlm) for c in picked]
    else:
        notes_prefix = ""
        selected = [(c, kind_of(c), None) for c in args.coins]
        if path is not None:   # a typo must not become the campaign's coin list
            unknown, delisted = find_unavailable(client, [n for n, _, _ in selected])
            if unknown or delisted:
                raise _ConfigError(f"{describe_unavailable(unknown, delisted)} (selection file {path} not written)")
    selected_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [SelectionRow(n, u, v, selected_at) for n, u, v in selected]
    if path is not None:
        write_selection(path, rows)
        logger.info("wrote %d coins to selection file %s", len(selected), path)
    return [r.coin for r in rows], notes_prefix + _keep_volumes(rows, stamp), False


def run_collect(args) -> None:
    _check_selection_flags(args)
    _check_ctx_channel(args)
    url = db.market_database_url("collect into")   # fail before creating any file, engine or connection
    now = datetime.now(UTC)
    duration_s = _duration_s(args, now)
    stamp = now.strftime("%Y%m%dT%H%M%S")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = default_lock_path()
    lock = InstanceLock(lock_path)
    if not lock.acquire():
        raise SystemExit(f"another collector is already running on this machine ({lock_path} is locked "
                         "or cannot be opened); stop it first")
    try:
        _run_locked(args, url, duration_s, stamp)
    finally:
        lock.release()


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


def _run_locked(args, url: str, duration_s: float, stamp: str) -> None:
    console, handlers = _setup_logging(LOG_DIR / f"collect_{stamp}.log")
    ui = None
    low_disk = False
    events = None
    status_writer = None
    try:
        if args.until is not None:
            logger.info("collecting until %s UTC (%.1f h)", f"{args.until:%Y-%m-%d %H:%M}", duration_s / 3600)
        client = default_client(max_retries=5)
        coins, notes_prefix, from_file = _resolve_coins(args, client, stamp)
        _check_ctx_coins(args, coins)
        quotes, extra = NO_QUOTES, []
        if "bbo" in args.channels:
            # Coins priced in another stablecoin also need that stablecoin's USDC spot pair, so the
            # dashboard can show USDC prices. Stored prices stay raw; the pairs are ordinary rows.
            try:
                quotes = resolve_quotes(client, coins)
            except Exception as exc:  # noqa: BLE001 - display-only: never abort a collection for it
                logger.warning("stablecoin lookup failed (%s); collecting without USDC conversion pairs",
                               exc)
            extra = [p for p in quotes.pair_of.values() if p not in coins]
            for pair in extra:
                logger.info("also collecting %s (%s) to convert prices to USDC", quotes.label(pair), pair)
            if extra:
                coins = [*coins, *extra]
                notes_prefix = " ".join(filter(None, [notes_prefix, "stables=" + ",".join(
                    f"{stable}:{p}" for stable, p in quotes.pair_of.items() if p in extra)]))
        session_factory = db.session_factory(url, connect_args=db.DB_CONNECT_ARGS)
        guarded = [LOG_DIR]
        if make_url(url).host in LOCAL_DB_HOSTS:   # a remote server's disk is not ours to guard
            data_dir = _postgres_data_dir(session_factory.kw["bind"])
            if data_dir is not None:
                guarded.append(data_dir)
        disk_guard = DiskGuard(guarded, args.min_free_gb)
        if dashboard_supported(sys.stdout):
            # "i" opens the data overview: its own engine and API client, built when first opened.
            ui = TerminalDashboard(console, visible=not args.no_dashboard, quotes=quotes,
                                   inventory=InventoryView(make_loader(url, db.DB_CONNECT_ARGS)))
        if args.status_file:   # written headless too: `watch` draws the same dashboard from this file
            events = EventBuffer()   # recent WARNING+ lines for the file (the log file has them all)
            logging.getLogger().addHandler(events)
            status_writer = StatusFileWriter(args.status_file, events=events, quotes=quotes)
        # a restart skips coins delisted since the selection; a first start is strict
        asset_sync = functools.partial(sync_perp_assets, skip_unavailable=True) if from_file else sync_perp_assets
        collector = MarketDataCollector(
            coins, args.channels, session_factory, client,
            duration_s=duration_s,
            notes_prefix=notes_prefix,
            writer=BatchWriter(session_factory, quarantine_path=LOG_DIR / f"quarantine_{stamp}.jsonl",
                               spill_path=LOG_DIR / f"unwritten_{stamp}.jsonl"),
            ui=ui,
            ui_interval_s=0.2,   # key polling; the dashboard still redraws once a second
            bbo_only=extra,      # stablecoin pairs: the conversion needs their book only
            ctx_coins=args.ctx_coins,
            funding_client=funding_client(),
            disk_guard=disk_guard,
            status_writer=status_writer,
            asset_sync=asset_sync,
        )
        try:
            with keep_awake():
                run_id = collector.run()
            low_disk = collector.stopped_for_low_disk is True   # `is True`: stays False for test doubles
        except NoAvailableCoins as exc:
            if not from_file:
                raise
            raise _ConfigError(f"{exc} (selection file {args.selection_file})") from None
    except _ConfigError as exc:
        logger.error("configuration error (the supervisor retries in 15 min): %s", exc)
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
        logger.error("run %d stopped for low disk space; exiting with code %d (the supervisor retries in 15 min "
                     "and stops again until space is freed)", run_id, EXIT_DISK_LOW)
        raise SystemExit(EXIT_DISK_LOW)
