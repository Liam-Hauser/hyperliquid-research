"""Shared fakes for the "what could break it" scenario tests (no network, no database).

Imported by the test_scn_* modules (pytest puts this directory on sys.path because
tests/ has no __init__.py files)."""

from __future__ import annotations

import json
import threading
from typing import Any

import websocket

from research.marketdata.collector import MarketDataCollector
from research.marketdata.ws_client import DisconnectInfo, HyperliquidWsClient

COIN_IDS = {"BTC": 11, "ETH": 22, "kPEPE": 33, "xyz:BIRD": 44, "ÉTH": 55}
PX = 10**8


def bbo_msg(coin, time, bid="100.0", ask="101.0"):
    level = lambda px: None if px is None else {"px": px, "sz": "1.5", "n": 3}  # noqa: E731
    return {"channel": "bbo", "data": {"coin": coin, "time": time, "bbo": [level(bid), level(ask)]}}


def trade(coin, time, tid, px="100.5", sz="0.25", side="A"):
    return {"coin": coin, "side": side, "px": px, "sz": sz, "time": time, "hash": "0xabc",
            "tid": tid, "users": ["0xbuyer", "0xseller"]}


def trade_msg(coin, time, tid=1, **kw):
    return {"channel": "trades", "data": [trade(coin, time, tid, **kw)]}


class FakeClock:
    def __init__(self, now: int = 5_000) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class ScriptExhausted(BaseException):
    """Not an Exception, so nothing under test can swallow it: a runaway test fails fast."""


TIMEOUT = websocket.WebSocketTimeoutException("timed out")


class ScriptSocket:
    """recv() pops one step: str/bytes returned, BaseException raised, callable evaluated first."""

    def __init__(self, script, send_raises=None) -> None:
        self.script = list(script)
        self.sent: list[dict] = []
        self.closed = False
        self.send_raises = send_raises  # callable(payload_dict) -> Exception | None

    def settimeout(self, timeout: float) -> None:
        pass

    def recv(self):
        if not self.script:
            raise ScriptExhausted("recv script exhausted")
        step = self.script.pop(0)
        if callable(step):
            step = step()
        if isinstance(step, BaseException):
            raise step
        return step

    def send(self, payload: str) -> None:
        msg = json.loads(payload)
        if self.send_raises is not None:
            exc = self.send_raises(msg)
            if exc is not None:
                raise exc
        self.sent.append(msg)

    def close(self) -> None:
        self.closed = True


class SocketFactory:
    """Returns the scripted outcomes in order: a socket, an Exception to raise, or a callable."""

    def __init__(self, outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, url, timeout):
        self.calls += 1
        if not self.outcomes:
            raise ScriptExhausted("no more scripted connections")
        outcome = self.outcomes.pop(0)
        if callable(outcome) and not isinstance(outcome, ScriptSocket):
            outcome = outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeTracker:
    """Records every bookkeeping call; connection ids start at 101."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self._next_conn = 100
        self.order = []            # call order of close_stale / start_run (not in `calls`)
        self.stale_calls = []

    def close_stale(self, now_ms):
        self.order.append("close_stale")
        self.stale_calls.append(now_ms)
        return []

    def start_run(self, init_ms, notes, git_hash):
        self.order.append("start_run")
        self.calls.append(("start_run", init_ms, notes))
        return 7

    def open_connection(self, run_id, init_ms):
        self._next_conn += 1
        self.calls.append(("open_connection", run_id, init_ms, self._next_conn))
        return self._next_conn

    def add_subscription(self, connection_id, coin_id, channel, at_ms):
        self.calls.append(("add_subscription", connection_id, coin_id, channel, at_ms))
        return 1

    def close_connection(self, connection_id, info, ended_ms, num_packets, num_trades):
        self.calls.append(("close_connection", connection_id, info.reason, ended_ms, num_packets, num_trades))
        return True

    def start_activity(self, run_id, coin_id, at_ms):
        self.calls.append(("start_activity", run_id, coin_id, at_ms))

    def end_activities(self, run_id, at_ms):
        self.calls.append(("end_activities", run_id, at_ms))

    def end_run(self, run_id, ended_ms, reason):
        self.calls.append(("end_run", run_id, ended_ms, reason))
        return True

    def named(self, name):
        return [c for c in self.calls if c[0] == name]

    def opened_ids(self):
        return [c[3] for c in self.named("open_connection")]

    def closed_ids(self):
        return [c[1] for c in self.named("close_connection")]


class FakeWriter:
    def __init__(self, stop_exc=None, alive=True) -> None:
        self.rows: list[tuple[Any, dict]] = []
        self.started = False
        self.stop_calls = 0
        self.stop_exc = stop_exc
        self.alive = alive
        self.lock = threading.Lock()

    def submit(self, table, row):
        with self.lock:
            self.rows.append((table, row))

    def start(self):
        self.started = True

    def stop(self, timeout_s=60):
        self.stop_calls += 1
        if self.stop_exc is not None:
            raise self.stop_exc

    def stats(self):
        written: dict[str, int] = {}
        for table, _ in list(self.rows):
            written[table.name] = written.get(table.name, 0) + 1
        return {"queued": 0, "written": written, "failed_attempts": 0, "quarantined": 0, "alive": self.alive}

    def of(self, table):
        return [row for t, row in self.rows if t is table]


class FakeSession:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def commit(self):
        pass


class ScriptedWs:
    """Plays scripted steps synchronously on the ws thread, then waits for stop and
    reports a 'shutdown' disconnect -- like the real client, but with no socket."""

    def __init__(self, script, **kw) -> None:
        self.script = script
        self.kw = kw
        self.on_message = kw["on_message"]
        self.subscriptions: list[tuple[str, str]] = []
        self.reconnect_count = 0
        self.connected = False
        self.last_packet_ms = None
        self.stop_event = None

    def subscribe(self, channel, coin):
        self.subscriptions.append((channel, coin))

    def subscribe_snapshot(self, channel, coin):
        self.__dict__.setdefault("snapshots", []).append((channel, coin))

    def unsubscribe_current(self, channel, coin):
        self.__dict__.setdefault("unsubscribed", []).append((channel, coin))

    def connect(self, ms):
        self.connected, self.last_packet_ms = True, None
        self.kw["on_connect"](ms)
        for channel, coin in self.subscriptions:
            self.kw["on_subscribed"](channel, coin, ms)

    def message(self, msg, recv_ms):
        self.last_packet_ms = recv_ms
        self.kw["on_message"](msg, recv_ms)

    def disconnect(self, reason="close", initiator="exchange"):
        self.connected = False
        self.kw["on_disconnect"](DisconnectInfo(reason, initiator, None, self.last_packet_ms))

    def run(self, stop):
        self.stop_event = stop
        for step in self.script:
            step(self)
        stop.wait()
        if self.connected:
            self.disconnect("shutdown", "us")


def default_sync(session, client, coins, now_ms):
    return {c: COIN_IDS[c] for c in coins}


def make_collector(ws_factory, *, coins=("BTC",), channels=("bbo", "trades"), tracker=None,
                   writer=None, asset_sync=default_sync, clock=None, **kwargs):
    """Collector wired to fakes; ``ws_factory(**callbacks)`` builds the ws client."""
    tracker = tracker or FakeTracker()
    writer = writer or FakeWriter()
    kwargs.setdefault("duration_s", 30)
    collector = MarketDataCollector(
        list(coins), list(channels), FakeSession, object(),
        ws_client_factory=ws_factory, tracker=tracker, writer=writer,
        asset_sync=asset_sync, clock_ms=clock or FakeClock(), **kwargs,
    )
    return collector, tracker, writer


def real_ws_factory(sockets, built=None, **client_kw):
    """ws_client_factory building the REAL HyperliquidWsClient over scripted sockets."""
    factory = sockets if isinstance(sockets, SocketFactory) else SocketFactory(sockets)
    client_kw.setdefault("recv_poll_s", 0.01)

    def build(**kw):
        client = HyperliquidWsClient(socket_factory=factory, **client_kw, **kw)
        if built is not None:
            built.append(client)
        return client

    return build


def run_with_safety(collector, timeout_s=10):
    """collector.run() with a timer that stops it, so a bug can never hang the suite."""
    timer = threading.Timer(timeout_s, collector.stop)
    timer.start()
    try:
        return collector.run()
    finally:
        timer.cancel()
