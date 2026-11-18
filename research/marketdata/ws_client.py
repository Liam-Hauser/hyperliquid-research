"""Generic reconnecting Hyperliquid websocket client.

Single responsibility: keep one websocket connection to Hyperliquid alive —
connect, (re)subscribe to remembered ``(channel, coin)`` pairs, heartbeat with
``{"method":"ping"}``, detect dead sockets, reconnect with capped exponential
backoff — and hand every decoded packet to a callback. It knows nothing about
channel payloads or the database.

All socket I/O and every callback run on the thread that calls ``run()``.
``subscribe()`` may be called from any thread; it only records the pair, and
the run thread sends it (on the current connection, within one ``recv_poll_s``,
and on every later connection).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import websocket

WS_URL = "wss://api.hyperliquid.xyz/ws"

# A connection that lived longer than this resets the reconnect backoff.
BACKOFF_RESET_AFTER_MS = 60_000

_PING = json.dumps({"method": "ping"})

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DisconnectInfo:
    """Why a connection ended (``reason`` and ``initiator`` take the values of the connections table
    columns end_reason and ended_by); ``last_packet_ms`` is the receipt time of the last packet, if any."""

    reason: str
    initiator: str
    detail: str | None
    last_packet_ms: int | None


def create_socket(url: str, **kwargs: Any) -> Any:
    """Default socket factory. websocket-client validates every text frame's UTF-8 in pure
    Python, byte by byte (~65 us per frame here); skip it -- the frame is still decoded with
    Python's C UTF-8 codec, which rejects invalid bytes anyway."""
    return websocket.create_connection(url, skip_utf8_validation=True, **kwargs)


def _noop(*_args: Any) -> None:
    return None


def _epoch_ms() -> int:
    return time.time_ns() // 1_000_000


class HyperliquidWsClient:
    def __init__(
        self,
        url: str = WS_URL,
        *,
        on_message: Callable[[dict, int], None],
        on_connect: Callable[[int], None] = _noop,
        on_subscribed: Callable[[str, str, int], None] = _noop,
        on_disconnect: Callable[[DisconnectInfo], None] = _noop,
        ping_interval_s: float = 20.0,
        pong_timeout_s: float = 30.0,
        recv_poll_s: float = 1.0,
        connect_timeout_s: float = 10.0,
        backoff_initial_s: float = 1.0,
        backoff_max_s: float = 60.0,
        socket_factory: Callable[..., Any] = None,  # type: ignore[assignment]
        clock_ms: Callable[[], int] = _epoch_ms,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._url = url
        self._on_message = on_message
        self._on_connect = on_connect
        self._on_subscribed = on_subscribed
        self._on_disconnect = on_disconnect
        self._ping_interval_ms = ping_interval_s * 1000
        self._pong_timeout_ms = pong_timeout_s * 1000
        self._recv_poll_s = recv_poll_s
        self._connect_timeout_s = connect_timeout_s
        self._backoff_initial_s = backoff_initial_s
        self._backoff_max_s = backoff_max_s
        self._socket_factory = socket_factory or create_socket
        self._clock_ms = clock_ms
        self._sleep = sleep

        self._lock = threading.Lock()
        # Insertion-ordered sets (dicts), all guarded by _lock.
        self._subscriptions: dict[tuple[str, str], None] = {}
        self._pending: list[tuple[str, str]] = []
        # Snapshot subscriptions: sent on every connection after the data subscriptions, without
        # an on_subscribed callback; the consumer unsubscribes on the live connection once served.
        self._snapshot_subs: dict[tuple[str, str], None] = {}
        self._pending_snapshots: list[tuple[str, str]] = []  # guarded by _lock
        self._pending_unsubs: list[tuple[str, str]] = []  # guarded by _lock; live connection only
        self._connections = 0

    @property
    def reconnect_count(self) -> int:
        """Number of successful connections after the first one."""
        return max(self._connections - 1, 0)

    def subscribe(self, channel: str, coin: str) -> None:
        """Remember ``(channel, coin)``; it is sent on the live connection (if any) and every reconnect."""
        key = (channel, coin)
        with self._lock:
            if key in self._subscriptions:
                return
            self._subscriptions[key] = None
            self._pending.append(key)

    def subscribe_snapshot(self, channel: str, coin: str) -> None:
        """Remember ``(channel, coin)`` as a snapshot subscription: sent on the live connection (if any)
        and on every reconnect, always after the data subscriptions, with no ``on_subscribed`` callback.
        Pair it with ``unsubscribe_current`` once the snapshot has arrived."""
        key = (channel, coin)
        with self._lock:
            if key in self._snapshot_subs:
                return
            self._snapshot_subs[key] = None
            self._pending_snapshots.append(key)

    def unsubscribe_current(self, channel: str, coin: str) -> None:
        """Unsubscribe ``(channel, coin)`` on the live connection only; it stays remembered, so the next
        connection subscribes it again. A request made while disconnected is discarded at connect."""
        with self._lock:
            self._pending_unsubs.append((channel, coin))

    def run(self, stop: threading.Event) -> None:
        """Connect and serve until ``stop`` is set, reconnecting with backoff after every disconnect."""
        backoff_s = self._backoff_initial_s
        while not stop.is_set():
            outcome = self._serve_one_connection(stop)
            if outcome is not None:
                info, lived_ms = outcome
                self._safe_call("on_disconnect", self._on_disconnect, info)
                if info.reason == "shutdown":
                    return
                if lived_ms > BACKOFF_RESET_AFTER_MS:
                    backoff_s = self._backoff_initial_s
            if stop.is_set():
                return
            logger.info("reconnecting in %.1f s", backoff_s)
            self._sleep(backoff_s)
            backoff_s = min(backoff_s * 2, self._backoff_max_s)

    # -- one connection -------------------------------------------------

    def _serve_one_connection(self, stop: threading.Event) -> tuple[DisconnectInfo, int] | None:
        """Run one connection to completion; None if it could not be opened."""
        # The handshake gets its own (longer) timeout; recv then polls every recv_poll_s.
        sock = None
        try:
            sock = self._socket_factory(self._url, timeout=self._connect_timeout_s)
            sock.settimeout(self._recv_poll_s)
        except Exception as exc:  # noqa: BLE001 - any connect failure is retried
            logger.warning("websocket connect to %s failed: %r", self._url, exc)
            if sock is not None:
                self._close(sock)
            return None

        connected_ms = self._clock_ms()
        self._connections += 1
        logger.info("websocket connected to %s (connection #%d)", self._url, self._connections)
        self._safe_call("on_connect", self._on_connect, connected_ms)
        with self._lock:
            to_send = list(self._subscriptions)
            snapshots = list(self._snapshot_subs)
            self._pending.clear()
            self._pending_snapshots.clear()
            self._pending_unsubs.clear()

        last_packet_ms: int | None = None
        try:
            self._send(sock, "subscribe", to_send, notify=True)
            self._send(sock, "subscribe", snapshots)
            # Hyperliquid closes a connection that has *sent* nothing for 60 s, however busy it is
            # receiving, so a ping goes out every ping_interval_s since the last one, busy or idle.
            last_ping_ms = connected_ms
            unanswered_ms: int | None = None  # first ping sent since the last packet (dead-socket rule)
            while True:
                if stop.is_set():
                    info = DisconnectInfo("shutdown", "us", None, last_packet_ms)
                    break
                if self._pending or self._pending_snapshots or self._pending_unsubs:
                    with self._lock:
                        to_send, self._pending = self._pending, []
                        snapshots, self._pending_snapshots = self._pending_snapshots, []
                        unsubs, self._pending_unsubs = self._pending_unsubs, []
                    self._send(sock, "subscribe", to_send, notify=True)
                    self._send(sock, "subscribe", snapshots)
                    self._send(sock, "unsubscribe", unsubs)
                try:
                    raw = sock.recv()
                except websocket.WebSocketTimeoutException:
                    raw = None
                now = self._clock_ms()
                if raw == "":
                    # websocket-client returns "" when the server sends a close frame.
                    info = DisconnectInfo("close", "exchange", "close frame", last_packet_ms)
                    break
                if raw is not None:
                    last_packet_ms, unanswered_ms = now, None
                    self._dispatch(raw, now)
                elif unanswered_ms is not None and now - unanswered_ms >= self._pong_timeout_ms:
                    info = DisconnectInfo(
                        "timeout", "network",
                        f"no packet for {self._pong_timeout_ms / 1000:g} s after ping", last_packet_ms)
                    break
                if now - last_ping_ms >= self._ping_interval_ms:
                    sock.send(_PING)
                    last_ping_ms = now
                    if unanswered_ms is None:
                        unanswered_ms = now
        except websocket.WebSocketConnectionClosedException as exc:
            info = DisconnectInfo("close", "exchange", repr(exc), last_packet_ms)
        except Exception as exc:  # noqa: BLE001 - any socket failure ends the connection
            info = DisconnectInfo("error", "network", repr(exc), last_packet_ms)
        finally:
            self._close(sock)

        ended_ms = self._clock_ms()
        if info.reason == "shutdown":
            logger.info("websocket closed for shutdown")
        else:
            logger.warning(
                "websocket disconnected: reason=%s initiator=%s detail=%s",
                info.reason,
                info.initiator,
                info.detail,
            )
        return info, ended_ms - connected_ms

    def _send(self, sock: Any, method: str, subs: Iterable[tuple[str, str]], notify: bool = False) -> None:
        for channel, coin in subs:
            sock.send(json.dumps({"method": method, "subscription": {"type": channel, "coin": coin}}))
            if notify:
                self._safe_call("on_subscribed", self._on_subscribed, channel, coin, self._clock_ms())

    def _dispatch(self, raw: str | bytes, recv_ms: int) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            logger.exception("undecodable websocket packet: %.200r", raw)
            return
        if not isinstance(msg, dict):
            logger.error("websocket packet is not a JSON object: %.200r", raw)
            return
        self._safe_call("on_message", self._on_message, msg, recv_ms)

    @staticmethod
    def _safe_call(name: str, callback: Callable[..., None], *args: Any) -> None:
        try:
            callback(*args)
        except Exception:  # noqa: BLE001 - callback bugs must never drop the connection
            logger.exception("%s callback raised", name)

    @staticmethod
    def _close(sock: Any) -> None:
        try:
            sock.close()
        except Exception as exc:  # noqa: BLE001 - closing a dead socket may fail; nothing to do
            logger.debug("error while closing websocket: %r", exc)
