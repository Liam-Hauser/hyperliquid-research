"""The one set of test fakes for the market-data suite (no network, no database).

Imported by bare name (``from _fakes import ...``): pytest puts this directory on sys.path because
tests/ has no __init__.py files."""

from __future__ import annotations

import json
import threading
import time
from typing import Any
from unittest.mock import patch

import websocket

from research.marketdata import collector as collector_module
from research.marketdata import ws_client
from research.marketdata.schema import Asset
from research.marketdata.stablecoins import StableMap
from research.marketdata.status_file import CoinSnapshot, CollectorSnapshot
from research.marketdata.writer import WriterStats
from research.marketdata.ws_client import DisconnectInfo, HyperliquidWsClient

COIN_IDS = {"BTC": 11, "ETH": 22, "kPEPE": 33, "xyz:BIRD": 44, "ÉTH": 55}
PX = 10**8
TIMEOUT = websocket.WebSocketTimeoutException("timed out")


# -- wire messages ------------------------------------------------------------------------------

def bbo_msg(coin, time, bid="100.0", ask="101.0"):
    level = lambda px: None if px is None else {"px": px, "sz": "1.5", "n": 3}  # noqa: E731
    return {"channel": "bbo", "data": {"coin": coin, "time": time, "bbo": [level(bid), level(ask)]}}


def trade(coin, time, tid, px="100.5", sz="0.25", side="A"):
    return {"coin": coin, "side": side, "px": px, "sz": sz, "time": time, "hash": "0xabc",
            "tid": tid, "users": ["0xbuyer", "0xseller"]}


def trades_msg(coin, *tid_times, **kw):
    """One trades message carrying a trade per (tid, time) pair."""
    return {"channel": "trades", "data": [trade(coin, time, tid, **kw) for tid, time in tid_times]}


def trade_msg(coin, time, tid=1, **kw):
    return trades_msg(coin, (tid, time), **kw)


def asset_ctx_msg(coin="BTC", **ctx_overrides):
    ctx = {"funding": "0.0000031476", "openInterest": "36198.6715", "prevDayPx": "58919.0",
           "dayNtlVlm": "4280514107.823559761", "premium": "-0.0006381895", "oraclePx": "60483.6",
           "markPx": "60446.0", "midPx": "60444.5", "impactPxs": ["60444.0", "60445.0"],
           "dayBaseVlm": "72182.3572500001", **ctx_overrides}
    return {"channel": "activeAssetCtx", "data": {"coin": coin, "ctx": ctx}}


# -- clock, tracker, writer, session ------------------------------------------------------------

class FakeClock:
    def __init__(self, now: int = 5_000) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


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
        return WriterStats(written=written, alive=self.alive)

    def of(self, table):
        return [row for t, row in self.rows if t is table]


class FakeSession:
    def __init__(self, asset_rows=()) -> None:
        self.committed = False
        self.asset_rows = list(asset_rows)   # what the grid query returns: (name, sz_decimals, asset_type)

    def execute(self, statement):
        return self

    def all(self):
        return self.asset_rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def commit(self):
        self.committed = True


def make_asset(session, name="BTC", asset_type="perpetual", index=0) -> int:
    """Insert an asset row and return its id."""
    asset = Asset(name=name, asset_type=asset_type, asset_index=index, sz_decimals=5, first_seen_at=0)
    session.add(asset)
    session.commit()
    return asset.id


class Keys:
    """A dashboard key source: returns the queued keys one per call, then None."""

    def __init__(self, *keys) -> None:
        self.keys = list(keys)

    def __call__(self):
        return self.keys.pop(0) if self.keys else None


class FakeMarketClient:
    def meta(self):
        return {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}


# -- websocket: the scripted collector-facing client and the scripted socket under the real one --

class ScriptedWs:
    """Plays scripted steps synchronously on the ws thread, then waits for stop and reports a
    'shutdown' disconnect -- like the real client, but with no socket. ``raise_after`` is raised
    right after the script, ``raise_after_stop`` once stop is set."""

    def __init__(self, script, raise_after=None, raise_after_stop=None, **kw) -> None:
        self.script = script
        self.raise_after = raise_after
        self.raise_after_stop = raise_after_stop
        self.kw = kw
        self.on_message = kw["on_message"]
        self.subscriptions: list[tuple[str, str]] = []
        self.reconnect_count = 0
        self.connected = False
        self.last_packet_ms = None
        self.stop_event = None

    def subscribe(self, channel, coin):
        self.subscriptions.append((channel, coin))

    def subscribe_seed(self, channel, coin):
        self.__dict__.setdefault("seeds", []).append((channel, coin))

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
        if self.raise_after is not None:
            raise self.raise_after
        stop.wait()
        if self.raise_after_stop is not None:
            raise self.raise_after_stop
        if self.connected:
            self.disconnect("shutdown", "us")


def stop_run(ws):
    """Script step: end the run, as collector.stop() does."""
    ws.stop_event.set()


class ScriptExhausted(BaseException):
    """Not an Exception, so nothing under test can swallow it: a runaway test fails fast."""


class ScriptSocket:
    """recv() pops one step: str/bytes returned, BaseException raised, callable evaluated first."""

    def __init__(self, script, send_raises=None) -> None:
        self.script = list(script)
        self.sent: list[dict] = []
        self.closed = False
        self.timeouts: list[float] = []
        self.send_raises = send_raises  # callable(payload_dict) -> Exception | None

    def settimeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)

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
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        if not self.outcomes:
            raise ScriptExhausted("no more scripted connections")
        outcome = self.outcomes.pop(0)
        if callable(outcome) and not isinstance(outcome, ScriptSocket):
            outcome = outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class Recorder:
    """What a ws client reported through its callbacks and its sleep."""

    def __init__(self) -> None:
        self.messages: list[tuple[dict, int]] = []
        self.connects: list[int] = []
        self.subscribed: list[tuple[str, str, int]] = []
        self.disconnects: list[DisconnectInfo] = []
        self.sleeps: list[float] = []


# -- the collector wired to fakes ---------------------------------------------------------------

def default_sync(session, client, coins, now_ms):
    return {c: COIN_IDS[c] for c in coins}


def real_ws_factory(monkeypatch, sockets):
    """A stand-in for HyperliquidWsClient building the REAL HyperliquidWsClient over scripted sockets."""
    factory = sockets if isinstance(sockets, SocketFactory) else SocketFactory(sockets)
    monkeypatch.setattr(ws_client, "create_socket", factory)
    monkeypatch.setattr(ws_client, "RECV_POLL_S", 0.01)
    return HyperliquidWsClient


def patch_run(collector, **names):
    """Make ``collector.run()`` see these values for names of the collector module (restored when it returns)."""
    real_run = collector.run

    def run():
        with patch.multiple(collector_module, **names):
            return real_run()

    collector.run = run
    return collector


def make_collector(script=(), *, ws_factory=None, coins=("BTC",), channels=("bbo", "trades"), tracker=None,
                   writer=None, asset_sync=default_sync, clock=None, session_factory=FakeSession,
                   raise_after=None, raise_after_stop=None, status_every_s=None, **kwargs):
    """A collector wired to fakes. Its websocket client plays ``script`` (a list of ``ws -> None``
    steps, see ScriptedWs) unless ``ws_factory(**callbacks)`` builds another one.

    The fake tracker is in place from construction; the websocket client, ``clock`` and ``status_every_s`` only
    while ``collector.run()`` runs.

    Returns ``(collector, ws, tracker, writer, clock)``; ``ws`` is the list of websocket clients the
    collector built (empty if the run never got that far)."""
    tracker = tracker or FakeTracker()
    writer = writer or FakeWriter()
    clock = clock or FakeClock()
    built: list = []

    def build(**kw):
        ws = (ws_factory(**kw) if ws_factory
              else ScriptedWs(script, raise_after=raise_after, raise_after_stop=raise_after_stop, **kw))
        built.append(ws)
        return ws

    kwargs.setdefault("duration_s", 0.05)
    with patch.object(collector_module, "CollectionTracker", lambda session_factory: tracker):
        collector = collector_module.MarketDataCollector(
            list(coins), list(channels), session_factory, object(), writer=writer, asset_sync=asset_sync, **kwargs)
    constants = {} if status_every_s is None else {"STATUS_EVERY_S": status_every_s}
    patch_run(collector, HyperliquidWsClient=build, now_ms=clock, **constants)
    return collector, built, tracker, writer, clock


def run_with_safety(collector, timeout_s=10):
    """collector.run() with a timer that stops it, so a bug can never hang the suite."""
    timer = threading.Timer(timeout_s, collector.stop)
    timer.start()
    try:
        return collector.run()
    finally:
        timer.cancel()


# -- display snapshots --------------------------------------------------------------------------

QUOTES = StableMap({"": "USDC", "xyz": "USDH"}, {"USDH": "@230"}, {"@232": "USDH"})


def make_snap(n_coins=2, **kw):
    coins = [
        CoinSnapshot("BTC", 73748 * PX, 73749 * PX, 5_000, 400, 4_599_500),
        CoinSnapshot("xyz:NVDA", None, 23103 * PX // 100, 3, 0, None),   # one side missing, no message yet
        CoinSnapshot("@230", None, None, 0, 0, 4_000_000),               # no book at all
    ][:n_coins]
    base = dict(
        run_id=12, now_ms=4_600_000, started_ms=1_000_000, elapsed_s=3_600.5, duration_s=86_400.0,
        connected=True, connected_since_ms=1_000_000, down_since_ms=None, reconnects=2, outages=1,
        outage_ms=1_800,
        writer=WriterStats(queued=12, written={"bbo": 1_204_331, "trades": 98_412}, failed_attempts=1),
        dropped_unattributed=4, coins=coins, malformed=7, disk_free_gb=123.456)
    base.update(kw)
    return CollectorSnapshot(**base)


def big_snap(n):
    coins = [CoinSnapshot(f"COIN{i}", (100 + i) * PX, (101 + i) * PX, 10_000 + i, 500 + i, 4_599_000)
             for i in range(n)]
    return make_snap(0, coins=coins)


# -- funding sync ---------------------------------------------------------------------------------

class FakeFundingClient:
    """fundingHistory per ticker: ``records`` maps a ticker to its API records, ``fail`` to an exception.
    ``calls`` holds (ticker, start_ms, end_ms); ``wait_for_calls(n)`` returns once n fetches happened."""

    def __init__(self, records=None, fail=None) -> None:
        self.records = records or {}
        self.fail = fail or {}
        self.calls: list[tuple[str, int, int]] = []
        self._lock = threading.Lock()
        self._called = threading.Condition(self._lock)

    def fetch_funding_history(self, dex, ticker, start_ms, end_ms):
        with self._called:
            self.calls.append((ticker, start_ms, end_ms))
            self._called.notify_all()
        if ticker in self.fail:
            raise self.fail[ticker]
        return self.records.get(ticker, [])

    def wait_for_calls(self, n, timeout_s=10):
        with self._called:
            if not self._called.wait_for(lambda: len(self.calls) >= n, timeout_s):
                raise AssertionError(f"only {len(self.calls)} of {n} funding fetches happened")


def funding_record(time_ms, rate="0.0000125", premium="0.0004"):
    return {"coin": "BTC", "fundingRate": rate, "premium": premium, "time": time_ms}


def wait_until(predicate, timeout_s=10):
    """Poll ``predicate`` until true (for work on another thread); fails after ``timeout_s``."""
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.001)
