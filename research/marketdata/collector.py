"""Collector orchestrator for block-level Hyperliquid BBO + trades.

Single responsibility: wire the pieces together for one collection run --
asset sync, run/activity/connection bookkeeping (CollectionTracker), the
websocket client (on its own thread), message parsing, and row submission to
the BatchWriter -- then shut everything down in order (innermost first) when
the duration elapses, ``stop()`` is called, or Ctrl+C arrives.

Threads: ``run()`` blocks the calling (main) thread, which only waits and logs
status. Every websocket callback (``_on_connect`` / ``_on_subscribed`` /
``_on_message`` / ``_on_disconnect``) runs on the websocket thread.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from research.marketdata.assets import sync_perp_assets
from research.marketdata.parsers import (
    DATA_CHANNELS,
    BboRecord,
    HyperliquidWsError,
    TradeRecord,
    parse_message,
)
from research.marketdata.schema import Bbo, Trade
from research.marketdata.tracker import CollectionTracker, git_hash
from research.marketdata.writer import BatchWriter
from research.marketdata.ws_client import DisconnectInfo, HyperliquidWsClient

logger = logging.getLogger(__name__)

WS_JOIN_TIMEOUT_S = 30.0
WRITER_STOP_TIMEOUT_S = 60.0

_BBO_TABLE = Bbo.__table__
_TRADE_TABLE = Trade.__table__


def _epoch_ms() -> int:
    return time.time_ns() // 1_000_000


class MarketDataCollector:
    """Collect ``channels`` for ``coins`` for ``duration_s`` seconds.

    Trade annotation: ``best_bid_at_recv`` / ``best_ask_at_recv`` are the latest
    bbo of the same coin received on the *same connection*, and only for trades
    whose ``server_time`` is at or after the trades subscription time (the
    replayed snapshot trades get None). ``mid_at_recv = (bid_px + ask_px) // 2``,
    i.e. floored at the 10**8 fixed-point scale, and only when both sides exist.
    """

    def __init__(
        self,
        coins: list[str],
        channels: list[str],
        session_factory: Callable[[], Any],
        market_client: Any,
        *,
        duration_s: float,
        ws_client_factory: Callable[..., Any] = HyperliquidWsClient,
        tracker: Any = None,
        writer: Any = None,
        asset_sync: Callable[..., dict[str, int]] = sync_perp_assets,
        stale_warn_s: float = 300,
        status_every_s: float = 60,
        clock_ms: Callable[[], int] = _epoch_ms,
        quarantine_path: Any = None,
    ) -> None:
        unknown = [c for c in channels if c not in DATA_CHANNELS]
        if unknown:
            raise ValueError(
                f"unsupported channels: {', '.join(unknown)} "
                f"(supported: {', '.join(DATA_CHANNELS)})"
            )
        if not coins:
            raise ValueError("no coins given")
        if not channels:
            raise ValueError("no channels given")
        self._coins = list(coins)
        self._channels = list(channels)
        self._session_factory = session_factory
        self._market_client = market_client
        self._duration_s = duration_s
        self._ws_client_factory = ws_client_factory
        self._tracker = tracker if tracker is not None else CollectionTracker(session_factory)
        self._writer = (
            writer
            if writer is not None
            else BatchWriter(session_factory, quarantine_path=quarantine_path)
        )
        self._asset_sync = asset_sync
        self._stale_warn_ms = stale_warn_s * 1000
        self._status_every_s = status_every_s
        self._clock_ms = clock_ms

        self._stop = threading.Event()
        self._started = False
        self._ws: Any = None
        self._ws_exc: BaseException | None = None

        self._run_id: int | None = None
        self._coin_ids: dict[str, int] = {}
        # Per-connection state; touched only on the ws thread except where noted.
        self._conn_lock = threading.Lock()
        self._connection_id: int | None = None  # read by the status log
        self._num_packets = 0
        self._num_trades = 0
        self._sub_time: dict[tuple[str, str], int] = {}
        self._latest_bbo: dict[str, BboRecord] = {}
        self._last_msg_ms: dict[tuple[str, str], int] = {}  # read by the status tick
        self._unknown_coins_logged: set[str] = set()

    # -- public ------------------------------------------------------------

    def stop(self) -> None:
        """Ask ``run()`` to shut down (thread-safe)."""
        self._stop.set()

    def run(self) -> int:
        """Collect until the duration elapses, ``stop()``, or Ctrl+C; return the run id."""
        if self._started:
            raise RuntimeError("MarketDataCollector.run() can only be called once")
        self._started = True

        now = self._clock_ms()
        # Fails (naming the coin) before any run row or websocket exists.
        with self._session_factory() as session:
            self._coin_ids = self._asset_sync(session, self._market_client, self._coins, now)
            session.commit()

        notes = f"coins={','.join(self._coins)} channels={','.join(self._channels)}"
        run_id = self._tracker.start_run(now, notes, git_hash())
        self._run_id = run_id
        logger.info("run %d started: %s", run_id, notes)

        failed = False
        writer_started = False
        ws_thread: threading.Thread | None = None
        try:
            for coin in self._coins:
                self._tracker.start_activity(run_id, self._coin_ids[coin], now)
            self._writer.start()
            writer_started = True
            self._ws = self._ws_client_factory(
                on_message=self._on_message,
                on_connect=self._on_connect,
                on_subscribed=self._on_subscribed,
                on_disconnect=self._on_disconnect,
                clock_ms=self._clock_ms,
                sleep=self._stop.wait,  # a stop during reconnect backoff is honoured promptly
            )
            for channel in self._channels:
                for coin in self._coins:
                    self._ws.subscribe(channel, coin)
                    # Staleness clock starts at subscribe time, so a channel that
                    # never delivers anything is still caught.
                    self._last_msg_ms[(channel, coin)] = self._clock_ms()
            ws_thread = threading.Thread(target=self._ws_main, name="marketdata-ws", daemon=True)
            ws_thread.start()
            self._wait()
            if self._ws_exc is not None and not isinstance(self._ws_exc, KeyboardInterrupt):
                raise self._ws_exc
        except KeyboardInterrupt:
            logger.info("interrupted during startup; shutting down")
        except BaseException:
            failed = True
            raise
        finally:
            self._shutdown(run_id, failed, writer_started, ws_thread)
        return run_id

    # -- main thread ---------------------------------------------------------

    def _ws_main(self) -> None:
        try:
            self._ws.run(self._stop)
        except BaseException as exc:  # noqa: BLE001 - handed to the main thread
            if isinstance(exc, KeyboardInterrupt):
                logger.info("interrupted; shutting down")
            else:
                logger.exception("websocket thread crashed")
            self._ws_exc = exc
        finally:
            self._stop.set()

    def _wait(self) -> None:
        """Block until stop or the duration elapses, logging status periodically."""
        start = time.monotonic()
        deadline = start + self._duration_s
        next_status = start + self._status_every_s
        last_tick = (start, dict(self._writer.stats()["written"]))
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if now >= deadline:
                    logger.info("duration of %g s elapsed; shutting down", self._duration_s)
                    break
                if self._stop.wait(min(deadline, next_status) - now):
                    break
                if time.monotonic() >= next_status:
                    last_tick = self._log_status(last_tick)
                    next_status += self._status_every_s
        except KeyboardInterrupt:
            logger.info("interrupted; shutting down")
        finally:
            self._stop.set()

    def _log_status(self, last_tick: tuple[float, dict[str, int]]) -> tuple[float, dict[str, int]]:
        then, written_before = last_tick
        now = time.monotonic()
        stats = self._writer.stats()
        written = dict(stats["written"])
        elapsed = max(now - then, 1e-9)
        rates = " ".join(
            f"{table}={(written.get(table, 0) - written_before.get(table, 0)) / elapsed:.1f}/s"
            for table in (_BBO_TABLE.name, _TRADE_TABLE.name)
        )
        logger.info(
            "status: %s queued=%d quarantined=%d reconnects=%d connection_id=%s",
            rates,
            stats["queued"],
            stats["quarantined"],
            self._ws.reconnect_count,
            self._connection_id,
        )
        now_ms = self._clock_ms()
        for (channel, coin), last_ms in list(self._last_msg_ms.items()):
            age_ms = now_ms - last_ms
            if age_ms > self._stale_warn_ms:
                logger.warning("stale: no %s message for %s in %.0f s", channel, coin, age_ms / 1000)
        return now, written

    def _shutdown(
        self,
        run_id: int,
        failed: bool,
        writer_started: bool,
        ws_thread: threading.Thread | None,
    ) -> None:
        """Close innermost to outermost; every step runs exactly once, even if an earlier one fails.

        ``failed``: an exception is already propagating out of ``run()``; it is
        not masked by a later shutdown failure (which is only logged).
        """
        self._stop.set()
        reason = "error" if failed else "shutdown"
        first_exc: BaseException | None = None

        if ws_thread is not None:
            ws_thread.join(WS_JOIN_TIMEOUT_S)
            if ws_thread.is_alive():
                logger.error("websocket thread did not exit within %g s", WS_JOIN_TIMEOUT_S)
        # Normally the ws thread's own shutdown path closed the connection; if it
        # crashed or hung, close it here so no connection row is left open.
        if self._connection_id is not None:
            try:
                self._close_connection(
                    DisconnectInfo("shutdown", "us", "closed by collector shutdown", None)
                )
            except Exception as exc:
                logger.exception("closing the connection row failed")
                reason = "error"
                first_exc = exc

        if writer_started:
            try:
                self._writer.stop(WRITER_STOP_TIMEOUT_S)
            except Exception as exc:
                logger.exception("writer did not shut down cleanly")
                reason = "error"
                first_exc = first_exc or exc

        end_ms = self._clock_ms()
        try:
            self._tracker.end_activities(run_id, end_ms)
        except Exception as exc:
            logger.exception("end_activities failed")
            reason = "error"
            first_exc = first_exc or exc
        try:
            self._tracker.end_run(run_id, end_ms, reason)
        except Exception as exc:
            logger.exception("end_run failed")
            first_exc = first_exc or exc
        logger.info("run %d ended: %s", run_id, reason)

        if first_exc is not None and not failed:
            raise first_exc

    # -- ws thread callbacks ---------------------------------------------------

    def _on_connect(self, ms: int) -> None:
        connection_id = self._tracker.open_connection(self._run_id, ms)
        with self._conn_lock:
            self._connection_id = connection_id
            self._num_packets = 0
            self._num_trades = 0
            self._sub_time.clear()
            self._latest_bbo.clear()

    def _on_subscribed(self, channel: str, coin: str, ms: int) -> None:
        self._sub_time[(channel, coin)] = ms
        if self._connection_id is None:
            return
        self._tracker.add_subscription(self._connection_id, self._coin_ids[coin], channel, ms)

    def _on_message(self, msg: dict, recv_ms: int) -> None:
        self._num_packets += 1
        try:
            records = parse_message(msg)
        except HyperliquidWsError as exc:
            logger.error("exchange error message: %s", exc)
            return
        for record in records:
            coin_id = self._coin_ids.get(record.coin)
            if coin_id is None:
                if record.coin not in self._unknown_coins_logged:
                    self._unknown_coins_logged.add(record.coin)
                    logger.warning("dropping messages for unrequested coin %s", record.coin)
                continue
            if isinstance(record, BboRecord):
                self._last_msg_ms[("bbo", record.coin)] = recv_ms
                self._latest_bbo[record.coin] = record
                self._writer.submit(_BBO_TABLE, self._bbo_row(record, coin_id, recv_ms))
            elif isinstance(record, TradeRecord):
                self._last_msg_ms[("trades", record.coin)] = recv_ms
                self._num_trades += 1
                self._writer.submit(_TRADE_TABLE, self._trade_row(record, coin_id, recv_ms))

    def _on_disconnect(self, info: DisconnectInfo) -> None:
        self._close_connection(info)

    def _close_connection(self, info: DisconnectInfo) -> None:
        """Close the current connection row once (ws thread, or main thread at shutdown)."""
        with self._conn_lock:
            connection_id = self._connection_id
            if connection_id is None:
                return
            self._connection_id = None
            self._latest_bbo.clear()
            num_packets, num_trades = self._num_packets, self._num_trades
        ended_ms = info.last_packet_ms or self._clock_ms()
        self._tracker.close_connection(connection_id, info, ended_ms, num_packets, num_trades)

    # -- rows ------------------------------------------------------------------

    def _bbo_row(self, rec: BboRecord, coin_id: int, recv_ms: int) -> dict[str, Any]:
        return {
            "coin_id": coin_id,
            "connection_id": self._connection_id,
            "server_time": rec.server_time,
            "local_recv_time": recv_ms,
            "bid_px": rec.bid_px,
            "bid_sz": rec.bid_sz,
            "bid_n": rec.bid_n,
            "ask_px": rec.ask_px,
            "ask_sz": rec.ask_sz,
            "ask_n": rec.ask_n,
        }

    def _trade_row(self, rec: TradeRecord, coin_id: int, recv_ms: int) -> dict[str, Any]:
        best_bid = best_ask = mid = None
        book = self._latest_bbo.get(rec.coin)
        sub_ms = self._sub_time.get(("trades", rec.coin))
        if book is not None and sub_ms is not None and rec.server_time >= sub_ms:
            best_bid, best_ask = book.bid_px, book.ask_px
            if best_bid is not None and best_ask is not None:
                mid = (best_bid + best_ask) // 2
        return {
            "coin_id": coin_id,
            "connection_id": self._connection_id,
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
