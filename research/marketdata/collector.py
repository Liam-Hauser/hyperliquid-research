"""Collector orchestrator for block-level Hyperliquid BBO + trades.

Single responsibility: wire the pieces together for one collection run --
asset sync, run/activity/connection bookkeeping (CollectionTracker), the
websocket client (on its own thread), message parsing, and row submission to
the BatchWriter -- then shut everything down in order (innermost first) when
the duration elapses, ``stop()`` is called, or Ctrl+C arrives.

Threads: ``run()`` blocks the calling (main) thread, which only waits and logs
status. Every websocket callback (``_on_connect`` / ``_on_subscribed`` /
``_on_message`` / ``_on_disconnect``) runs on the websocket thread. A third thread (``marketdata-funding``) fetches the
hourly funding history over REST and hands the rows to the writer; it never touches websocket state.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Collection
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import Table, select
from sqlalchemy.orm import Session, sessionmaker

from research.data.hl_market_client import HyperliquidMarketClient
from research.marketdata.assets import NoAvailableCoins, sync_perp_assets
from research.marketdata.coins import is_spot
from research.marketdata.diskguard import STOP_GB, DiskGuard
from research.marketdata.funding_sync import fetch_funding_rows
from research.marketdata.parsers import (
    ASSET_CTX_CHANNEL,
    CTX_VALUES,
    AssetCtxRecord,
    BboRecord,
    HyperliquidWsError,
    TradeRecord,
    parse_book_top,
    parse_message,
)
from research.marketdata.procstats import CpuMeter, rss_mb
from research.marketdata.schema import Asset, AssetCtx, Bbo, FundingRate, Trade
from research.marketdata.status_file import CoinSnapshot, CollectorSnapshot, StatusFileWriter
from research.marketdata.tracker import CollectionTracker, git_hash
from research.marketdata.units import Grid
from research.marketdata.writer import BatchWriter, WriterStats
from research.marketdata.ws_client import DisconnectInfo, HyperliquidWsClient
from research.timeutil import format_utc, now_ms

if TYPE_CHECKING:
    from research.marketdata.dashboard import TerminalDashboard

logger = logging.getLogger(__name__)

WS_JOIN_TIMEOUT_S = 30.0
WRITER_STOP_TIMEOUT_S = 60.0
# The main thread checks that the writer thread is alive at least this often.
WRITER_CHECK_INTERVAL_S = 5.0
# The main loop wakes every few seconds, so a gap this long between two wakes means the process was frozen.
SLEEP_GAP_S = 30.0
STATUS_EVERY_S = 60.0
# A (channel, coin) with no message for longer than this is reported stale.
STALE_WARN_S = 300.0
# Bookkeeping-write retry delays; the last one repeats until success or stop.
DB_RETRY_DELAYS_S = (1, 2, 5, 10, 30)
UNATTRIBUTED_LOG_INTERVAL_S = 60.0
FUNDING_JOIN_TIMEOUT_S = 5.0
# The exchange publishes an hour's funding shortly after the hour; the offset leaves it time to appear.
# Each fetch re-sends the last hours (the writer skips rows it has), so a missed cycle or a restart heals itself.
FUNDING_SYNC_OFFSET_S = 120
_HOUR_MS = 3_600_000
FUNDING_SYNC_LOOKBACK_MS = 6 * _HOUR_MS

_BBO_TABLE = cast(Table, Bbo.__table__)
_TRADE_TABLE = cast(Table, Trade.__table__)
_CTX_TABLE = cast(Table, AssetCtx.__table__)
_FUNDING_TABLE = cast(Table, FundingRate.__table__)
# The channel each parsed record type belongs to (an unknown type fails loudly instead of being taken for a trade).
_RECORD_CHANNEL = {BboRecord: "bbo", TradeRecord: "trades", AssetCtxRecord: ASSET_CTX_CHANNEL}

_PendingClose = tuple[int, DisconnectInfo, int, int, int]


def _message_coin(msg: dict) -> Any:
    """The coin a websocket message is about, for log lines ("?" if it can't be told)."""
    data = msg.get("data")
    if isinstance(data, dict):
        return data.get("coin", "?")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0].get("coin", "?")
    return "?"


def next_funding_sync_ms(now_ms: int) -> int:
    """The first moment strictly after ``now_ms`` that is FUNDING_SYNC_OFFSET_S past a UTC hour."""
    offset_ms = FUNDING_SYNC_OFFSET_S * 1000
    return (now_ms - offset_ms) // _HOUR_MS * _HOUR_MS + _HOUR_MS + offset_ms


# Hyperliquid's documented per-IP websocket subscription limit. Subscriptions over it would be
# rejected by the exchange yet still get a connection_subscriptions row: a silent gap. Refuse up front.
MAX_WS_SUBSCRIPTIONS = 1000


class MarketDataCollector:
    """Collect ``channels`` for ``coins`` for ``duration_s`` seconds.

    Trade annotation: ``best_bid_at_recv`` / ``best_ask_at_recv`` are the latest bbo of the same coin on
    the *same connection* when the trade arrived (it may already reflect the trade: use the bbo table for
    a pre-trade mid); ``mid_at_recv = (bid_px + ask_px) // 2`` when both exist. The first ``trades``
    message per (connection, coin) is the replay (~30 past trades re-sent on subscribe): its trades get None.
    Only message order is used, never exchange vs local clocks. Replays inside a reconnect gap are stored
    too, so estimators must drop the gap windows of ``coverage()``. ``connections.num_trades`` counts every trade
    received and handed to the writer on the connection, including replayed ones the database then drops as
    duplicates, so it can exceed the connection's rows in ``trades``.

    No unattributed rows: connection and subscription writes retry until they succeed or stop is set; a
    record with no recorded connection is dropped and counted, never stored with a NULL connection_id
    (nor on an unrequested channel). Closing a connection takes ownership of its id atomically (cleared
    before the DB call), so a hung ws-thread close and the shutdown fallback can never both close one
    row; a failed close is queued with its original ended_ms and retried.

    ``activeAssetCtx`` is subscribed for perps only (never spot pairs or ``bbo_only`` coins), and only for
    ``ctx_coins`` when given (None: every perp). A ctx record is stored when any field differs from the
    last stored one of its coin on the same connection; the first one per connection is always stored.

    With a ``funding_client`` (its own REST client: it is used from the funding thread only), every perp
    of the run (the coins above, whatever ``ctx_coins`` says) gets its hourly funding history fetched at
    start and then FUNDING_SYNC_OFFSET_S past each UTC hour. A failing coin is counted in
    ``funding_sync_errors`` and logged once per cycle (so is a coin whose rows were skipped because stop came
    first); it never ends the run. ``funding_client=None`` disables the funding sync.
    """

    def __init__(
        self,
        coins: list[str],
        channels: list[str],
        session_factory: sessionmaker[Session],
        market_client: HyperliquidMarketClient,
        *,
        duration_s: float,
        writer: BatchWriter,
        asset_sync: Callable[..., dict[str, int]] = sync_perp_assets,
        notes_prefix: str = "",
        bbo_only: Collection[str] = (),
        ctx_coins: Collection[str] | None = None,
        funding_client: HyperliquidMarketClient | None = None,
        ui: TerminalDashboard | None = None,
        ui_interval_s: float = 1.0,
        disk_guard: DiskGuard | None = None,
        status_writer: StatusFileWriter | None = None,
    ) -> None:
        if not coins:
            raise ValueError("no coins given")
        if not channels:
            raise ValueError("no channels given")
        self._coins = list(dict.fromkeys(coins))
        self._channels = list(channels)
        # coin -> the channels collected for it (stablecoin/USDC pairs in ``bbo_only`` get the book only)
        book_only = set(bbo_only)
        ctx_coins = None if ctx_coins is None else set(ctx_coins)
        self._allowed: dict[str, frozenset[str]] = {}
        self._perps = [c for c in self._coins if not is_spot(c) and c not in book_only]
        for c in self._coins:
            allowed = ["bbo"] if c in book_only and "bbo" in channels else channels
            if c not in self._perps or (ctx_coins is not None and c not in ctx_coins):
                allowed = [ch for ch in allowed if ch != ASSET_CTX_CHANNEL]
            self._allowed[c] = frozenset(allowed)
        total = sum(len(a) + ("bbo" in a) for a in self._allowed.values())   # + the l2Book seed per bbo coin
        if total > MAX_WS_SUBSCRIPTIONS:
            raise ValueError(
                f"{len(self._coins)} coins need {total} websocket subscriptions, over "
                f"Hyperliquid's limit of {MAX_WS_SUBSCRIPTIONS} subscriptions per IP"
            )
        self._session_factory = session_factory
        self._market_client = market_client
        self._funding_client = funding_client
        self.funding_sync_errors = 0       # coin fetches that failed this run (funding thread writes, anyone reads)
        self._funding_cycles_done = 0
        self._duration_s = duration_s
        self._tracker = CollectionTracker(session_factory)
        self._writer = writer
        self._asset_sync = asset_sync
        self._notes_prefix = notes_prefix
        self._disk_guard = disk_guard       # .check() -> "ok"|"warn"|"stop", .lowest_gb; None: unguarded
        self._disk_free_gb: float | None = None
        self._disk_stop_gb = disk_guard.stop_gb if disk_guard is not None else STOP_GB
        self.stopped_for_low_disk = False   # set when the disk guard ended the run (the CLI exits 4)
        self._ui = ui                      # optional live display: ui.tick(CollectorSnapshot)
        self._ui_interval_s = ui_interval_s
        # Headless live view: .maybe_write(snapshot_fn, now) every loop tick (it decides when a
        # write is due); the status tick hands it this process's cpu/memory via .set_process(cpu, rss_mb).
        self._status_writer = status_writer
        self._coin_bbo: dict[str, int] = {}
        self._coin_trades: dict[str, int] = {}
        self._started_ms: int | None = None
        self._wait_start: float | None = None   # monotonic; the duration counts from here
        self._connected_since_ms: int | None = None
        self._down_since_ms: int | None = None
        self._outages = 0
        self._outage_ms = 0

        self._stop = threading.Event()
        self._started = False
        self._ws: HyperliquidWsClient | None = None
        self._ws_exc: BaseException | None = None

        self._run_id: int | None = None
        self._coin_ids: dict[str, int] = {}
        self._grids: dict[str, Grid] = {}   # coin -> price/size grid, from the synced assets rows
        # Per-connection state; touched only on the ws thread except where noted.
        self._conn_lock = threading.Lock()
        self._connection_id: int | None = None  # read by the status log / shutdown
        self._num_packets = 0
        self._num_trades = 0
        self._trades_seen: set[str] = set()  # coins with a trades message on this connection
        self._book_seeded: set[str] = set()  # coins whose l2Book seed was taken on this connection
        self._bad_book_logged = False
        self._malformed = 0                       # unparseable messages dropped (shown on the dashboard)
        self._malformed_logged: set[Any] = set()
        self._latest_bbo: dict[str, BboRecord] = {}
        self._last_ctx: dict[str, AssetCtxRecord] = {}   # last STORED ctx per coin on this connection
        self._ctx_rows = 0                        # ctx rows submitted this run
        self._ctx_skipped = 0                     # unchanged ctx messages not stored
        self._last_msg_ms: dict[tuple[str, str], int] = {}  # read by the status tick
        # Main thread only (the status tick): (channel, coin) pairs currently reported stale, mapped
        # to the last-message time seen when the spell was logged (so a later message is detectable).
        self._stale: dict[tuple[str, str], int] = {}
        self._cpu = CpuMeter()     # CPU% is measured between status ticks
        self._unknown_coins_logged: set[str] = set()
        self._unrequested_logged: set[tuple[str, str]] = set()  # (channel, coin)
        self._pending_closes: list[_PendingClose] = []  # guarded by _conn_lock
        self._dropped_unattributed = 0  # read by the status log
        self._last_unattributed_log = float("-inf")
        self._writer_dead = False
        self._status_failures_logged: set[str] = set()   # status-tick parts whose failure was logged

    # -- public ------------------------------------------------------------

    def stop(self) -> None:
        """Ask ``run()`` to shut down (thread-safe)."""
        self._stop.set()

    def run(self) -> int:
        """Collect until the duration elapses, ``stop()``, or Ctrl+C; return the run id."""
        if self._started:
            raise RuntimeError("MarketDataCollector.run() can only be called once")
        self._started = True

        now = now_ms()
        self._started_ms = now
        # Fails (naming the coin) before any run row or websocket exists.
        with self._session_factory() as session:
            self._coin_ids = self._asset_sync(session, self._market_client, self._coins, now)
            rows = session.execute(select(Asset.name, Asset.sz_decimals, Asset.asset_type)
                                   .where(Asset.id.in_(list(self._coin_ids.values())))).all()
            self._grids = {name: Grid(sz_decimals, asset_type == "spot") for name, sz_decimals, asset_type in rows}
            session.commit()
        missing = [c for c in self._coins if c not in self._coin_ids]
        if missing:   # an asset_sync that skips unavailable coins (e.g. delisted since the last start)
            logger.warning("dropping %d coin(s) the asset sync did not return: %s",
                           len(missing), ", ".join(missing))
            self._coins = [c for c in self._coins if c in self._coin_ids]
            self._perps = [c for c in self._perps if c in self._coin_ids]
            if not self._coins:
                raise NoAvailableCoins(f"no coins left to collect: {', '.join(missing)}")

        notes = f"coins={','.join(self._coins)} channels={','.join(self._channels)}"
        if self._notes_prefix:
            notes = f"{self._notes_prefix} {notes}"
        try:   # runs a crashed process left open would block exports of any later range
            self._tracker.close_stale(now)
        except Exception:   # housekeeping only: never prevent a collection
            logger.exception("closing stale runs failed; collecting anyway")
        run_id: int | None = None
        failed = False
        writer_started = False
        ws_thread: threading.Thread | None = None
        funding_thread: threading.Thread | None = None
        try:
            run_id = self._tracker.start_run(now, notes, git_hash())
            self._run_id = run_id
            logger.info("run %d started: %s", run_id, notes)
            for coin in self._coins:
                self._tracker.start_activity(run_id, self._coin_ids[coin], now)
            self._writer.start()
            writer_started = True
            self._check_disk()   # before any subscription: starting below the stop threshold ends at once
            if not self.stopped_for_low_disk:
                self._ws = HyperliquidWsClient(
                    on_message=self._on_message,
                    on_connect=self._on_connect,
                    on_subscribed=self._on_subscribed,
                    on_disconnect=self._on_disconnect,
                )
                for channel in self._channels:
                    for coin in self._coins:
                        if channel not in self._allowed[coin]:
                            continue
                        self._ws.subscribe(channel, coin)
                        # Staleness clock starts at subscribe time, so a channel that
                        # never delivers anything is still caught.
                        self._last_msg_ms[(channel, coin)] = now_ms()
                if "bbo" in self._channels:
                    # The bbo channel only sends on a change -- nothing on subscribe -- so a quiet book
                    # would have no known state until its first change. One l2Book seed per
                    # (connection, coin), sent after the bbo subscription, seeds it (_on_book_seed).
                    for coin in self._coins:
                        self._ws.subscribe_seed("l2Book", coin)
                ws_thread = threading.Thread(target=self._ws_main, name="marketdata-ws", daemon=True)
                ws_thread.start()
                if self._funding_client is not None:
                    funding_thread = threading.Thread(target=self._funding_main, name="marketdata-funding", daemon=True)
                    funding_thread.start()
            self._wait()
            if self._ws_exc is not None:
                raise self._ws_exc
        except KeyboardInterrupt:
            if run_id is None:
                raise  # no run row yet: nothing to close
            logger.info("interrupted during startup; shutting down")
        except BaseException:
            failed = True
            raise
        finally:
            if run_id is not None:
                self._shutdown(run_id, failed, writer_started, ws_thread, funding_thread)
        return run_id

    # -- main thread ---------------------------------------------------------

    def _ws_main(self) -> None:
        assert self._ws is not None   # run() builds it before starting this thread
        try:
            self._ws.run(self._stop)
        except BaseException as exc:   # handed to the main thread
            logger.exception("websocket thread crashed")
            self._ws_exc = exc
        finally:
            self._stop.set()

    # -- funding thread ------------------------------------------------------------

    def _funding_main(self) -> None:
        """Sync at start, then every hour, until stop. Never raises: a cycle's failures are counted."""
        due_ms = now_ms()
        while not self._stop.is_set():
            now = now_ms()
            if now >= due_ms:
                try:
                    self._sync_funding_once(now)
                except Exception:   # the thread must outlive any bug in a cycle
                    logger.exception("funding sync cycle failed; retrying next hour")
                due_ms = next_funding_sync_ms(now)
            if self._stop.wait(max(0.0, (due_ms - now_ms()) / 1000)):
                return

    def _sync_funding_once(self, end_ms: int) -> None:
        """Fetch the last FUNDING_SYNC_LOOKBACK_MS of every perp and submit the rows (re-sent rows are
        skipped by the unique (coin_id, server_time)). One log line for the cycle's failures."""
        failed: list[str] = []
        first_exc: Exception | None = None
        rows = 0
        interrupted = False
        for coin in self._perps:
            if self._stop.is_set():
                interrupted = True
                break
            try:
                coin_rows = fetch_funding_rows(self._funding_client, coin, self._coin_ids[coin],
                                               end_ms - FUNDING_SYNC_LOOKBACK_MS, end_ms)
                if self._stop.is_set():   # the writer is about to stop: a row queued now could be lost silently
                    interrupted = True
                    self.funding_sync_errors += 1
                    failed.append(coin)
                    break
                for row in coin_rows:
                    self._writer.submit(_FUNDING_TABLE, row)
                rows += len(coin_rows)
            except Exception as exc:  # noqa: BLE001 - funding is a side channel: never end the run
                self.funding_sync_errors += 1
                failed.append(coin)
                first_exc = first_exc or exc
        if failed:
            logger.warning("funding sync: %d of %d coins failed (%s)%s", len(failed), len(self._perps),
                           ", ".join(failed[:5]), "" if interrupted else "; retried next hour", exc_info=first_exc)
        if interrupted:
            logger.info("funding sync interrupted by stop after %d rows", rows)
            return
        logger.info("funding sync: %d rows from %d coins", rows, len(self._perps) - len(failed))
        self._funding_cycles_done += 1

    def snapshot(self) -> CollectorSnapshot:
        """A display snapshot; reads plain counters without locks (any thread, any time)."""
        latest = dict(self._latest_bbo)
        last: dict[str, int] = {}
        for (_channel, coin), t in list(self._last_msg_ms.items()):   # one pass: linear in coins
            if t > last.get(coin, -1):
                last[coin] = t
        coins = []
        for coin in self._coins:
            b = latest.get(coin)
            coins.append(CoinSnapshot(coin, b.bid_px if b else None, b.ask_px if b else None,
                                      self._coin_bbo.get(coin, 0), self._coin_trades.get(coin, 0),
                                      last.get(coin)))
        ws = self._ws
        return CollectorSnapshot(
            run_id=self._run_id, now_ms=now_ms(), started_ms=self._started_ms,
            elapsed_s=(time.monotonic() - self._wait_start) if self._wait_start is not None else 0.0,
            duration_s=self._duration_s, connected=self._connection_id is not None,
            connected_since_ms=self._connected_since_ms, down_since_ms=self._down_since_ms,
            reconnects=ws.reconnect_count if ws is not None else 0, outages=self._outages,
            outage_ms=self._outage_ms, writer=self._writer.stats(),
            dropped_unattributed=self._dropped_unattributed, coins=coins, malformed=self._malformed,
            ctx_rows=self._ctx_rows, disk_free_gb=self._disk_free_gb, disk_stop_gb=self._disk_stop_gb,
        )

    def _tick_ui(self) -> None:
        if self._ui is None:
            return
        try:
            self._ui.tick(self.snapshot)   # the ui builds the snapshot only when it draws
        except Exception:   # a display bug must never stop collection
            # Close it rather than leave a frozen frame that looks live over a muted console.
            self._close_ui()
            self._ui = None
            logger.exception("dashboard update failed and was closed; collection continues")

    def _write_status_file(self) -> None:
        if self._status_writer is None:
            return
        try:
            self._status_writer.maybe_write(self.snapshot, time.monotonic())
        except Exception:   # the status file must never stop collection
            logger.exception("status file update failed and was disabled; collection continues")
            self._status_writer = None

    def _wait(self) -> None:
        """Block until stop or the duration elapses, logging status periodically."""
        start = time.monotonic()
        self._wait_start = start
        deadline = start + self._duration_s
        next_status = start + STATUS_EVERY_S
        next_ui = start if self._ui is not None else float("inf")
        last_tick = (start, dict(self._writer.stats().written))
        last_wake, last_wall_ms = start, now_ms()
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if now >= deadline:
                    logger.info("duration of %g s elapsed; shutting down", self._duration_s)
                    break
                if now >= next_ui:
                    self._tick_ui()
                    next_ui = now + self._ui_interval_s if self._ui is not None else float("inf")
                self._write_status_file()
                wake = min(deadline, next_status, next_ui, now + self._tick_s())
                if self._stop.wait(max(0.0, wake - now)):
                    break
                now, wall_ms = time.monotonic(), now_ms()
                # Either clock may or may not count the time a suspended machine was gone: take the larger gap.
                gap_s = max(now - last_wake, (wall_ms - last_wall_ms) / 1000)
                if gap_s > SLEEP_GAP_S:
                    self._log_sleep_gap(gap_s, last_wall_ms, wall_ms)
                    if now >= next_status:   # missed ticks are not replayed: the next one is the first after now
                        next_status += STATUS_EVERY_S * ((now - next_status) // STATUS_EVERY_S + 1)
                last_wake, last_wall_ms = now, wall_ms
                if now >= next_status:
                    last_tick = self._log_status(last_tick)
                    next_status += STATUS_EVERY_S
                elif not self._check_writer(self._writer.stats()):
                    break
        except KeyboardInterrupt:
            logger.info("interrupted; shutting down")
        finally:
            self._stop.set()
            self._close_ui()  # restore the terminal so the shutdown log is visible

    @staticmethod
    def _log_sleep_gap(gap_s: float, start_ms: int, end_ms: int) -> None:
        # A stall of the main thread alone also lands here while data keeps flowing: "may be missing".
        logger.warning("system was asleep or frozen for %dh%02dm (%s -> %s UTC); data in that window may be missing",
                       gap_s // 3600, gap_s % 3600 // 60, format_utc(start_ms), format_utc(end_ms, "%H:%M:%S"))

    def _tick_s(self) -> float:
        """Longest sleep between loop iterations: the writer check, or the status file's period."""
        every = self._status_writer.every_s if self._status_writer is not None else 0
        return min(WRITER_CHECK_INTERVAL_S, every / 2) if every > 0 else WRITER_CHECK_INTERVAL_S

    def _close_ui(self) -> None:
        if self._ui is None:
            return
        try:
            self._ui.close()
        except Exception:
            logger.exception("dashboard close failed")

    def _check_writer(self, stats: WriterStats) -> bool:
        """False (after logging ERROR and setting stop) if the writer thread died."""
        if stats.alive:
            return True
        if not self._writer_dead:
            self._writer_dead = True
            logger.error(
                "batch writer thread is not alive (%d rows unwritten); stopping the run",
                stats.queued,
            )
        self._stop.set()
        return False

    def _log_status(self, last_tick: tuple[float, dict[str, int]]) -> tuple[float, dict[str, int]]:
        """Status tick: the status line, the staleness check and the disk check, each guarded like the
        status file -- a failure is logged once per part and never ends the run (the other parts still run)."""
        result = (time.monotonic(), last_tick[1])
        try:
            result = self._log_status_line(last_tick)
        except Exception:  # noqa: BLE001 - a status line bug must never stop collection
            self._log_status_failure("status line")
        try:
            self._log_staleness()
        except Exception:  # noqa: BLE001 - same: log once, carry on
            self._log_status_failure("staleness check")
        self._check_disk()   # guards itself
        return result

    def _log_status_failure(self, part: str) -> None:
        if part in self._status_failures_logged:
            return
        self._status_failures_logged.add(part)
        logger.exception("status tick: %s failed; collection continues (logged once)", part)

    def _log_status_line(self, last_tick: tuple[float, dict[str, int]]) -> tuple[float, dict[str, int]]:
        then, written_before = last_tick
        now = time.monotonic()
        stats = self._writer.stats()
        self._check_writer(stats)
        written = stats.written
        elapsed = max(now - then, 1e-9)
        rates = " ".join(
            f"{table}={(written.get(table, 0) - written_before.get(table, 0)) / elapsed:.1f}/s"
            for table in (Bbo.__tablename__, Trade.__tablename__, AssetCtx.__tablename__)
        )
        cpu_pct = self._cpu.percent()
        mem = rss_mb()
        assert self._ws is not None   # the status tick only runs once run() built it
        logger.info(
            "status: %s ctx_skipped=%d funding_cycles=%d funding_errors=%d queued=%d quarantined=%d dropped_unattributed=%d "
            "reconnects=%d connection_id=%s cpu=%.1f%% mem=%s",
            rates,
            self._ctx_skipped,
            self._funding_cycles_done,
            self.funding_sync_errors,
            stats.queued,
            stats.quarantined,
            self._dropped_unattributed,
            self._ws.reconnect_count,
            self._connection_id,
            cpu_pct,
            f"{mem:.0f}MB" if mem is not None else "?",
        )
        if self._status_writer is not None:   # `watch` shows the collector's own cpu/memory
            self._status_writer.set_process(cpu_pct, mem)
        return now, written

    def _check_disk(self) -> None:
        """Status tick: ask the disk guard; "stop" ends the run cleanly (a broken guard is ignored)."""
        if self._disk_guard is None:
            return
        try:
            verdict = self._disk_guard.check()
            free = self._disk_guard.lowest_gb
            self._disk_free_gb = float(free) if free is not None else None
        except Exception:   # a guard bug must never stop collection
            logger.exception("disk guard check failed; ignoring it this tick")
            self._disk_free_gb = None
            return
        if verdict == "stop":
            logger.error("low disk space (%s GB free); stopping the run cleanly",
                         f"{self._disk_free_gb:.1f}" if self._disk_free_gb is not None else "?")
            self.stopped_for_low_disk = True
            self._stop.set()

    def _log_staleness(self) -> None:
        """One WARNING when a (channel, coin) goes quiet, one INFO when it speaks again.

        Called from the status tick (main thread). A pair is reported stale once per quiet spell,
        however many ticks it lasts. The ``resumed`` line comes on the first tick after a message
        arrived; its ``s`` is the length of the gap: from the last message before the silence to
        the first one after it. A pair that spoke and went quiet again between two ticks logs
        resumed and then a fresh stale warning.
        """
        checked_ms = now_ms()
        for key, last_ms in list(self._last_msg_ms.items()):
            channel, coin = key
            was_stale_at = self._stale.get(key)
            if was_stale_at is not None and last_ms != was_stale_at:
                del self._stale[key]
                logger.info(
                    "resumed: %s for %s after %.0f s quiet", channel, coin, (last_ms - was_stale_at) / 1000
                )
                was_stale_at = None
            age_ms = checked_ms - last_ms
            if age_ms > STALE_WARN_S * 1000 and was_stale_at is None:
                self._stale[key] = last_ms
                logger.warning("stale: no %s message for %s in %.0f s", channel, coin, age_ms / 1000)

    def _shutdown(
        self,
        run_id: int,
        failed: bool,
        writer_started: bool,
        ws_thread: threading.Thread | None,
        funding_thread: threading.Thread | None,
    ) -> None:
        """Close innermost to outermost; every step runs exactly once.

        Each step catches BaseException (a second Ctrl+C included): the first
        failure is remembered, the run ends 'error', the remaining steps still
        run, and the failure is re-raised at the end -- unless ``failed`` (an
        exception is already propagating out of ``run()``, which is not masked).
        """
        self._stop.set()
        reason = "error" if failed or self._writer_dead else "shutdown"
        first_exc: BaseException | None = None

        def step(name: str, fn: Callable[[], Any]) -> None:
            nonlocal reason, first_exc
            try:
                fn()
            except BaseException as exc:   # finish shutdown, re-raise below
                logger.exception("shutdown step '%s' failed", name)
                reason = "error"
                first_exc = first_exc or exc

        if funding_thread is not None:
            step("join funding thread", lambda: self._join_funding(funding_thread))
        if ws_thread is not None:
            step("join websocket thread", lambda: self._join_ws(ws_thread))
        # The ws thread may have failed after run() stopped waiting on it.
        ws_exc = self._ws_exc
        if not failed and ws_exc is not None:
            reason = "error"
            first_exc = first_exc or ws_exc

        def close_connections() -> None:
            nonlocal reason
            if not self._close_remaining_connections():
                reason = "error"  # logged, not raised: the collected data is intact

        step("close connections", close_connections)
        if writer_started:
            step("stop writer", lambda: self._writer.stop(WRITER_STOP_TIMEOUT_S))
        end_ms = now_ms()
        step("end activities", lambda: self._tracker.end_activities(run_id, end_ms))
        step("end run", lambda: self._tracker.end_run(run_id, end_ms, reason))
        logger.info("run %d ended: %s", run_id, reason)

        if first_exc is not None and not failed:
            raise first_exc

    @staticmethod
    def _join_ws(ws_thread: threading.Thread) -> None:
        ws_thread.join(WS_JOIN_TIMEOUT_S)
        if ws_thread.is_alive():
            logger.error("websocket thread did not exit within %g s", WS_JOIN_TIMEOUT_S)

    @staticmethod
    def _join_funding(funding_thread: threading.Thread) -> None:
        # shortcut: the client's pacing sleep and 90 s HTTP timeout cannot be interrupted, so a stop during a
        # request costs this join plus a warning; upgrade (an interruptible client) when shutdown latency matters.
        funding_thread.join(FUNDING_JOIN_TIMEOUT_S)
        if funding_thread.is_alive():   # stuck in a REST call; it is a daemon and its late submit is refused
            logger.warning("funding thread did not exit within %g s", FUNDING_JOIN_TIMEOUT_S)

    def _close_remaining_connections(self) -> bool:
        """Last retry of failed closes, then close a connection the ws thread left open.

        Returns False (after logging ERROR naming the ids) if any row stays open.
        """
        self._retry_pending_closes()
        # Normally the ws thread's own shutdown path closed the connection; if it
        # crashed or hung before closing, close it here so no row is left open
        # (a no-op if the ws thread already took ownership of the close).
        self._close_connection(
            DisconnectInfo("shutdown", "us", "closed by collector shutdown", None)
        )
        with self._conn_lock:
            unclosed = [pending[0] for pending in self._pending_closes]
        if unclosed:
            logger.error("could not close connection rows %s", unclosed)
            return False
        return True

    # -- ws thread callbacks ---------------------------------------------------

    def _retry_db(self, name: str, fn: Callable[[], Any]) -> Any:
        """Call fn until it succeeds; None if stop is set first."""
        attempt = 0
        while True:
            try:
                return fn()
            except Exception:
                delay = DB_RETRY_DELAYS_S[min(attempt, len(DB_RETRY_DELAYS_S) - 1)]
                attempt += 1
                logger.exception("%s failed (attempt %d); retrying in %ss", name, attempt, delay)
            if self._stop.wait(delay):
                return None

    def _on_connect(self, ms: int) -> None:
        if self._down_since_ms is not None:
            self._outages += 1
            self._outage_ms += max(0, ms - self._down_since_ms)
            self._down_since_ms = None
        self._connected_since_ms = ms
        # Reset per-connection state whether or not the open below succeeds.
        with self._conn_lock:
            self._connection_id = None
            self._num_packets = 0
            self._num_trades = 0
            self._trades_seen.clear()
            self._book_seeded.clear()
            self._latest_bbo.clear()
            self._last_ctx.clear()   # a connection's first ctx message is always stored: never compare across connections
        self._retry_pending_closes()
        run_id = self._run_id
        assert run_id is not None   # run() records the run before it starts the websocket
        connection_id = self._retry_db("open_connection", lambda: self._tracker.open_connection(run_id, ms))
        if connection_id is None:
            logger.warning("stopped before the connection row could be recorded")
            return
        with self._conn_lock:
            self._connection_id = connection_id

    def _on_subscribed(self, channel: str, coin: str, ms: int) -> None:
        connection_id = self._connection_id
        if connection_id is None:
            return
        coin_id = self._coin_ids[coin]
        self._retry_db(
            "add_subscription",
            lambda: self._tracker.add_subscription(connection_id, coin_id, channel, ms),
        )

    def _on_message(self, msg: dict, recv_ms: int) -> None:
        self._num_packets += 1
        if msg.get("channel") == "l2Book":
            self._on_book_seed(msg, recv_ms)
            return
        try:
            records = parse_message(msg, self._grids)
        except HyperliquidWsError as exc:
            logger.error("exchange error message: %s", exc)
            return
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:   # decimal errors are Arithmetic
            # A malformed message is dropped (never stored half-parsed); say which coin, once per coin.
            self._malformed += 1
            coin = _message_coin(msg)
            if coin not in self._malformed_logged:
                self._malformed_logged.add(coin)
                logger.error("dropping unparseable %s message for %s: %s (logged once per coin)",
                             msg.get("channel"), coin, exc)
            return
        connection_id = self._connection_id  # one id for the whole message
        replayed_coins: set[str] = set()
        for record in records:
            coin_id = self._coin_ids.get(record.coin)
            if coin_id is None:
                if record.coin not in self._unknown_coins_logged:
                    self._unknown_coins_logged.add(record.coin)
                    logger.warning("dropping messages for unrequested coin %s", record.coin)
                continue
            channel = _RECORD_CHANNEL[type(record)]
            if channel not in self._allowed[record.coin]:
                # Never store data outside coverage(): no subscription row backs it.
                if (channel, record.coin) not in self._unrequested_logged:
                    self._unrequested_logged.add((channel, record.coin))
                    logger.warning(
                        "dropping %s messages for %s: unrequested channel", channel, record.coin
                    )
                continue
            if connection_id is None:
                self._drop_unattributed()
                continue
            self._last_msg_ms[(channel, record.coin)] = recv_ms
            if isinstance(record, AssetCtxRecord):
                self._store_ctx(record, coin_id, connection_id, recv_ms)
            elif isinstance(record, BboRecord):
                self._coin_bbo[record.coin] = self._coin_bbo.get(record.coin, 0) + 1
                self._latest_bbo[record.coin] = record
                self._writer.submit(
                    _BBO_TABLE, self._bbo_row(record, coin_id, connection_id, recv_ms)
                )
            else:
                self._num_trades += 1
                # The first trades message per (connection, coin) is the replay.
                if record.coin not in self._trades_seen:
                    self._trades_seen.add(record.coin)
                    replayed_coins.add(record.coin)
                if record.coin not in replayed_coins:   # live trades only: replays would inflate the rate
                    self._coin_trades[record.coin] = self._coin_trades.get(record.coin, 0) + 1
                row = self._trade_row(
                    record, coin_id, connection_id, recv_ms, record.coin in replayed_coins
                )
                self._writer.submit(_TRADE_TABLE, row)

    def _store_ctx(self, rec: AssetCtxRecord, coin_id: int, connection_id: int, recv_ms: int) -> None:
        if self._last_ctx.get(rec.coin) == rec:
            self._ctx_skipped += 1
            return
        self._last_ctx[rec.coin] = rec
        self._ctx_rows += 1
        self._writer.submit(_CTX_TABLE, self._ctx_row(rec, coin_id, connection_id, recv_ms))

    def _on_book_seed(self, msg: dict, recv_ms: int) -> None:
        """Store the first l2Book per (connection, coin) as a bbo row (the starting book state),
        then unsubscribe l2Book on this connection; later l2Book messages are ignored."""
        data = msg.get("data")
        coin = data.get("coin") if isinstance(data, dict) else None
        if not isinstance(coin, str):
            return
        coin_id = self._coin_ids.get(coin)
        if coin_id is None or "bbo" not in self._allowed.get(coin, ()) or coin in self._book_seeded:
            return
        # Mark and unsubscribe before parsing: a malformed seed must not leave the
        # (heavy) l2Book stream subscribed, raising on every block, for the whole run.
        self._book_seeded.add(coin)
        assert self._ws is not None   # this message came from it
        self._ws.unsubscribe_current("l2Book", coin)
        try:
            record = parse_book_top(msg, self._grids)
        except Exception:   # one bad message: no seed row, carry on
            if not self._bad_book_logged:
                self._bad_book_logged = True
                logger.exception("malformed l2Book seed for %s; no starting bbo row", coin)
            return
        connection_id = self._connection_id
        if connection_id is None:
            self._drop_unattributed()
            return
        latest = self._latest_bbo.get(record.coin)
        if latest is None or record.server_time >= latest.server_time:
            self._latest_bbo[record.coin] = record   # never replace a newer bbo with an older seed
        self._coin_bbo[record.coin] = self._coin_bbo.get(record.coin, 0) + 1
        self._writer.submit(_BBO_TABLE, self._bbo_row(record, coin_id, connection_id, recv_ms))

    def _drop_unattributed(self) -> None:
        self._dropped_unattributed += 1
        now = time.monotonic()
        if now - self._last_unattributed_log >= UNATTRIBUTED_LOG_INTERVAL_S:
            self._last_unattributed_log = now
            logger.error(
                "dropping records with no recorded connection (%d so far)",
                self._dropped_unattributed,
            )

    def _on_disconnect(self, info: DisconnectInfo) -> None:
        self._connected_since_ms = None
        if info.reason != "shutdown":
            self._down_since_ms = info.last_packet_ms or now_ms()
        self._close_connection(info)

    def _close_connection(self, info: DisconnectInfo) -> None:
        """Close the current connection row (ws thread, or main thread at shutdown).

        Ownership is taken atomically: under the lock the id is read and
        ``_connection_id`` cleared *before* the DB call, so exactly one caller
        closes a given row. If the close fails it is queued in
        ``_pending_closes`` (original ended_ms and counters kept), so the id is
        never lost.
        """
        with self._conn_lock:
            connection_id = self._connection_id
            if connection_id is None:
                return
            self._connection_id = None
            self._latest_bbo.clear()
            num_packets, num_trades = self._num_packets, self._num_trades
        ended_ms = info.last_packet_ms or now_ms()
        try:
            self._tracker.close_connection(connection_id, info, ended_ms, num_packets, num_trades)
        except Exception:
            logger.exception("close_connection(%d) failed; will retry", connection_id)
            with self._conn_lock:
                self._pending_closes.append(
                    (connection_id, info, ended_ms, num_packets, num_trades)
                )

    def _retry_pending_closes(self) -> None:
        """One attempt at each previously failed close; failures stay queued."""
        with self._conn_lock:
            pending, self._pending_closes = self._pending_closes, []
        still: list[_PendingClose] = []
        for item in pending:
            try:
                self._tracker.close_connection(*item)
            except Exception:
                logger.exception("retry of close_connection(%d) failed", item[0])
                still.append(item)
        if still:
            with self._conn_lock:
                self._pending_closes[:0] = still

    # -- rows ------------------------------------------------------------------

    @staticmethod
    def _bbo_row(
        rec: BboRecord, coin_id: int, connection_id: int, recv_ms: int
    ) -> dict[str, Any]:
        return {
            "coin_id": coin_id,
            "connection_id": connection_id,
            "server_time": rec.server_time,
            "local_recv_time": recv_ms,
            "bid_px": rec.bid_px,
            "bid_sz": rec.bid_sz,
            "bid_n": rec.bid_n,
            "ask_px": rec.ask_px,
            "ask_sz": rec.ask_sz,
            "ask_n": rec.ask_n,
        }

    @staticmethod
    def _ctx_row(rec: AssetCtxRecord, coin_id: int, connection_id: int, recv_ms: int) -> dict[str, Any]:
        return {"coin_id": coin_id, "connection_id": connection_id, "local_recv_time": recv_ms,
                **{name: getattr(rec, name) for name in CTX_VALUES}}

    def _trade_row(
        self,
        rec: TradeRecord,
        coin_id: int,
        connection_id: int,
        recv_ms: int,
        is_replay: bool,
    ) -> dict[str, Any]:
        best_bid = best_ask = mid = None
        book = self._latest_bbo.get(rec.coin)
        if book is not None and not is_replay:
            best_bid, best_ask = book.bid_px, book.ask_px
            if best_bid is not None and best_ask is not None:
                mid = (best_bid + best_ask) // 2
        return {
            "coin_id": coin_id,
            "connection_id": connection_id,
            "tid": rec.tid,
            "server_time": rec.server_time,
            "local_recv_time": recv_ms,
            "side": rec.side,
            "px": rec.px,
            "sz": rec.sz,
            "hash": rec.hash,
            "buyer": rec.buyer,
            "seller": rec.seller,
            "mid_at_recv": mid,
            "best_bid_at_recv": best_bid,
            "best_ask_at_recv": best_ask,
        }
