import logging
import threading
import time

import pytest

from research.marketdata.collector import MarketDataCollector
from research.marketdata.schema import Bbo, Trade
from research.marketdata.ws_client import DisconnectInfo

COIN_IDS = {"BTC": 11, "ETH": 22}
PX = 10**8


def bbo_msg(coin, time, bid="100.0", ask="101.0"):
    level = lambda px: None if px is None else {"px": px, "sz": "1.5", "n": 3}  # noqa: E731
    return {"channel": "bbo", "data": {"coin": coin, "time": time, "bbo": [level(bid), level(ask)]}}


def trade_msg(coin, time, tid=1, px="100.5"):
    return {
        "channel": "trades",
        "data": [
            {
                "coin": coin,
                "side": "A",
                "px": px,
                "sz": "0.25",
                "time": time,
                "hash": "0xabc",
                "tid": tid,
                "users": ["0xbuyer", "0xseller"],
            }
        ],
    }


class FakeClock:
    def __init__(self, now=5_000):
        self.now = now

    def __call__(self):
        return self.now


class FakeWs:
    """Runs the scripted steps synchronously on the ws thread, then behaves like
    the real client: waits on stop and reports a 'shutdown' disconnect, or raises."""

    def __init__(self, script, raise_after=None, raise_after_stop=None, **kwargs):
        self.script = script
        self.raise_after = raise_after
        self.raise_after_stop = raise_after_stop
        self.kwargs = kwargs
        self.on_message = kwargs["on_message"]
        self.on_connect = kwargs["on_connect"]
        self.on_subscribed = kwargs["on_subscribed"]
        self.on_disconnect = kwargs["on_disconnect"]
        self.subscriptions = []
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

    # helpers used by scripts
    def connect(self, ms):
        self.connected = True
        self.last_packet_ms = None
        self.on_connect(ms)
        for channel, coin in self.subscriptions:
            self.on_subscribed(channel, coin, ms)

    def message(self, msg, recv_ms):
        self.last_packet_ms = recv_ms
        self.on_message(msg, recv_ms)

    def disconnect(self, reason="close", initiator="exchange"):
        self.connected = False
        self.on_disconnect(DisconnectInfo(reason, initiator, None, self.last_packet_ms))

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


class FakeTracker:
    def __init__(self):
        self.calls = []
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
        self.calls.append(
            ("close_connection", connection_id, info.reason, ended_ms, num_packets, num_trades)
        )

    def start_activity(self, run_id, coin_id, at_ms):
        self.calls.append(("start_activity", run_id, coin_id, at_ms))

    def end_activities(self, run_id, at_ms):
        self.calls.append(("end_activities", run_id, at_ms))

    def end_run(self, run_id, ended_ms, reason):
        self.calls.append(("end_run", run_id, ended_ms, reason))

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


class FakeWriter:
    def __init__(self, stop_exc=None, alive=True):
        self.rows = []
        self.started = False
        self.stop_calls = 0
        self.stop_exc = stop_exc
        self.alive = alive

    def submit(self, table, row):
        self.rows.append((table, row))

    def start(self):
        self.started = True

    def stop(self, timeout_s=60):
        self.stop_calls += 1
        if self.stop_exc is not None:
            raise self.stop_exc

    def stats(self):
        written = {}
        for table, _ in self.rows:
            written[table.name] = written.get(table.name, 0) + 1
        return {"queued": 0, "written": written, "failed_attempts": 0, "quarantined": 0, "alive": self.alive}

    def of(self, table):
        return [row for t, row in self.rows if t is table]


class FakeSession:
    def __init__(self):
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def commit(self):
        self.committed = True


def make_collector(
    script,
    *,
    coins=("BTC",),
    raise_after=None,
    raise_after_stop=None,
    tracker=None,
    writer=None,
    asset_sync=None,
    **kwargs,
):
    tracker = tracker or FakeTracker()
    writer = writer or FakeWriter()
    sessions = []
    built = []

    def session_factory():
        s = FakeSession()
        sessions.append(s)
        return s

    def ws_factory(**kw):
        ws = FakeWs(script, raise_after=raise_after, raise_after_stop=raise_after_stop, **kw)
        built.append(ws)
        return ws

    def default_sync(session, client, coins, now_ms):
        return {c: COIN_IDS[c] for c in coins}

    kwargs.setdefault("duration_s", 0.05)
    collector = MarketDataCollector(
        list(coins),
        ["bbo", "trades"],
        session_factory,
        object(),
        ws_client_factory=ws_factory,
        tracker=tracker,
        writer=writer,
        asset_sync=asset_sync or default_sync,
        clock_ms=FakeClock(),
        **kwargs,
    )
    return collector, tracker, writer, built, sessions


def test_message_routing():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(trade_msg("BTC", 900, tid=99), 1_005),  # subscribe snapshot
        lambda ws: ws.message(bbo_msg("BTC", 1_500, bid="100.0", ask="100.00000003"), 1_510),
        lambda ws: ws.message(trade_msg("BTC", 1_600), 1_610),
    ]
    collector, tracker, writer, _, _ = make_collector(script)
    collector.run()

    (conn_id,) = [c[3] for c in tracker.named("open_connection")]
    (bbo,) = writer.of(Bbo.__table__)
    assert bbo == {
        "coin_id": 11,
        "connection_id": conn_id,
        "server_time": 1_500,
        "local_recv_time": 1_510,
        "bid_px": 100 * PX,
        "bid_sz": 150_000_000,
        "bid_n": 3,
        "ask_px": 100 * PX + 3,
        "ask_sz": 150_000_000,
        "ask_n": 3,
    }
    _snapshot, trade = writer.of(Trade.__table__)
    assert trade == {
        "coin_id": 11,
        "connection_id": conn_id,
        "tid": 1,
        "server_time": 1_600,
        "local_recv_time": 1_610,
        "side": "A",
        "px": 10_050_000_000,
        "sz": 25_000_000,
        "hash": "0xabc",
        "buyer": "0xbuyer",
        "seller": "0xseller",
        "mid_at_recv": 100 * PX + 1,  # floor((2*100e8 + 3) / 2)
        "best_bid_at_recv": 100 * PX,
        "best_ask_at_recv": 100 * PX + 3,
    }
    (close,) = tracker.named("close_connection")
    assert close[1] == conn_id and close[4:] == (3, 2)  # packets, trades


def test_snapshot_trade_gets_null_at_recv():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
        # first trades message of the connection = subscribe snapshot, whatever its times
        lambda ws: ws.message(trade_msg("BTC", 1_150, tid=5), 1_120),
        # a later message is live even if the exchange clock is behind ours
        lambda ws: ws.message(trade_msg("BTC", 900, tid=6), 1_210),
    ]
    collector, _, writer, _, _ = make_collector(script)
    collector.run()

    old, new = writer.of(Trade.__table__)
    assert (old["mid_at_recv"], old["best_bid_at_recv"], old["best_ask_at_recv"]) == (None, None, None)
    assert new["best_bid_at_recv"] == 100 * PX


def test_snapshot_detection_is_per_connection_and_coin():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
        lambda ws: ws.message(bbo_msg("ETH", 1_100), 1_111),
        lambda ws: ws.message(trade_msg("BTC", 1_200, tid=1), 1_210),  # BTC snapshot
        lambda ws: ws.message(trade_msg("ETH", 1_200, tid=2), 1_211),  # ETH snapshot
        lambda ws: ws.message(trade_msg("BTC", 1_300, tid=3), 1_310),  # live
        lambda ws: ws.disconnect(),
        lambda ws: ws.connect(2_000),
        lambda ws: ws.message(bbo_msg("BTC", 2_100), 2_110),
        lambda ws: ws.message(trade_msg("BTC", 1_300, tid=3), 2_120),  # snapshot again
        lambda ws: ws.message(trade_msg("BTC", 2_200, tid=4), 2_210),  # live
    ]
    collector, tracker, writer, _, _ = make_collector(script, coins=("BTC", "ETH"))
    collector.run()

    annotated = {(r["tid"], r["local_recv_time"]): r["best_bid_at_recv"] for r in writer.of(Trade.__table__)}
    assert annotated == {
        (1, 1_210): None,
        (2, 1_211): None,
        (3, 1_310): 100 * PX,
        (3, 2_120): None,
        (4, 2_210): 100 * PX,
    }
    # per-coin counts (dashboard / status page) are live trades only: the replays on each subscribe are
    # stored, but must not inflate the trade rate. The connection's num_trades still counts every record.
    by = {c.coin: c.trade_count for c in collector.snapshot().coins}
    assert by == {"BTC": 2, "ETH": 0}
    assert tracker.named("close_connection")[0][5] == 3   # tids 1, 2, 3 on the first connection


def test_trade_not_annotated_with_previous_connections_book():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
        lambda ws: ws.disconnect(),
        lambda ws: ws.connect(2_000),
        lambda ws: ws.message(trade_msg("BTC", 1_900, tid=99), 2_005),  # subscribe snapshot
        lambda ws: ws.message(trade_msg("BTC", 2_100), 2_110),
    ]
    collector, _, writer, _, _ = make_collector(script)
    collector.run()

    _snapshot, trade = writer.of(Trade.__table__)
    assert trade["mid_at_recv"] is None and trade["best_bid_at_recv"] is None


def test_one_sided_book_has_no_mid():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(trade_msg("BTC", 900, tid=99), 1_005),  # subscribe snapshot
        lambda ws: ws.message(bbo_msg("BTC", 1_100, ask=None), 1_110),
        lambda ws: ws.message(trade_msg("BTC", 1_200), 1_210),
    ]
    collector, _, writer, _, _ = make_collector(script)
    collector.run()

    _snapshot, trade = writer.of(Trade.__table__)
    assert trade["mid_at_recv"] is None
    assert trade["best_bid_at_recv"] == 100 * PX
    assert trade["best_ask_at_recv"] is None


def test_disconnect_uses_last_packet_time():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_234),
        lambda ws: ws.disconnect("timeout", "network"),
    ]
    collector, tracker, _, _, _ = make_collector(script)
    collector.run()

    (close,) = tracker.named("close_connection")
    assert close[2] == "timeout"
    assert close[3] == 1_234


def test_disconnect_without_packets_uses_now():
    script = [lambda ws: ws.connect(1_000), lambda ws: ws.disconnect()]
    collector, tracker, _, _, _ = make_collector(script)
    collector.run()

    (close,) = tracker.named("close_connection")
    assert close[3] == 5_000  # FakeClock


def test_shutdown_closes_everything():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
    ]
    collector, tracker, writer, built, sessions = make_collector(
        script, coins=("BTC", "ETH"), raise_after=KeyboardInterrupt(), duration_s=30
    )
    run_id = collector.run()

    assert run_id == 7
    assert sessions[0].committed  # asset sync committed
    (start_run,) = tracker.named("start_run")
    assert start_run[2] == "coins=BTC,ETH channels=bbo,trades"
    assert [c[2] for c in tracker.named("start_activity")] == [11, 22]
    assert built[0].subscriptions == [("bbo", "BTC"), ("bbo", "ETH"), ("trades", "BTC"), ("trades", "ETH")]
    assert built[0].stop_event.is_set()
    assert writer.started and writer.stop_calls == 1
    assert len(writer.of(Bbo.__table__)) == 1
    assert len(tracker.named("close_connection")) == 1  # connection left open by the dying ws thread
    assert len(tracker.named("end_activities")) == 1
    assert tracker.named("end_run") == [("end_run", 7, 5_000, "shutdown")]
    names = [c[0] for c in tracker.calls]
    assert names.index("close_connection") < names.index("end_activities") < names.index("end_run")


def test_duration_elapsed_shuts_down_cleanly():
    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, writer, built, _ = make_collector(script, duration_s=0.05)
    collector.run()

    assert writer.stop_calls == 1
    (close,) = tracker.named("close_connection")
    assert close[2] == "shutdown"
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_writer_stop_failure_still_closes_run():
    script = [lambda ws: ws.connect(1_000)]
    writer = FakeWriter(stop_exc=TimeoutError("still draining"))
    collector, tracker, writer, _, _ = make_collector(script, writer=writer)
    with pytest.raises(TimeoutError):
        collector.run()

    assert writer.stop_calls == 1
    assert len(tracker.named("end_activities")) == 1
    assert tracker.named("end_run")[0][3] == "error"


def test_ws_thread_crash_ends_run_with_error():
    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, writer, _, _ = make_collector(script, raise_after=RuntimeError("boom"), duration_s=30)
    with pytest.raises(RuntimeError, match="boom"):
        collector.run()

    assert writer.stop_calls == 1
    assert len(tracker.named("close_connection")) == 1
    assert tracker.named("end_run")[0][3] == "error"


def test_asset_sync_failure_creates_no_run():
    def bad_sync(session, client, coins, now_ms):
        raise ValueError("unknown coins: NOPE")

    collector, tracker, writer, built, _ = make_collector([], asset_sync=bad_sync)
    with pytest.raises(ValueError, match="NOPE"):
        collector.run()

    assert tracker.calls == [] and built == [] and not writer.started


def test_unknown_coin_message_dropped(caplog):
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("DOGE", 1_100), 1_110),
        lambda ws: ws.message(trade_msg("DOGE", 1_200), 1_210),
        lambda ws: ws.message(bbo_msg("DOGE", 1_300), 1_310),
    ]
    collector, _, writer, _, _ = make_collector(script)
    with caplog.at_level(logging.WARNING, logger="research.marketdata.collector"):
        collector.run()

    assert writer.rows == []
    assert sum("DOGE" in r.getMessage() for r in caplog.records) == 1


def test_exchange_error_message_logged_not_fatal(caplog):
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message({"channel": "error", "data": "bad subscription"}, 1_100),
        lambda ws: ws.message(bbo_msg("BTC", 1_200), 1_210),
    ]
    collector, tracker, writer, _, _ = make_collector(script)
    with caplog.at_level(logging.ERROR, logger="research.marketdata.collector"):
        collector.run()

    assert any("bad subscription" in r.getMessage() for r in caplog.records)
    assert len(writer.of(Bbo.__table__)) == 1
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_status_tick_logs_and_warns_on_stale_channels(caplog):
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 4_990), 4_990),
    ]
    collector, _, _, _, _ = make_collector(
        script, duration_s=0.2, status_every_s=0.02, stale_warn_s=1
    )
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        collector.run()

    status = [r for r in caplog.records if r.levelno == logging.INFO and "status" in r.getMessage()]
    assert status
    # Clock fixed at 5_000: trades/BTC's clock started at subscribe time (5_000),
    # bbo/BTC was seen at 4_990 -- both fresh, so no staleness warning.
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


def test_stale_channel_warning(caplog):
    clock = FakeClock(now=5_000)
    script = [
        lambda ws: ws.connect(5_000),
        lambda ws: ws.message(bbo_msg("BTC", 5_000), 5_000),
        lambda ws: setattr(clock, "now", 5_000 + 2_000),
    ]
    tracker, writer = FakeTracker(), FakeWriter()

    def ws_factory(**kw):
        return FakeWs(script, **kw)

    collector = MarketDataCollector(
        ["BTC"],
        ["bbo", "trades"],
        FakeSession,
        object(),
        duration_s=0.2,
        ws_client_factory=ws_factory,
        tracker=tracker,
        writer=writer,
        asset_sync=lambda s, c, coins, now: {"BTC": 11},
        stale_warn_s=1,
        status_every_s=0.02,
        clock_ms=clock,
    )
    with caplog.at_level(logging.WARNING, logger="research.marketdata.collector"):
        collector.run()

    warned = {r.getMessage() for r in caplog.records if r.levelno == logging.WARNING}
    assert any("bbo" in m and "BTC" in m for m in warned)
    assert any("trades" in m and "BTC" in m for m in warned)


def _status_driver():
    """A collector whose status tick is driven by hand (no ws, no timing): returns
    (collector, clock, tick) where tick() runs one _log_status."""
    from types import SimpleNamespace

    collector, _, _, _, _ = make_collector([], stale_warn_s=1)
    clock = FakeClock(now=10_000)
    collector._clock_ms = clock
    collector._ws = SimpleNamespace(reconnect_count=0)
    state = {"last": (time.monotonic(), {})}

    def tick():
        state["last"] = collector._log_status(state["last"])

    return collector, clock, tick


def _msgs(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_stale_warns_once_per_quiet_spell_and_logs_resumption(caplog):
    collector, clock, tick = _status_driver()
    collector._last_msg_ms[("trades", "ETH")] = 10_000
    collector._last_msg_ms[("bbo", "ETH")] = 10_000
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        for _ in range(3):                      # (trades, ETH) quiet across three ticks
            clock.now += 2_000
            collector._last_msg_ms[("bbo", "ETH")] = clock.now   # bbo stays fresh
            tick()
        stale = [m for m in _msgs(caplog, logging.WARNING) if m.startswith("stale:")]
        assert stale == ["stale: no trades message for ETH in 2 s"]   # one warning, first tick
        assert not [m for m in _msgs(caplog, logging.INFO) if m.startswith("resumed:")]

        clock.now += 2_000                      # a message arrives 8 s after the last one
        collector._last_msg_ms[("trades", "ETH")] = clock.now
        collector._last_msg_ms[("bbo", "ETH")] = clock.now
        assert not [m for m in _msgs(caplog, logging.INFO) if m.startswith("resumed:")]  # ws thread logs nothing
        tick()
        tick()                                  # a second tick says nothing more
        assert [m for m in _msgs(caplog, logging.INFO) if m.startswith("resumed:")] == [
            "resumed: trades for ETH after 8 s quiet"]

        clock.now += 5_000                      # quiet again: a new warning
        collector._last_msg_ms[("bbo", "ETH")] = clock.now
        tick()
        tick()
    stale = [m for m in _msgs(caplog, logging.WARNING) if m.startswith("stale:")]
    assert stale == ["stale: no trades message for ETH in 2 s", "stale: no trades message for ETH in 5 s"]
    assert len([m for m in _msgs(caplog, logging.INFO) if m.startswith("resumed:")]) == 1


def test_resumed_then_quiet_again_between_ticks_does_both(caplog):
    collector, clock, tick = _status_driver()
    collector._last_msg_ms[("trades", "ETH")] = 10_000
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        clock.now = 12_000
        tick()                                  # stale
        collector._last_msg_ms[("trades", "ETH")] = 13_000   # a message, then quiet again
        clock.now = 16_000
        tick()
    assert [m for m in _msgs(caplog, logging.INFO) if m.startswith("resumed:")] == [
        "resumed: trades for ETH after 3 s quiet"]
    assert [m for m in _msgs(caplog, logging.WARNING)] == [
        "stale: no trades message for ETH in 2 s", "stale: no trades message for ETH in 3 s"]


def test_status_line_has_cpu_and_mem(caplog):
    import re

    collector, _, tick = _status_driver()
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        tick()
        tick()
    lines = [m for m in _msgs(caplog, logging.INFO) if m.startswith("status:")]
    assert len(lines) == 2
    for line in lines:
        assert re.search(r" cpu=\d+\.\d% mem=(\d+MB|\?)(?: |$)", line), line
    assert re.search(r"mem=\d+MB", lines[0])      # rss_mb works on this platform


def test_status_line_mem_unknown_when_rss_unreadable(caplog, monkeypatch):
    import research.marketdata.dashboard as dashboard

    monkeypatch.setattr(dashboard, "rss_mb", lambda: None)
    collector, _, tick = _status_driver()
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        tick()
    (line,) = [m for m in _msgs(caplog, logging.INFO) if m.startswith("status:")]
    assert " mem=?" in line


def test_rejects_unknown_channel():
    with pytest.raises(ValueError, match="l2Book"):
        MarketDataCollector(["BTC"], ["l2Book"], FakeSession, object(), duration_s=1)


def test_stop_ends_run_early():
    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, _, _, _ = make_collector(script, duration_s=30)
    timer = threading.Timer(0.05, collector.stop)
    timer.start()
    collector.run()
    timer.join()
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_failed_connection_close_at_shutdown_still_stops_writer(caplog):
    class FailingCloseTracker(FakeTracker):
        def close_connection(self, *args):
            raise ConnectionError("db down")

    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, writer, _, _ = make_collector(
        script, raise_after=KeyboardInterrupt(), duration_s=30, tracker=FailingCloseTracker()
    )
    with caplog.at_level(logging.ERROR, logger="research.marketdata.collector"):
        collector.run()

    assert writer.stop_calls == 1
    assert len(tracker.named("end_activities")) == 1
    assert tracker.named("end_run")[0][3] == "error"
    assert any("could not close connection rows [101]" in r.getMessage() for r in caplog.records)


def test_ctrl_c_during_startup_is_a_clean_shutdown():
    class InterruptingTracker(FakeTracker):
        def start_activity(self, run_id, coin_id, at_ms):
            raise KeyboardInterrupt

    collector, tracker, writer, built, _ = make_collector([], tracker=InterruptingTracker())
    assert collector.run() == 7

    assert built == [] and not writer.started and writer.stop_calls == 0
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_open_connection_retried_until_success():
    class FlakyOpenTracker(FakeTracker):
        failures = 2

        def open_connection(self, run_id, init_ms):
            if self.failures:
                self.failures -= 1
                raise ConnectionError("db down")
            return super().open_connection(run_id, init_ms)

    waits = []
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
        lambda ws: ws.message(trade_msg("BTC", 1_200), 1_210),
    ]
    collector, tracker, writer, _, _ = make_collector(
        script, tracker=FlakyOpenTracker(), db_retry_wait=waits.append
    )
    collector.run()

    assert waits == [1, 2]
    (conn_id,) = [c[3] for c in tracker.named("open_connection")]
    assert len(writer.rows) == 2
    assert all(row["connection_id"] == conn_id for _, row in writer.rows)
    assert len(tracker.named("add_subscription")) == 2


def test_stop_during_open_retries_shuts_down_cleanly():
    class DeadOpenTracker(FakeTracker):
        def open_connection(self, run_id, init_ms):
            raise ConnectionError("db down")

    holder = {}

    def wait(seconds):
        holder["collector"].stop()

    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
    ]
    collector, tracker, writer, _, _ = make_collector(
        script, tracker=DeadOpenTracker(), db_retry_wait=wait, duration_s=30
    )
    holder["collector"] = collector
    assert collector.run() == 7

    assert writer.rows == []  # never stored with connection_id None
    assert collector._dropped_unattributed == 1
    assert tracker.named("add_subscription") == [] and tracker.named("close_connection") == []
    assert writer.stop_calls == 1
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_failed_close_retried_on_next_connect():
    class CloseFailsOnceTracker(FakeTracker):
        failed = False

        def close_connection(self, connection_id, info, ended_ms, num_packets, num_trades):
            if not self.failed:
                self.failed = True
                raise ConnectionError("db down")
            super().close_connection(connection_id, info, ended_ms, num_packets, num_trades)

    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_234),
        lambda ws: ws.disconnect("timeout", "network"),
        lambda ws: ws.connect(2_000),
    ]
    collector, tracker, _, _, _ = make_collector(script, tracker=CloseFailsOnceTracker())
    collector.run()

    first, second = [c[3] for c in tracker.named("open_connection")]
    closes = tracker.named("close_connection")
    assert closes[0] == ("close_connection", first, "timeout", 1_234, 1, 0)
    assert closes[1][1] == second and closes[1][2] == "shutdown"
    order = [c[:2] if c[0] == "close_connection" else (c[0], c[-1]) for c in tracker.calls]
    assert order.index(("close_connection", first)) < order.index(("open_connection", second))


def test_keyboard_interrupt_in_writer_stop_still_closes_run():
    script = [lambda ws: ws.connect(1_000)]
    writer = FakeWriter(stop_exc=KeyboardInterrupt())
    collector, tracker, writer, _, _ = make_collector(script, writer=writer)
    with pytest.raises(KeyboardInterrupt):
        collector.run()

    assert writer.stop_calls == 1
    assert len(tracker.named("end_activities")) == 1
    assert tracker.named("end_run") == [("end_run", 7, 5_000, "error")]


def test_ctrl_c_on_main_thread_wait_is_a_clean_shutdown():
    main = threading.current_thread()

    class InterruptingEvent(threading.Event):
        def wait(self, timeout=None):
            if threading.current_thread() is main and timeout is not None:
                raise KeyboardInterrupt
            return super().wait(timeout)

    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, writer, built, _ = make_collector(script, duration_s=30)
    collector._stop = InterruptingEvent()
    assert collector.run() == 7

    assert built[0].stop_event.is_set()
    assert writer.stop_calls == 1
    assert len(tracker.named("close_connection")) == 1
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_ws_error_during_shutdown_ends_run_with_error():
    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, writer, _, _ = make_collector(
        script, raise_after_stop=RuntimeError("late boom"), duration_s=0.05
    )
    with pytest.raises(RuntimeError, match="late boom"):
        collector.run()

    assert writer.stop_calls == 1
    assert len(tracker.named("close_connection")) == 1  # closed by the collector fallback
    assert tracker.named("end_run")[0][3] == "error"


def test_dead_writer_stops_run_with_error(monkeypatch, caplog):
    import research.marketdata.collector as collector_mod

    monkeypatch.setattr(collector_mod, "WRITER_CHECK_INTERVAL_S", 0.02)
    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, writer, _, _ = make_collector(
        script, writer=FakeWriter(alive=False), duration_s=30, status_every_s=3600
    )
    timer = threading.Timer(10, collector.stop)  # safety net: never hang the suite
    timer.start()
    try:
        with caplog.at_level(logging.ERROR, logger="research.marketdata.collector"):
            collector.run()
    finally:
        timer.cancel()

    assert any("writer" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)
    assert writer.stop_calls == 1
    assert tracker.named("end_run")[0][3] == "error"


def test_dead_writer_detected_on_status_tick(caplog):
    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, _, _, _ = make_collector(
        script, writer=FakeWriter(alive=False), duration_s=30, status_every_s=0.02
    )
    timer = threading.Timer(10, collector.stop)
    timer.start()
    try:
        collector.run()
    finally:
        timer.cancel()
    assert tracker.named("end_run")[0][3] == "error"


def test_duplicate_coins_are_deduplicated_in_order():
    collector, tracker, _, built, _ = make_collector([], coins=("ETH", "BTC", "ETH"))
    collector.run()

    assert tracker.named("start_run")[0][2] == "coins=ETH,BTC channels=bbo,trades"
    assert [c[2] for c in tracker.named("start_activity")] == [22, 11]
    assert built[0].subscriptions == [("bbo", "ETH"), ("bbo", "BTC"), ("trades", "ETH"), ("trades", "BTC")]


def test_spill_path_passed_to_default_writer(tmp_path):
    collector = MarketDataCollector(
        ["BTC"], ["bbo"], FakeSession, object(), duration_s=1,
        tracker=FakeTracker(), spill_path=tmp_path / "unwritten.jsonl",
    )
    assert collector._writer._spill_path == tmp_path / "unwritten.jsonl"


def test_one_message_uses_one_connection_id():
    holder = {}

    class SwitchingWriter(FakeWriter):
        def submit(self, table, row):
            super().submit(table, row)
            holder["collector"]._connection_id = 999  # e.g. a concurrent close/reopen

    msg = trade_msg("BTC", 1_200, tid=1)
    msg["data"].append({**msg["data"][0], "tid": 2})
    script = [lambda ws: ws.connect(1_000), lambda ws: ws.message(msg, 1_210)]
    collector, tracker, writer, _, _ = make_collector(script, writer=SwitchingWriter())
    holder["collector"] = collector
    collector.run()

    (conn_id,) = [c[3] for c in tracker.named("open_connection")]
    assert [row["connection_id"] for row in writer.of(Trade.__table__)] == [conn_id, conn_id]


def test_hung_ws_close_cannot_be_double_closed(monkeypatch):
    import research.marketdata.collector as collector_mod

    monkeypatch.setattr(collector_mod, "WS_JOIN_TIMEOUT_S", 0.1)
    entered, release = threading.Event(), threading.Event()

    class HangingCloseTracker(FakeTracker):
        def close_connection(self, *args):
            super().close_connection(*args)
            entered.set()
            release.wait(10)  # the ws thread hangs inside the DB call

    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, _, _, _ = make_collector(script, tracker=HangingCloseTracker(), duration_s=0.05)
    try:
        collector.run()  # join times out; the fallback close must not run again
    finally:
        release.set()

    assert entered.is_set()
    assert len(tracker.named("close_connection")) == 1


def test_notes_prefix_comes_first_and_notes_fit_the_256_char_column():
    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, *_ = make_collector(
        script, coins=("BTC", "ETH"), raise_after=KeyboardInterrupt(), notes_prefix="by_volume=2")
    collector.run()
    assert tracker.named("start_run")[0][2] == "by_volume=2 coins=BTC,ETH channels=bbo,trades"

    collector, tracker, *_ = make_collector(
        script, coins=("BTC", "ETH"), raise_after=KeyboardInterrupt(), notes_prefix="x" * 300)
    collector.run()
    notes = tracker.named("start_run")[0][2]
    assert len(notes) == 256
    assert notes.endswith("...")


def l2_msg(coin, time, bid="99.0", ask="102.0"):
    side = lambda px: [] if px is None else [{"px": px, "sz": "2", "n": 1}]  # noqa: E731
    return {"channel": "l2Book", "data": {"coin": coin, "time": time, "levels": [side(bid), side(ask)]}}


def _bbo_rows(writer):
    return [row for table, row in writer.rows if table.name == "bbo"]


def test_bbo_requests_an_l2book_snapshot_per_coin():
    collector, tracker, writer, built, _ = make_collector(
        [lambda ws: ws.connect(1_000)], coins=("BTC", "ETH"), raise_after=KeyboardInterrupt())
    collector.run()
    assert built[0].snapshots == [("l2Book", "BTC"), ("l2Book", "ETH")]
    # the snapshot is not a data subscription: no connection_subscriptions row for l2Book
    assert {c[3] for c in tracker.named("add_subscription")} == {"bbo", "trades"}


def test_first_l2book_per_connection_is_stored_as_bbo_then_unsubscribed():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(l2_msg("BTC", 1_050), 1_060),
        lambda ws: ws.message(l2_msg("BTC", 1_070, bid="1.0"), 1_080),   # late extra: ignored
        lambda ws: ws.message(trade_msg("BTC", 1_090, tid=5), 1_095),
        lambda ws: ws.disconnect(),
        lambda ws: ws.connect(2_000),
        lambda ws: ws.message(l2_msg("BTC", 2_050, bid=None), 2_060),
    ]
    collector, tracker, writer, built, _ = make_collector(script, raise_after=KeyboardInterrupt())
    collector.run()

    rows = _bbo_rows(writer)
    assert [(r["server_time"], r["connection_id"]) for r in rows] == [(1_050, 101), (2_050, 102)]
    assert rows[0]["bid_px"] == 99 * PX and rows[0]["ask_px"] == 102 * PX and rows[0]["bid_n"] == 1
    assert rows[1]["bid_px"] is None and rows[1]["ask_px"] == 102 * PX
    assert built[0].unsubscribed == [("l2Book", "BTC"), ("l2Book", "BTC")]   # once per connection
    (trade,) = [row for table, row in writer.rows if table.name == "trades" and row["tid"] == 5]
    assert trade["best_bid_at_recv"] is None   # first trades message on the connection is the snapshot


def test_l2book_seed_feeds_trade_annotation():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(trade_msg("BTC", 900, tid=1), 1_010),       # subscribe replay
        lambda ws: ws.message(l2_msg("BTC", 1_050), 1_060),
        lambda ws: ws.message(trade_msg("BTC", 1_090, tid=2), 1_095),
    ]
    collector, tracker, writer, built, _ = make_collector(script, raise_after=KeyboardInterrupt())
    collector.run()
    (trade,) = [row for table, row in writer.rows if table.name == "trades" and row["tid"] == 2]
    assert (trade["best_bid_at_recv"], trade["best_ask_at_recv"]) == (99 * PX, 102 * PX)


def test_older_l2book_seed_does_not_override_a_newer_bbo_for_annotation():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(trade_msg("BTC", 900, tid=1), 1_010),
        lambda ws: ws.message(bbo_msg("BTC", 1_100, bid="100.0"), 1_110),
        lambda ws: ws.message(l2_msg("BTC", 1_050), 1_120),               # older block than the bbo
        lambda ws: ws.message(trade_msg("BTC", 1_130, tid=2), 1_135),
    ]
    collector, tracker, writer, built, _ = make_collector(script, raise_after=KeyboardInterrupt())
    collector.run()
    assert len(_bbo_rows(writer)) == 2                                     # both stored
    (trade,) = [row for table, row in writer.rows if table.name == "trades" and row["tid"] == 2]
    assert trade["best_bid_at_recv"] == 100 * PX


def test_l2book_ignored_when_bbo_not_requested_or_coin_unknown():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(l2_msg("BTC", 1_050), 1_060),
        lambda ws: ws.message(l2_msg("DOGE", 1_050), 1_060),
    ]
    tracker, writer = FakeTracker(), FakeWriter()
    built = []

    def ws_factory(**kw):
        ws = FakeWs(script, raise_after=KeyboardInterrupt(), **kw)
        built.append(ws)
        return ws

    collector = MarketDataCollector(
        ["BTC"], ["trades"], FakeSession, object(), duration_s=0.05, ws_client_factory=ws_factory,
        tracker=tracker, writer=writer, asset_sync=lambda s, c, coins, n: {k: COIN_IDS[k] for k in coins},
        clock_ms=FakeClock())
    collector.run()
    assert _bbo_rows(writer) == []
    assert getattr(built[0], "snapshots", []) == []


def test_malformed_l2book_still_unsubscribes_and_logs_once(caplog):
    bad = {"channel": "l2Book", "data": {"coin": "BTC", "levels": [[], []]}}   # no "time"
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bad, 1_010),
        lambda ws: ws.message(bad, 1_020),
    ]
    collector, tracker, writer, built, _ = make_collector(script, raise_after=KeyboardInterrupt())
    with caplog.at_level(logging.ERROR):
        collector.run()
    assert built[0].unsubscribed == [("l2Book", "BTC")]
    assert _bbo_rows(writer) == []
    assert len([r for r in caplog.records if "l2Book" in r.getMessage()]) == 1


def test_too_many_subscriptions_rejected_before_anything_starts():
    from research.marketdata.collector import MAX_WS_SUBSCRIPTIONS
    coins = [f"C{i}" for i in range(MAX_WS_SUBSCRIPTIONS // 3 + 1)]   # x (bbo, trades, l2Book)
    with pytest.raises(ValueError, match="subscriptions"):
        MarketDataCollector(coins, ["bbo", "trades"], FakeSession, object(), duration_s=1,
                            tracker=FakeTracker(), writer=FakeWriter())
    MarketDataCollector(coins, ["trades"], FakeSession, object(), duration_s=1,
                        tracker=FakeTracker(), writer=FakeWriter())          # 1 per coin: fine


class RecordingUi:
    def __init__(self, fail=False):
        self.snaps, self.fail = [], fail

    def tick(self, source):
        self.snaps.append(source())
        if self.fail:
            raise RuntimeError("ui bug")


def test_snapshot_counts_per_coin_outages_and_connection_state():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
        lambda ws: ws.message(bbo_msg("BTC", 1_200, bid="100.5"), 1_210),
        lambda ws: ws.message(trade_msg("ETH", 1_250, tid=3), 1_260),
        lambda ws: ws.disconnect(),                       # last packet 1_260
        lambda ws: ws.connect(3_260),                     # 2.0 s outage
    ]
    collector, *_ = make_collector(script, coins=("BTC", "ETH"), raise_after=KeyboardInterrupt())
    collector.run()
    snap = collector.snapshot()
    assert snap.run_id == 7 and snap.coins_requested == ["BTC", "ETH"]
    by = {c.coin: c for c in snap.coins}
    assert (by["BTC"].bbo_count, by["BTC"].trade_count) == (2, 0)
    assert (by["ETH"].bbo_count, by["ETH"].trade_count) == (0, 0)   # its only trade is the subscribe replay
    assert by["BTC"].bbo is None          # latest bbo is per connection; cleared at the reconnect
    assert (snap.outages, snap.outage_ms) == (1, 2_000)
    assert snap.reconnects == 0           # FakeWs reports 0; the real client counts


def test_ui_ticks_while_running_and_a_failing_ui_never_stops_collection(caplog):
    ui = RecordingUi()
    collector, tracker, *_ = make_collector([lambda ws: ws.connect(1_000)], ui=ui, ui_interval_s=0.01,
                                            duration_s=0.2)
    collector.run()
    assert len(ui.snaps) >= 3
    failing = RecordingUi(fail=True)
    collector, tracker, *_ = make_collector([lambda ws: ws.connect(1_000)], ui=failing,
                                            ui_interval_s=0.01, duration_s=0.2)
    with caplog.at_level(logging.ERROR):
        collector.run()
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert len([r for r in caplog.records if "dashboard" in r.getMessage()]) == 1   # logged once


def test_failing_ui_is_closed_and_not_ticked_again():
    class Failing:
        def __init__(self):
            self.ticks, self.closed = 0, 0

        def tick(self, snap):
            self.ticks += 1
            raise RuntimeError("render bug")

        def close(self):
            self.closed += 1

    ui = Failing()
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)], ui=ui, ui_interval_s=0.01, duration_s=0.15)
    collector.run()
    assert ui.ticks == 1 and ui.closed >= 1


def test_snapshot_elapsed_uses_the_run_clock_not_wall_time():
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)], raise_after=KeyboardInterrupt())
    assert collector.snapshot().elapsed_s == 0.0      # before run(): nothing elapsed
    collector.run()
    assert collector.snapshot().elapsed_s >= 0.0


def test_snapshot_cost_is_linear_in_coins():
    """Tripling the coins should about triple the snapshot time (it used to be quadratic: x9).
    Best-of-N timings and a growth ratio, not an absolute limit, so a busy machine can't flake it."""
    import time as _time

    def best_time(n):
        coins = [f"C{i}" for i in range(n)]
        collector, *_ = make_collector([], coins=("BTC",), raise_after=KeyboardInterrupt())
        collector._coins = coins
        collector._last_msg_ms = {(ch, c): 1 for c in coins for ch in ("bbo", "trades")}
        best = float("inf")
        for _ in range(15):
            t = _time.perf_counter()
            snap = collector.snapshot()
            best = min(best, _time.perf_counter() - t)
        assert len(snap.coins) == n and snap.coins[0].last_msg_ms == 1
        return best

    import statistics
    ratios = [best_time(600) / best_time(200) for _ in range(3)]
    assert statistics.median(ratios) < 7            # linear ~3; the old quadratic code gave ~9


def test_bbo_only_coins_subscribe_bbo_and_seed_but_not_trades():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(trade_msg("ETH", 1_050, tid=9), 1_060),     # ETH is bbo-only: dropped
        lambda ws: ws.message(trade_msg("BTC", 1_050, tid=8), 1_060),
    ]
    collector, tracker, writer, built, _ = make_collector(script, coins=("BTC", "ETH"), bbo_only=["ETH"],
                                                          raise_after=KeyboardInterrupt())
    collector.run()
    assert built[0].subscriptions == [("bbo", "BTC"), ("bbo", "ETH"), ("trades", "BTC")]
    assert built[0].snapshots == [("l2Book", "BTC"), ("l2Book", "ETH")]
    assert [row["tid"] for table, row in writer.rows if table.name == "trades"] == [8]
    assert ("trades", "ETH") not in collector._last_msg_ms            # no staleness for it either


def test_subscription_cap_counts_bbo_only_coins_as_two():
    from research.marketdata.collector import MAX_WS_SUBSCRIPTIONS
    full = [f"C{i}" for i in range(MAX_WS_SUBSCRIPTIONS // 3)]             # 333 x 3 = 999
    MarketDataCollector(full, ["bbo", "trades"], FakeSession, object(), duration_s=1,
                        tracker=FakeTracker(), writer=FakeWriter(), bbo_only=[])
    with pytest.raises(ValueError, match="subscriptions"):
        MarketDataCollector(full + ["P1"], ["bbo", "trades"], FakeSession, object(), duration_s=1,
                            tracker=FakeTracker(), writer=FakeWriter(), bbo_only=["P1"])   # 999 + 2
    MarketDataCollector(full[:-1] + ["P1"], ["bbo", "trades"], FakeSession, object(), duration_s=1,
                        tracker=FakeTracker(), writer=FakeWriter(), bbo_only=["P1"])       # 996 + 2


def test_unparseable_message_is_logged_with_its_coin_and_counted(caplog):
    bad = bbo_msg("BTC", 1_100)
    bad["data"]["bbo"][0]["px"] = "not-a-number"
    script = [lambda ws: ws.connect(1_000), lambda ws: ws.message(bad, 1_110), lambda ws: ws.message(bad, 1_120),
              lambda ws: ws.message(bbo_msg("BTC", 1_200), 1_210)]
    collector, tracker, writer, *_ = make_collector(script, raise_after=KeyboardInterrupt())
    with caplog.at_level(logging.ERROR):
        collector.run()
    errors = [r.getMessage() for r in caplog.records if "unparseable" in r.getMessage()]
    assert len(errors) == 1 and "BTC" in errors[0]                     # logged once per coin
    assert collector.snapshot().malformed == 2
    assert [r["server_time"] for t, r in writer.rows if t.name == "bbo"] == [1_200]   # good ones still stored


def test_coins_missing_from_asset_sync_are_dropped_and_logged(caplog):
    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, _, built, _ = make_collector(
        script, coins=("BTC", "ETH"), raise_after=KeyboardInterrupt(),
        asset_sync=lambda s, c, coins, now: {"BTC": COIN_IDS["BTC"]})
    with caplog.at_level(logging.WARNING, logger="research.marketdata.collector"):
        collector.run()

    assert {coin for _, coin in built[0].subscriptions} == {"BTC"}
    assert [c[2] for c in tracker.named("start_activity")] == [COIN_IDS["BTC"]]
    assert any("ETH" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


def test_no_coin_left_after_asset_sync_creates_no_run():
    collector, tracker, writer, built, _ = make_collector(
        [], asset_sync=lambda s, c, coins, now: {})
    with pytest.raises(ValueError, match="BTC"):
        collector.run()
    assert tracker.calls == [] and built == [] and not writer.started


class StubGuard:
    def __init__(self, verdicts, lowest=None):
        self.verdicts = list(verdicts)
        self.lowest_gb = lowest
        self.checks = 0

    def check(self):
        self.checks += 1
        return self.verdicts.pop(0) if len(self.verdicts) > 1 else self.verdicts[0]


def test_disk_guard_stop_ends_the_run_as_a_clean_shutdown(caplog):
    script = [lambda ws: ws.connect(1_000)]
    guard = StubGuard(["stop"], lowest=3.5)
    collector, tracker, writer, _, _ = make_collector(
        script, duration_s=30, status_every_s=0.02, disk_guard=guard
    )
    timer = threading.Timer(10, collector.stop)  # safety net: never hang the suite
    timer.start()
    try:
        with caplog.at_level(logging.ERROR, logger="research.marketdata.collector"):
            collector.run()
    finally:
        timer.cancel()
    assert guard.checks == 1
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert any("low disk space" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)
    assert collector.snapshot().disk_free_gb == 3.5


def test_disk_guard_is_checked_every_status_tick_and_warn_does_not_stop():
    script = [lambda ws: ws.connect(1_000)]
    guard = StubGuard(["warn"], lowest=12.0)
    collector, tracker, *_ = make_collector(script, duration_s=0.2, status_every_s=0.02, disk_guard=guard)
    collector.run()
    assert guard.checks >= 2
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert collector.snapshot().disk_free_gb == 12.0


def test_a_broken_disk_guard_never_stops_collection():
    class Broken:
        lowest_gb = None

        def check(self):
            raise RuntimeError("boom")

    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, *_ = make_collector(script, duration_s=0.15, status_every_s=0.02,
                                            disk_guard=Broken())
    collector.run()
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert collector.snapshot().disk_free_gb is None


def test_snapshot_disk_free_defaults_to_none_without_a_guard():
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)])
    assert collector.snapshot().disk_free_gb is None


def test_disk_guard_stop_sets_stopped_for_low_disk_and_a_normal_end_does_not():
    script = [lambda ws: ws.connect(1_000)]
    stopped, *_ = make_collector(script, duration_s=30, status_every_s=0.02,
                                 disk_guard=StubGuard(["stop"], lowest=3.5))
    stopped.run()
    assert stopped.stopped_for_low_disk is True
    normal, *_ = make_collector(script, duration_s=0.05, disk_guard=StubGuard(["ok"], lowest=50.0))
    normal.run()
    assert normal.stopped_for_low_disk is False


def test_disk_is_checked_before_collection_starts_and_a_low_start_never_subscribes(caplog):
    script = [lambda ws: ws.connect(1_000)]
    guard = StubGuard(["stop"], lowest=2.0)
    collector, tracker, writer, built, _ = make_collector(
        script, duration_s=30, status_every_s=3600, disk_guard=guard
    )
    timer = threading.Timer(10, collector.stop)  # safety net: never hang the suite
    timer.start()
    t0 = time.monotonic()
    try:
        with caplog.at_level(logging.ERROR, logger="research.marketdata.collector"):
            collector.run()
    finally:
        timer.cancel()
    assert time.monotonic() - t0 < 5          # far inside the first (3600 s) status tick
    assert guard.checks == 1
    assert built == []                         # no websocket was built or subscribed
    assert writer.stop_calls == 1
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert collector.stopped_for_low_disk is True
    assert any("low disk space" in r.getMessage() for r in caplog.records)


def test_disk_figure_is_known_from_the_start_when_space_is_fine():
    script = [lambda ws: ws.connect(1_000)]
    guard = StubGuard(["ok"], lowest=77.0)
    collector, *_ = make_collector(script, duration_s=0.05, status_every_s=3600, disk_guard=guard)
    collector.run()
    assert guard.checks == 1
    assert collector.snapshot().disk_free_gb == 77.0


def test_stale_runs_are_closed_before_the_new_run_starts():
    collector, tracker, _, _, _ = make_collector([lambda ws: ws.connect(1_000)])
    collector.run()
    assert tracker.order[:2] == ["close_stale", "start_run"] and tracker.stale_calls == [5_000]


def test_a_failing_stale_run_cleanup_does_not_prevent_collection(caplog):
    class Broken(FakeTracker):
        def close_stale(self, now_ms):
            raise RuntimeError("db hiccup")

    collector, tracker, *_ = make_collector([lambda ws: ws.connect(1_000)], tracker=Broken())
    assert collector.run() == 7
    assert "closing stale runs failed" in caplog.text and tracker.named("start_run")


def test_a_failing_status_line_never_ends_the_run_and_logs_once(caplog):
    collector, clock, tick = _status_driver()
    guard = StubGuard(["warn"], lowest=12.0)
    collector._disk_guard = guard

    def broken_stats():
        raise RuntimeError("stats bug")

    collector._writer.stats = broken_stats
    with caplog.at_level(logging.ERROR, logger="research.marketdata.collector"):
        tick()
        tick()
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "status" in errors[0].getMessage()
    assert guard.checks == 2                         # the disk check still ran on both ticks
    assert not collector._stop.is_set()


def test_a_failing_staleness_check_still_checks_the_disk(caplog, monkeypatch):
    collector, clock, tick = _status_driver()
    guard = StubGuard(["stop"], lowest=3.0)
    collector._disk_guard = guard
    monkeypatch.setattr(collector, "_log_staleness", lambda: (_ for _ in ()).throw(RuntimeError("stale bug")))
    with caplog.at_level(logging.ERROR, logger="research.marketdata.collector"):
        tick()
        tick()
    assert guard.checks == 2 and collector.stopped_for_low_disk is True
    assert len([r for r in caplog.records if "stale bug" in (r.exc_text or "") or "staleness" in r.getMessage()]) == 1


def test_a_status_tick_exception_inside_the_run_loop_does_not_end_the_run(monkeypatch):
    script = [lambda ws: ws.connect(1_000)]
    collector, tracker, *_ = make_collector(script, duration_s=0.2, status_every_s=0.02)
    from research.marketdata import dashboard
    monkeypatch.setattr(dashboard, "rss_mb", lambda: (_ for _ in ()).throw(RuntimeError("psutil gone")))
    collector.run()
    assert tracker.named("end_run")[0][3] == "shutdown"
