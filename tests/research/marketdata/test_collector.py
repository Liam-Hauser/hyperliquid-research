import json
import logging
import threading
import time

import pytest
import requests
import websocket
from _fakes import (
    COIN_IDS,
    PX,
    TIMEOUT,
    FakeClock,
    FakeFundingClient,
    FakeSession,
    FakeTracker,
    FakeWriter,
    ScriptSocket,
    SocketFactory,
    asset_ctx_msg,
    bbo_msg,
    funding_record,
    make_collector,
    real_ws_factory,
    run_with_safety,
    stop_run,
    trade_msg,
    wait_until,
)

from research.marketdata import collector as collector_mod
from research.marketdata import ws_client
from research.marketdata.collector import (
    FUNDING_SYNC_OFFSET_S,
    MarketDataCollector,
    next_funding_sync_ms,
)
from research.marketdata.schema import AssetCtx, Bbo, FundingRate, Trade

CLOSED = websocket.WebSocketConnectionClosedException


def test_message_routing():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(trade_msg("BTC", 900, tid=99), 1_005),  # replay
        lambda ws: ws.message(bbo_msg("BTC", 1_500, bid="100.0", ask="100.00000003"), 1_510),
        lambda ws: ws.message(trade_msg("BTC", 1_600), 1_610),
    ]
    collector, _, tracker, writer, _ = make_collector(script)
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
        # first trades message of the connection = replay, whatever its times
        lambda ws: ws.message(trade_msg("BTC", 1_150, tid=5), 1_120),
        # a later message is live even if the exchange clock is behind ours
        lambda ws: ws.message(trade_msg("BTC", 900, tid=6), 1_210),
    ]
    collector, _, _, writer, _ = make_collector(script)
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
    collector, _, tracker, writer, _ = make_collector(script, coins=("BTC", "ETH"))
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
        lambda ws: ws.message(trade_msg("BTC", 1_900, tid=99), 2_005),  # replay
        lambda ws: ws.message(trade_msg("BTC", 2_100), 2_110),
    ]
    collector, _, _, writer, _ = make_collector(script)
    collector.run()

    _snapshot, trade = writer.of(Trade.__table__)
    assert trade["mid_at_recv"] is None and trade["best_bid_at_recv"] is None


def test_one_sided_book_has_no_mid():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(trade_msg("BTC", 900, tid=99), 1_005),  # replay
        lambda ws: ws.message(bbo_msg("BTC", 1_100, ask=None), 1_110),
        lambda ws: ws.message(trade_msg("BTC", 1_200), 1_210),
    ]
    collector, _, _, writer, _ = make_collector(script)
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
    collector, _, tracker, _, _ = make_collector(script)
    collector.run()

    (close,) = tracker.named("close_connection")
    assert close[2] == "timeout"
    assert close[3] == 1_234


def test_disconnect_without_packets_uses_now():
    script = [lambda ws: ws.connect(1_000), lambda ws: ws.disconnect()]
    collector, _, tracker, _, _ = make_collector(script)
    collector.run()

    (close,) = tracker.named("close_connection")
    assert close[3] == 5_000  # FakeClock


def test_shutdown_closes_everything():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
        stop_run,
    ]
    session = FakeSession()
    collector, built, tracker, writer, _ = make_collector(
        script, coins=("BTC", "ETH"), duration_s=30,
        session_factory=lambda: session,
    )
    run_id = collector.run()

    assert run_id == 7
    assert session.committed  # asset sync committed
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
    collector, built, tracker, writer, _ = make_collector(script, duration_s=0.05)
    collector.run()

    assert writer.stop_calls == 1
    (close,) = tracker.named("close_connection")
    assert close[2] == "shutdown"
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_writer_stop_failure_still_closes_run():
    script = [lambda ws: ws.connect(1_000)]
    writer = FakeWriter(stop_exc=TimeoutError("still draining"))
    collector, _, tracker, writer, _ = make_collector(script, writer=writer)
    with pytest.raises(TimeoutError):
        collector.run()

    assert writer.stop_calls == 1
    assert len(tracker.named("end_activities")) == 1
    assert tracker.named("end_run")[0][3] == "error"


def test_ws_thread_crash_ends_run_with_error():
    script = [lambda ws: ws.connect(1_000)]
    collector, _, tracker, writer, _ = make_collector(script, raise_after=RuntimeError("boom"), duration_s=30)
    with pytest.raises(RuntimeError, match="boom"):
        collector.run()

    assert writer.stop_calls == 1
    assert len(tracker.named("close_connection")) == 1
    assert tracker.named("end_run")[0][3] == "error"


def test_parsers_receive_the_synced_grids(caplog):
    from research.marketdata import parsers
    parsers._warned.clear()
    off_grid = bbo_msg("BTC", 1_100)
    off_grid["data"]["bbo"][0]["sz"] = "5.55"      # BTC syncs with sz_decimals=1 below
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(off_grid, 1_110),
        lambda ws: ws.message(off_grid, 1_120),
    ]
    session = FakeSession([("BTC", 1, "perpetual")])
    with caplog.at_level(logging.WARNING):
        collector, _, _, writer, _ = make_collector(script, session_factory=lambda: session)
        collector.run()

    assert [row["bid_sz"] for row in writer.of(Bbo.__table__)] == [555_000_000, 555_000_000]   # never dropped
    assert len([r for r in caplog.records if "off BTC's grid" in r.getMessage()]) == 1


def test_asset_sync_failure_creates_no_run():
    def bad_sync(session, client, coins, now_ms):
        raise ValueError("unknown coins: NOPE")

    collector, built, tracker, writer, _ = make_collector([], asset_sync=bad_sync)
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
    collector, _, _, writer, _ = make_collector(script)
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
    collector, _, tracker, writer, _ = make_collector(script)
    with caplog.at_level(logging.ERROR, logger="research.marketdata.collector"):
        collector.run()

    assert any("bad subscription" in r.getMessage() for r in caplog.records)
    assert len(writer.of(Bbo.__table__)) == 1
    assert tracker.named("end_run")[0][3] == "shutdown"


def _status_driver(monkeypatch):
    """A collector whose status tick is driven by hand (no ws, no timing): returns
    (collector, clock, tick) where tick() runs one _log_status."""
    from types import SimpleNamespace

    clock = FakeClock(now=10_000)
    monkeypatch.setattr(collector_mod, "STALE_WARN_S", 1)
    monkeypatch.setattr(collector_mod, "now_ms", clock)
    collector, *_ = make_collector([])
    collector._ws = SimpleNamespace(reconnect_count=0)
    state = {"last": (time.monotonic(), {})}

    def tick():
        state["last"] = collector._log_status(state["last"])

    return collector, clock, tick


def _msgs(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_stale_warns_once_per_quiet_spell_and_logs_resumption(caplog, monkeypatch):
    collector, clock, tick = _status_driver(monkeypatch)
    collector._last_msg_ms[("trades", "ETH")] = 10_000
    collector._last_msg_ms[("bbo", "ETH")] = 10_000
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        clock.now = 11_000                      # quiet for exactly the 1 s limit: not stale yet
        tick()
        assert not _msgs(caplog, logging.WARNING)
        clock.now = 10_000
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


@pytest.mark.parametrize("channel", ["trades", "bbo"])
def test_resumed_then_quiet_again_between_ticks_does_both(caplog, monkeypatch, channel):
    collector, clock, tick = _status_driver(monkeypatch)
    collector._last_msg_ms[(channel, "ETH")] = 10_000
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        clock.now = 12_000
        tick()                                  # stale
        collector._last_msg_ms[(channel, "ETH")] = 13_000   # a message, then quiet again
        clock.now = 16_000
        tick()
    assert [m for m in _msgs(caplog, logging.INFO) if m.startswith("resumed:")] == [
        f"resumed: {channel} for ETH after 3 s quiet"]
    assert _msgs(caplog, logging.WARNING) == [
        f"stale: no {channel} message for ETH in 2 s", f"stale: no {channel} message for ETH in 3 s"]


def test_status_line_has_cpu_and_mem(caplog, monkeypatch):
    import re

    collector, _, tick = _status_driver(monkeypatch)
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        tick()
        tick()
    lines = [m for m in _msgs(caplog, logging.INFO) if m.startswith("status:")]
    assert len(lines) == 2
    for line in lines:
        assert re.search(r" cpu=\d+\.\d% mem=(\d+MB|\?)(?: |$)", line), line
    assert re.search(r"mem=\d+MB", lines[0])      # rss_mb works on this platform


def test_status_line_mem_unknown_when_rss_unreadable(caplog, monkeypatch):
    monkeypatch.setattr(collector_mod, "rss_mb", lambda: None)
    collector, _, tick = _status_driver(monkeypatch)
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        tick()
    (line,) = [m for m in _msgs(caplog, logging.INFO) if m.startswith("status:")]
    assert " mem=?" in line


def test_stop_ends_run_early():
    script = [lambda ws: ws.connect(1_000)]
    collector, _, tracker, _, _ = make_collector(script, duration_s=30)
    timer = threading.Timer(0.05, collector.stop)
    timer.start()
    collector.run()
    timer.join()
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_failed_connection_close_at_shutdown_still_stops_writer(caplog):
    class FailingCloseTracker(FakeTracker):
        def close_connection(self, *args):
            raise ConnectionError("db down")

    script = [lambda ws: ws.connect(1_000), stop_run]
    collector, _, tracker, writer, _ = make_collector(
        script, duration_s=30, tracker=FailingCloseTracker()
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

    collector, built, tracker, writer, _ = make_collector([], tracker=InterruptingTracker())
    assert collector.run() == 7

    assert built == [] and not writer.started and writer.stop_calls == 0
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_stop_during_open_retries_shuts_down_cleanly():
    class DeadOpenTracker(FakeTracker):
        def open_connection(self, run_id, init_ms):
            raise ConnectionError("db down")

    holder = {}

    class StoppingTracker(DeadOpenTracker):
        def open_connection(self, run_id, init_ms):
            holder["collector"].stop()
            return super().open_connection(run_id, init_ms)

    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
    ]
    collector, _, tracker, writer, _ = make_collector(script, tracker=StoppingTracker(), duration_s=30)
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
    collector, _, tracker, _, _ = make_collector(script, tracker=CloseFailsOnceTracker())
    collector.run()

    first, second = [c[3] for c in tracker.named("open_connection")]
    closes = tracker.named("close_connection")
    assert closes[0] == ("close_connection", first, "timeout", 1_234, 1, 0)
    assert closes[1][1] == second and closes[1][2] == "shutdown"
    order = [c[:2] if c[0] == "close_connection" else (c[0], c[-1]) for c in tracker.calls]
    assert order.index(("close_connection", first)) < order.index(("open_connection", second))


def test_ctrl_c_on_main_thread_wait_is_a_clean_shutdown():
    main = threading.current_thread()

    class InterruptingEvent(threading.Event):
        def wait(self, timeout=None):
            if threading.current_thread() is main and timeout is not None:
                raise KeyboardInterrupt
            return super().wait(timeout)

    script = [lambda ws: ws.connect(1_000)]
    collector, built, tracker, writer, _ = make_collector(script, duration_s=30)
    collector._stop = InterruptingEvent()
    assert collector.run() == 7

    assert built[0].stop_event.is_set()
    assert writer.stop_calls == 1
    assert len(tracker.named("close_connection")) == 1
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_ws_error_during_shutdown_ends_run_with_error():
    script = [lambda ws: ws.connect(1_000)]
    collector, _, tracker, writer, _ = make_collector(
        script, raise_after_stop=RuntimeError("late boom"), duration_s=0.05
    )
    with pytest.raises(RuntimeError, match="late boom"):
        collector.run()

    assert writer.stop_calls == 1
    assert len(tracker.named("close_connection")) == 1  # closed by the collector fallback
    assert tracker.named("end_run")[0][3] == "error"


def test_dead_writer_stops_run_with_error(monkeypatch, caplog):
    monkeypatch.setattr(collector_mod, "WRITER_CHECK_INTERVAL_S", 0.02)
    script = [lambda ws: ws.connect(1_000)]
    collector, _, tracker, writer, _ = make_collector(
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
    collector, _, tracker, _, _ = make_collector(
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
    collector, built, tracker, _, _ = make_collector([], coins=("ETH", "BTC", "ETH"))
    collector.run()

    assert tracker.named("start_run")[0][2] == "coins=ETH,BTC channels=bbo,trades"
    assert [c[2] for c in tracker.named("start_activity")] == [22, 11]
    assert built[0].subscriptions == [("bbo", "ETH"), ("bbo", "BTC"), ("trades", "ETH"), ("trades", "BTC")]


def test_one_message_uses_one_connection_id():
    holder = {}

    class SwitchingWriter(FakeWriter):
        def submit(self, table, row):
            super().submit(table, row)
            holder["collector"]._connection_id = 999  # e.g. a concurrent close/reopen

    msg = trade_msg("BTC", 1_200, tid=1)
    msg["data"].append({**msg["data"][0], "tid": 2})
    script = [lambda ws: ws.connect(1_000), lambda ws: ws.message(msg, 1_210)]
    collector, _, tracker, writer, _ = make_collector(script, writer=SwitchingWriter())
    holder["collector"] = collector
    collector.run()

    (conn_id,) = [c[3] for c in tracker.named("open_connection")]
    assert [row["connection_id"] for row in writer.of(Trade.__table__)] == [conn_id, conn_id]


def test_hung_ws_close_cannot_be_double_closed(monkeypatch):
    monkeypatch.setattr(collector_mod, "WS_JOIN_TIMEOUT_S", 0.1)
    entered, release = threading.Event(), threading.Event()

    class HangingCloseTracker(FakeTracker):
        def close_connection(self, *args):
            super().close_connection(*args)
            entered.set()
            release.wait(10)  # the ws thread hangs inside the DB call

    script = [lambda ws: ws.connect(1_000)]
    collector, _, tracker, _, _ = make_collector(script, tracker=HangingCloseTracker(), duration_s=0.05)
    try:
        collector.run()  # join times out; the fallback close must not run again
    finally:
        release.set()

    assert entered.is_set()
    assert len(tracker.named("close_connection")) == 1


def test_notes_prefix_comes_first_and_the_collector_does_not_truncate_them():
    script = [lambda ws: ws.connect(1_000), stop_run]
    collector, _, tracker, *_ = make_collector(
        script, coins=("BTC", "ETH"), notes_prefix="by_volume=2")
    collector.run()
    assert tracker.named("start_run")[0][2] == "by_volume=2 coins=BTC,ETH channels=bbo,trades"

    collector, _, tracker, *_ = make_collector(
        script, coins=("BTC", "ETH"), notes_prefix="x" * 300)
    collector.run()
    assert tracker.named("start_run")[0][2] == "x" * 300 + " coins=BTC,ETH channels=bbo,trades"   # cut at the tracker


def l2_msg(coin, time, bid="99.0", ask="102.0"):
    side = lambda px: [] if px is None else [{"px": px, "sz": "2", "n": 1}]  # noqa: E731
    return {"channel": "l2Book", "data": {"coin": coin, "time": time, "levels": [side(bid), side(ask)]}}


def _bbo_rows(writer):
    return [row for table, row in writer.rows if table.name == "bbo"]


def test_bbo_requests_an_l2book_snapshot_per_coin():
    collector, built, tracker, writer, _ = make_collector(
        [lambda ws: ws.connect(1_000), stop_run], coins=("BTC", "ETH"))
    collector.run()
    assert built[0].seeds == [("l2Book", "BTC"), ("l2Book", "ETH")]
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
        stop_run,
    ]
    collector, built, tracker, writer, _ = make_collector(script)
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
        stop_run,
    ]
    collector, built, tracker, writer, _ = make_collector(script)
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
        stop_run,
    ]
    collector, built, tracker, writer, _ = make_collector(script)
    collector.run()
    assert len(_bbo_rows(writer)) == 2                                     # both stored
    (trade,) = [row for table, row in writer.rows if table.name == "trades" and row["tid"] == 2]
    assert trade["best_bid_at_recv"] == 100 * PX


def test_l2book_ignored_when_bbo_not_requested_or_coin_unknown():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(l2_msg("BTC", 1_050), 1_060),    # a trades-only run: never stored
        lambda ws: ws.message(l2_msg("DOGE", 1_050), 1_060),   # not a requested coin
        stop_run,
    ]
    collector, built, _, writer, _ = make_collector(script, channels=("trades",))
    collector.run()
    assert _bbo_rows(writer) == []
    assert getattr(built[0], "unsubscribed", []) == []
    assert getattr(built[0], "seeds", []) == []


def test_malformed_l2book_still_unsubscribes_and_logs_once(caplog):
    bad = {"channel": "l2Book", "data": {"coin": "BTC", "levels": [[], []]}}   # no "time"
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bad, 1_010),
        lambda ws: ws.message(bad, 1_020),
        stop_run,
    ]
    collector, built, tracker, writer, _ = make_collector(script)
    with caplog.at_level(logging.ERROR):
        collector.run()
    assert built[0].unsubscribed == [("l2Book", "BTC")]
    assert _bbo_rows(writer) == []
    assert len([r for r in caplog.records if "l2Book" in r.getMessage()]) == 1


def test_too_many_subscriptions_rejected_before_anything_starts():
    from research.marketdata.collector import MAX_WS_SUBSCRIPTIONS
    coins = [f"C{i}" for i in range(MAX_WS_SUBSCRIPTIONS // 3 + 1)]   # x (bbo, trades, l2Book)
    with pytest.raises(ValueError, match="subscriptions"):
        MarketDataCollector(coins, ["bbo", "trades"], FakeSession, object(), duration_s=1, writer=FakeWriter())
    MarketDataCollector(coins, ["trades"], FakeSession, object(), duration_s=1, writer=FakeWriter())   # 1 per coin: fine


class RecordingUi:
    def __init__(self, fail=False):
        self.snaps, self.fail = [], fail

    def tick(self, source):
        self.snaps.append(source())
        if self.fail:
            raise RuntimeError("ui bug")

    def close(self):
        pass


def test_snapshot_counts_per_coin_outages_and_connection_state():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(bbo_msg("BTC", 1_100), 1_110),
        lambda ws: ws.message(bbo_msg("BTC", 1_200, bid="100.5"), 1_210),
        lambda ws: ws.message(trade_msg("ETH", 1_250, tid=3), 1_260),
        lambda ws: ws.disconnect(),                       # last packet 1_260
        lambda ws: ws.connect(3_260),                     # 2.0 s outage
        stop_run,
    ]
    collector, *_ = make_collector(script, coins=("BTC", "ETH"))
    collector.run()
    snap = collector.snapshot()
    assert snap.run_id == 7 and [c.coin for c in snap.coins] == ["BTC", "ETH"]
    by = {c.coin: c for c in snap.coins}
    assert (by["BTC"].bbo_count, by["BTC"].trade_count) == (2, 0)
    assert (by["ETH"].bbo_count, by["ETH"].trade_count) == (0, 0)   # its only trade is the subscribe replay
    assert (by["BTC"].bid_px, by["BTC"].ask_px) == (None, None)   # latest bbo is per connection; cleared at the reconnect
    assert (snap.outages, snap.outage_ms) == (1, 2_000)
    assert snap.reconnects == 0           # ScriptedWs reports 0; the real client counts


def test_ui_ticks_while_running_and_a_failing_ui_never_stops_collection(caplog):
    ui = RecordingUi()
    collector, _, tracker, *_ = make_collector([lambda ws: ws.connect(1_000)], ui=ui, ui_interval_s=0.01,
                                            duration_s=0.2)
    collector.run()
    assert len(ui.snaps) >= 3
    failing = RecordingUi(fail=True)
    collector, _, tracker, *_ = make_collector([lambda ws: ws.connect(1_000)], ui=failing,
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


def test_snapshot_elapsed_uses_the_run_clock_not_wall_time(monkeypatch):
    collector, *_ = make_collector([lambda ws: ws.connect(1_000), stop_run])
    monkeypatch.setattr(collector_mod, "now_ms", lambda: 5_000)
    assert collector.snapshot().now_ms == 5_000       # what rates and ages are measured against
    assert collector.snapshot().elapsed_s == 0.0      # before run(): nothing elapsed
    collector.run()
    assert collector.snapshot().elapsed_s >= 0.0


def test_snapshot_cost_is_linear_in_coins():
    """Tripling the coins should about triple the snapshot time (it used to be quadratic: x9).
    Best-of-N timings and a growth ratio, not an absolute limit, so a busy machine can't flake it."""
    import time as _time

    def best_time(n):
        coins = [f"C{i}" for i in range(n)]
        collector, *_ = make_collector([], coins=("BTC",))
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
        stop_run,
    ]
    collector, built, tracker, writer, _ = make_collector(script, coins=("BTC", "ETH"), bbo_only=["ETH"])
    collector.run()
    assert built[0].subscriptions == [("bbo", "BTC"), ("bbo", "ETH"), ("trades", "BTC")]
    assert built[0].seeds == [("l2Book", "BTC"), ("l2Book", "ETH")]
    assert [row["tid"] for table, row in writer.rows if table.name == "trades"] == [8]
    assert ("trades", "ETH") not in collector._last_msg_ms            # no staleness for it either


def test_subscription_cap_counts_bbo_only_coins_as_two():
    from research.marketdata.collector import MAX_WS_SUBSCRIPTIONS
    full = [f"C{i}" for i in range(MAX_WS_SUBSCRIPTIONS // 3)]             # 333 x 3 = 999

    def build(coins, bbo_only):
        MarketDataCollector(coins, ["bbo", "trades"], FakeSession, object(), duration_s=1, writer=FakeWriter(), bbo_only=bbo_only)

    build(full, [])
    with pytest.raises(ValueError, match="subscriptions"):
        build(full + ["P1"], ["P1"])            # 999 + 2
    build(full[:-1] + ["P1"], ["P1"])           # 996 + 2


def test_unparseable_message_is_logged_with_its_coin_and_counted(caplog):
    bad = bbo_msg("BTC", 1_100)
    bad["data"]["bbo"][0]["px"] = "not-a-number"
    script = [lambda ws: ws.connect(1_000), lambda ws: ws.message(bad, 1_110), lambda ws: ws.message(bad, 1_120),
              lambda ws: ws.message(bbo_msg("BTC", 1_200), 1_210)]
    collector, _, tracker, writer, *_ = make_collector(script)
    with caplog.at_level(logging.ERROR):
        collector.run()
    errors = [r.getMessage() for r in caplog.records if "unparseable" in r.getMessage()]
    assert len(errors) == 1 and "BTC" in errors[0]                     # logged once per coin
    assert collector.snapshot().malformed == 2
    assert [r["server_time"] for t, r in writer.rows if t.name == "bbo"] == [1_200]   # good ones still stored


def test_coins_missing_from_asset_sync_are_dropped_and_logged(caplog):
    script = [lambda ws: ws.connect(1_000), stop_run]
    collector, built, tracker, _, _ = make_collector(
        script, coins=("BTC", "ETH"),
        asset_sync=lambda s, c, coins, now: {"BTC": COIN_IDS["BTC"]})
    with caplog.at_level(logging.WARNING, logger="research.marketdata.collector"):
        collector.run()

    assert {coin for _, coin in built[0].subscriptions} == {"BTC"}
    assert [c[2] for c in tracker.named("start_activity")] == [COIN_IDS["BTC"]]
    assert any("ETH" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


def test_no_coin_left_after_asset_sync_creates_no_run():
    collector, built, tracker, writer, _ = make_collector(
        [], asset_sync=lambda s, c, coins, now: {})
    with pytest.raises(ValueError, match="BTC"):
        collector.run()
    assert tracker.calls == [] and built == [] and not writer.started


class StubGuard:
    def __init__(self, verdicts, lowest=None):
        self.verdicts = list(verdicts)
        self.lowest_gb = lowest
        self.stop_gb = 5.0
        self.checks = 0

    def check(self):
        self.checks += 1
        return self.verdicts.pop(0) if len(self.verdicts) > 1 else self.verdicts[0]


def test_disk_guard_stop_ends_the_run_as_a_clean_shutdown(caplog):
    script = [lambda ws: ws.connect(1_000)]
    guard = StubGuard(["stop"], lowest=3.5)
    collector, _, tracker, writer, _ = make_collector(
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
    collector, _, tracker, *_ = make_collector(script, duration_s=0.2, status_every_s=0.02, disk_guard=guard)
    collector.run()
    assert guard.checks >= 2
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert collector.snapshot().disk_free_gb == 12.0


def test_a_broken_disk_guard_never_stops_collection():
    class Broken:
        lowest_gb = None
        stop_gb = 5.0

        def check(self):
            raise RuntimeError("boom")

    script = [lambda ws: ws.connect(1_000)]
    collector, _, tracker, *_ = make_collector(script, duration_s=0.15, status_every_s=0.02,
                                            disk_guard=Broken())
    collector.run()
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert collector.snapshot().disk_free_gb is None


def test_snapshot_disk_free_defaults_to_none_without_a_guard():
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)])
    assert collector.snapshot().disk_free_gb is None
    assert collector.snapshot().disk_stop_gb == 5.0


def test_snapshot_carries_the_guards_stop_level():
    guard = StubGuard(["ok"], lowest=50.0)
    guard.stop_gb = 25.0
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)], disk_guard=guard)
    assert collector.snapshot().disk_stop_gb == 25.0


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
    collector, built, tracker, writer, _ = make_collector(
        script, duration_s=30, status_every_s=3600, disk_guard=guard
    )
    safety_net = threading.Event()               # never hang the suite; firing it would mean the run did not stop alone
    timer = threading.Timer(10, lambda: (safety_net.set(), collector.stop()))
    timer.start()
    try:
        with caplog.at_level(logging.ERROR, logger="research.marketdata.collector"):
            collector.run()
    finally:
        timer.cancel()
    assert not safety_net.is_set()            # stopped at the first check, not at the first (3600 s) status tick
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
    collector, _, tracker, _, _ = make_collector([lambda ws: ws.connect(1_000)])
    collector.run()
    assert tracker.order[:2] == ["close_stale", "start_run"] and tracker.stale_calls == [5_000]


def test_a_failing_stale_run_cleanup_does_not_prevent_collection(caplog):
    class Broken(FakeTracker):
        def close_stale(self, now_ms):
            raise RuntimeError("db hiccup")

    collector, _, tracker, *_ = make_collector([lambda ws: ws.connect(1_000)], tracker=Broken())
    assert collector.run() == 7
    assert "closing stale runs failed" in caplog.text and tracker.named("start_run")


def test_a_failing_status_line_never_ends_the_run_and_logs_once(caplog, monkeypatch):
    collector, clock, tick = _status_driver(monkeypatch)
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
    collector, clock, tick = _status_driver(monkeypatch)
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
    collector, _, tracker, *_ = make_collector(script, duration_s=0.2, status_every_s=0.02)
    monkeypatch.setattr(collector_mod, "rss_mb", lambda: (_ for _ in ()).throw(RuntimeError("psutil gone")))
    collector.run()
    assert tracker.named("end_run")[0][3] == "shutdown"


# -- scenarios: reconnect storms, Ctrl+C at every stage, DB trouble and load -----------------


def at(clock, ms, value):
    def step():
        clock.now = ms
        return value

    return step


def test_reconnect_storm_twenty_cycles(monkeypatch):
    """20 connect/drop cycles with data in between (real ws client): 20 connection rows opened and
    closed with ended_ms = last packet, no row without a connection, no bbo leaking across
    connections, every replay unannotated."""
    clock = FakeClock(1_000)
    holder = {}
    socks = []
    for i in range(20):
        base = 10_000 * (i + 1)
        bid = f"{100 + i}.0"
        socks.append(ScriptSocket([
            at(clock, base + 1, json.dumps(trade_msg("BTC", base, tid=i * 10 + 1))),  # snapshot
            at(clock, base + 2, json.dumps(trade_msg("BTC", base, tid=i * 10 + 2))),  # live, no bbo yet
            at(clock, base + 3, json.dumps(bbo_msg("BTC", base, bid=bid, ask=f"{101 + i}.0"))),
            at(clock, base + 5, json.dumps(trade_msg("BTC", base, tid=i * 10 + 3))),  # live, this book
            at(clock, base + 9, CLOSED("dropped")),
        ]))

    def stop_step():
        holder["c"].stop()
        return TIMEOUT

    socks.append(ScriptSocket([stop_step]))
    monkeypatch.setattr(ws_client, "now_ms", clock)
    monkeypatch.setattr(ws_client, "BACKOFF_INITIAL_S", 0.001)
    monkeypatch.setattr(ws_client, "BACKOFF_MAX_S", 0.001)
    collector, _, tracker, writer, _ = make_collector(ws_factory=real_ws_factory(monkeypatch, socks), clock=clock,
                                                      duration_s=30)
    holder["c"] = collector
    run_with_safety(collector)

    opened = tracker.opened_ids()
    assert len(opened) == 21
    assert sorted(tracker.closed_ids()) == opened  # each closed exactly once
    closes = tracker.named("close_connection")
    assert [c[3] for c in closes[:20]] == [10_000 * (i + 1) + 5 for i in range(20)]
    assert {c[2] for c in closes[:20]} == {"close"} and closes[20][2] == "shutdown"
    assert all(row["connection_id"] is not None for _t, row in writer.rows)

    trades = {r["tid"]: r for r in writer.of(Trade.__table__)}
    for i in range(20):
        conn = opened[i]
        snap, early, live = trades[i * 10 + 1], trades[i * 10 + 2], trades[i * 10 + 3]
        assert {snap["connection_id"], early["connection_id"], live["connection_id"]} == {conn}
        assert snap["best_bid_at_recv"] is None and snap["mid_at_recv"] is None
        assert early["best_bid_at_recv"] is None  # previous connection's book never leaks
        assert live["best_bid_at_recv"] == (100 + i) * PX
    assert len(writer.of(Bbo.__table__)) == 20
    subs = tracker.named("add_subscription")
    assert len(subs) == 21 * 2


def test_trade_before_any_bbo_and_bid_side_null():
    """Live trade before any bbo -> NULL *_at_recv; after a bbo with an empty bid side the trade has
    best_ask set, best_bid and mid NULL."""
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(trade_msg("BTC", 900, tid=1), 1_001),  # snapshot
        lambda ws: ws.message(trade_msg("BTC", 1_010, tid=2), 1_011),  # live, no book yet
        lambda ws: ws.message(bbo_msg("BTC", 1_020, bid=None), 1_021),
        lambda ws: ws.message(trade_msg("BTC", 1_030, tid=3), 1_031),
    ]
    collector, _, _, writer, _ = make_collector(script)
    collector.run()
    t = {r["tid"]: r for r in writer.of(Trade.__table__)}
    assert (t[2]["best_bid_at_recv"], t[2]["best_ask_at_recv"], t[2]["mid_at_recv"]) == (None, None, None)
    assert (t[3]["best_bid_at_recv"], t[3]["best_ask_at_recv"], t[3]["mid_at_recv"]) == (None, 101 * PX, None)
    (b,) = writer.of(Bbo.__table__)
    assert (b["bid_px"], b["bid_sz"], b["bid_n"]) == (None, None, None)


def test_out_of_order_server_time_stored_as_received():
    """bbo/trade messages whose server_time goes backwards are stored in arrival order, unchanged."""
    times = [1_500, 1_200, 1_900, 1_100]
    script = [lambda ws: ws.connect(1_000)]
    script += [lambda ws, t=t: ws.message(bbo_msg("BTC", t), 2_000) for t in times]
    script += [lambda ws, i=i, t=t: ws.message(trade_msg("BTC", t, tid=10 + i), 2_000) for i, t in enumerate(times)]
    collector, _, _, writer, _ = make_collector(script)
    collector.run()
    assert [r["server_time"] for r in writer.of(Bbo.__table__)] == times
    assert [r["server_time"] for r in writer.of(Trade.__table__)] == times


@pytest.mark.parametrize("requested, other_table", [(("bbo",), Trade.__table__), (("trades",), Bbo.__table__)])
def test_message_on_unrequested_channel_is_dropped(caplog, requested, other_table):
    """Messages on a channel that was not requested are dropped (stored data always matches
    coverage()), logged once per (channel, coin), and do not count as trades or feed staleness."""
    script = [lambda ws: ws.connect(1_000)]
    for i in range(3):
        script += [lambda ws, i=i: ws.message(trade_msg("BTC", 1_100 + i, tid=i), 1_100 + i),
                   lambda ws, i=i: ws.message(trade_msg("ETH", 1_100 + i, tid=i), 1_100 + i),
                   lambda ws, i=i: ws.message(bbo_msg("BTC", 1_200 + i), 1_200 + i),
                   lambda ws, i=i: ws.message(bbo_msg("ETH", 1_200 + i), 1_200 + i)]
    collector, _, tracker, writer, _ = make_collector(script, coins=("BTC", "ETH"), channels=requested,
                                                duration_s=0.05)
    with caplog.at_level(logging.WARNING, logger="research.marketdata.collector"):
        collector.run()
    assert writer.of(other_table) == []
    assert len(writer.rows) == 6
    dropped = [r.getMessage() for r in caplog.records if "unrequested channel" in r.getMessage()]
    assert len(dropped) == 2 and any("BTC" in m for m in dropped) and any("ETH" in m for m in dropped)
    assert set(collector._last_msg_ms) == {(requested[0], "BTC"), (requested[0], "ETH")}
    expected_trades = 6 if requested == ("trades",) else 0
    assert tracker.named("close_connection")[0][5] == expected_trades


def test_unknown_coin_logged_once_across_reconnects(caplog):
    """Messages for an unrequested coin over several connections: dropped, warned once in total."""
    script = []
    for k in range(3):
        script += [lambda ws, k=k: ws.connect(1_000 * k),
                   lambda ws, k=k: ws.message(bbo_msg("DOGE", 1_000 * k + 1), 1_000 * k + 1),
                   lambda ws: ws.disconnect()]
    collector, _, _, writer, _ = make_collector(script)
    with caplog.at_level(logging.WARNING, logger="research.marketdata.collector"):
        collector.run()
    assert writer.rows == []
    assert sum("DOGE" in r.getMessage() for r in caplog.records) == 1


def test_db_retry_waits_follow_the_delay_table_and_repeat_the_last():
    collector, *_ = make_collector()
    waits, calls = [], []
    collector._stop.wait = lambda delay: waits.append(delay) or False

    def flaky():
        calls.append(1)
        if len(calls) <= 7:
            raise ConnectionError("db down")
        return "ok"

    assert collector._retry_db("x", flaky) == "ok"
    assert waits == [1, 2, 5, 10, 30, 30, 30]


def test_db_retry_gives_up_once_stop_is_set():
    collector, *_ = make_collector()
    collector.stop()

    def always_down():
        raise ConnectionError("db down")

    assert collector._retry_db("x", always_down) is None


def test_open_connection_fails_three_times_then_data_attributed(monkeypatch):
    """DB down at connect (open_connection fails 3x; real ws client): every stored row carries the
    eventually-opened connection id."""
    monkeypatch.setattr("research.marketdata.collector.DB_RETRY_DELAYS_S", (0.001,))
    class Flaky(FakeTracker):
        left = 3

        def open_connection(self, run_id, init_ms):
            if self.left:
                self.left -= 1
                raise ConnectionError("db down")
            return super().open_connection(run_id, init_ms)

    holder = {}

    def stop_step():
        holder["c"].stop()
        return TIMEOUT

    sock = ScriptSocket([json.dumps(bbo_msg("BTC", 1)), json.dumps(trade_msg("BTC", 2)), stop_step])
    collector, _, tracker, writer, _ = make_collector(ws_factory=real_ws_factory(monkeypatch, [sock]), tracker=Flaky(),
                                                      duration_s=30)
    holder["c"] = collector
    run_with_safety(collector)
    (conn,) = tracker.opened_ids()
    assert len(writer.rows) == 2 and all(r["connection_id"] == conn for _t, r in writer.rows)
    assert tracker.closed_ids() == [conn]
    assert len(tracker.named("add_subscription")) == 2


def test_duration_elapses_during_reconnect_backoff_shuts_down_promptly(monkeypatch):
    """Every connect fails and the backoff is 30 s; a 0.1 s duration still ends the run in well under
    a second (the backoff waits on the stop event)."""
    backoff_s = 30.0
    factory = SocketFactory([OSError("refused")] * 50)
    monkeypatch.setattr(ws_client, "BACKOFF_INITIAL_S", backoff_s)
    monkeypatch.setattr(ws_client, "BACKOFF_MAX_S", backoff_s)
    collector, _, tracker, writer, _ = make_collector(
        ws_factory=real_ws_factory(monkeypatch, factory), duration_s=0.1)
    started = time.monotonic()
    run_with_safety(collector)
    assert time.monotonic() - started < backoff_s / 3      # waiting out the backoff would take all of it
    assert len(factory.calls) == 1
    assert tracker.opened_ids() == [] and writer.stop_calls == 1
    assert tracker.named("end_run")[0][3] == "shutdown"


# -- Ctrl+C at every stage ----------------------------------------------------------------


def _assert_all_closed_once(tracker):
    assert sorted(tracker.closed_ids()) == tracker.opened_ids()
    if tracker.named("start_run"):
        assert len(tracker.named("end_run")) == 1
        assert len(tracker.named("end_activities")) == 1


def test_ctrl_c_during_asset_sync_propagates_with_nothing_opened():
    """Ctrl+C inside asset sync: KeyboardInterrupt propagates; no run, ws or writer was created."""
    def sync(*_a):
        raise KeyboardInterrupt

    collector, built, tracker, writer, _ = make_collector(asset_sync=sync)
    with pytest.raises(KeyboardInterrupt):
        collector.run()
    assert tracker.calls == [] and built == [] and not writer.started


def test_ctrl_c_during_start_run_propagates_with_nothing_opened():
    """Ctrl+C inside start_run: KeyboardInterrupt propagates; no run row to close, writer never started."""
    class T(FakeTracker):
        def start_run(self, *a):
            raise KeyboardInterrupt

    collector, _, tracker, writer, _ = make_collector([], tracker=T())
    with pytest.raises(KeyboardInterrupt):
        collector.run()
    assert tracker.calls == [] and not writer.started and writer.stop_calls == 0


def test_ctrl_c_during_writer_stop_after_reconnects_closes_each_row_once():
    """Ctrl+C inside writer.stop() after several reconnects: every connection closed exactly once,
    activities and run ended, KeyboardInterrupt propagates."""
    script = []
    for k in range(4):
        script += [lambda ws, k=k: ws.connect(1_000 * k), lambda ws, k=k: ws.message(bbo_msg("BTC", k), 1_000 * k + 1)]
        if k < 3:
            script.append(lambda ws: ws.disconnect())
    collector, _, tracker, writer, _ = make_collector(script, writer=FakeWriter(stop_exc=KeyboardInterrupt()),
                                                duration_s=0.05)
    with pytest.raises(KeyboardInterrupt):
        collector.run()
    _assert_all_closed_once(tracker)
    assert len(tracker.opened_ids()) == 4
    assert writer.stop_calls == 1
    assert tracker.named("end_run") == [("end_run", 7, 5_000, "error")]


def test_writer_submit_raising_is_contained_per_message(monkeypatch):
    """A writer.submit bug on one message (ValueError) is logged by the ws client; the connection
    stays up and later messages are still stored."""
    class W(FakeWriter):
        def submit(self, table, row):
            if row["server_time"] == 2:
                raise ValueError("bug")
            super().submit(table, row)

    holder = {}

    def stop_step():
        holder["c"].stop()
        return TIMEOUT

    raw = [json.dumps(bbo_msg("BTC", t)) for t in (1, 2, 3)] + [stop_step]
    collector, _, tracker, writer, _ = make_collector(ws_factory=real_ws_factory(monkeypatch, [ScriptSocket(raw)]), writer=W(),
                                                      duration_s=30)
    holder["c"] = collector
    run_with_safety(collector)
    assert [r["server_time"] for r in writer.of(Bbo.__table__)] == [1, 3]
    assert [c[2] for c in tracker.named("close_connection")] == ["shutdown"]


def test_status_log_survives_stop_from_another_thread():
    """stop() from a different thread mid-run (e.g. a signal handler) ends the run 'shutdown' promptly."""
    duration_s = 30
    collector, _, tracker, _, _ = make_collector([lambda ws: ws.connect(1)], duration_s=duration_s)
    threading.Timer(0.05, collector.stop).start()
    started = time.monotonic()
    collector.run()
    assert time.monotonic() - started < duration_s / 3     # running out the duration would take all of it
    assert tracker.named("end_run")[0][3] == "shutdown"
    _assert_all_closed_once(tracker)


def test_a_long_freeze_logs_one_sleep_line_and_no_status_burst(monkeypatch, caplog):
    """The wall clock jumps 3 h between two loop wakes (and the monotonic clock 40 s: a sleeping laptop's
    clocks disagree about how long it was gone): one WARNING with the window, and the 40 s of missed status
    ticks are skipped, not replayed as a burst."""
    real_monotonic, skipped = time.monotonic, [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + skipped[0])
    holder = {}

    class SleepyStatusWriter:
        every_s = 0.02              # the loop wakes every 10 ms

        def __init__(self):
            self.calls = 0

        def maybe_write(self, snapshot_fn, now):
            self.calls += 1
            if self.calls == 3:
                holder["clock"].now += 3 * 3600 * 1000
                skipped[0] += 40.0

        def set_process(self, cpu, rss):
            pass

    script = [lambda ws: ws.connect(1_000), lambda ws: time.sleep(0.4), stop_run]
    collector, _, _, _, clock = make_collector(script, duration_s=3600, status_every_s=1.0,
                                               status_writer=SleepyStatusWriter())
    holder["clock"] = clock
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        collector.run()

    messages = [r.getMessage() for r in caplog.records]
    (at,) = [i for i, m in enumerate(messages) if "asleep or frozen" in m]
    assert messages[at] == ("system was asleep or frozen for 3h00m (1970-01-01 00:00:05 -> 03:00:05 UTC); "
                            "data in that window may be missing")
    assert caplog.records[at].levelno == logging.WARNING
    assert sum(m.startswith("status:") for m in messages[at:]) <= 1


# -- activeAssetCtx -------------------------------------------------------------------------------

ALL_CHANNELS = ("bbo", "trades", "activeAssetCtx")


def numbered_sync(session, client, coins, now_ms):
    return {c: i for i, c in enumerate(coins, 1)}


def test_ctx_change_only():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(asset_ctx_msg(), 1_010),
        lambda ws: ws.message(asset_ctx_msg(), 1_020),
        lambda ws: ws.message(asset_ctx_msg(), 1_030),
        lambda ws: ws.message(asset_ctx_msg(oraclePx="60484.0"), 1_040),
    ]
    collector, _, tracker, writer, _ = make_collector(script, channels=ALL_CHANNELS)
    collector.run()

    (conn_id,) = tracker.opened_ids()
    first, second = writer.of(AssetCtx.__table__)
    assert first == {
        "coin_id": 11, "connection_id": conn_id, "local_recv_time": 1_010,
        "oracle_px": 6_048_360_000_000, "mark_px": 6_044_600_000_000, "mid_px": 6_044_450_000_000,
        "impact_bid_px": 6_044_400_000_000, "impact_ask_px": 6_044_500_000_000,
        "premium": -638_189_500, "funding": 3_147_600, "open_interest": 3_619_867_150_000,
    }
    assert (second["local_recv_time"], second["oracle_px"]) == (1_040, 6_048_400_000_000)
    assert collector.snapshot().ctx_rows == 2 and collector._ctx_skipped == 2
    assert collector._malformed == 0


def test_ctx_first_message_after_reconnect_is_stored():
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(asset_ctx_msg(), 1_010),
        lambda ws: ws.disconnect(),
        lambda ws: ws.connect(2_000),
        lambda ws: ws.message(asset_ctx_msg(), 2_010),
    ]
    collector, _, tracker, writer, _ = make_collector(script, channels=ALL_CHANNELS)
    collector.run()

    first_conn, second_conn = tracker.opened_ids()
    rows = writer.of(AssetCtx.__table__)
    assert [(r["connection_id"], r["local_recv_time"]) for r in rows] == [(first_conn, 1_010), (second_conn, 2_010)]


def test_ctx_staleness_clock_runs_for_stored_and_skipped_messages():
    script = [lambda ws: ws.connect(1_000), lambda ws: ws.message(asset_ctx_msg(), 1_010),
              lambda ws: ws.message(asset_ctx_msg(), 1_020)]
    collector, *_ = make_collector(script, channels=ALL_CHANNELS)
    collector.run()
    assert collector._last_msg_ms[("activeAssetCtx", "BTC")] == 1_020


def test_ctx_not_subscribed_for_spot_or_bbo_only(monkeypatch):
    coins = ["BTC", "@107", "@166"]
    collector, built, *_ = make_collector([lambda ws: ws.connect(1_000)], coins=coins, channels=ALL_CHANNELS,
                                          bbo_only=["@166"], asset_sync=numbered_sync)
    collector.run()
    assert built[0].subscriptions == [
        ("bbo", "BTC"), ("bbo", "@107"), ("bbo", "@166"),
        ("trades", "BTC"), ("trades", "@107"),
        ("activeAssetCtx", "BTC"),
    ]
    # the limit counts 6 channel subscriptions plus the l2Book seed of each of the 3 bbo coins: 9
    monkeypatch.setattr("research.marketdata.collector.MAX_WS_SUBSCRIPTIONS", 9)
    make_collector([], coins=coins, channels=ALL_CHANNELS, bbo_only=["@166"])
    monkeypatch.setattr("research.marketdata.collector.MAX_WS_SUBSCRIPTIONS", 8)
    with pytest.raises(ValueError, match="subscriptions"):
        make_collector([], coins=coins, channels=ALL_CHANNELS, bbo_only=["@166"])


def test_ctx_unrequested_channel_dropped(caplog):
    script = [lambda ws: ws.connect(1_000), lambda ws: ws.message(asset_ctx_msg("@107"), 1_010)]
    collector, _, _, writer, _ = make_collector(script, coins=["BTC", "@107"], channels=ALL_CHANNELS,
                                                asset_sync=numbered_sync)
    with caplog.at_level(logging.WARNING):
        collector.run()
    assert writer.of(AssetCtx.__table__) == []
    assert ("activeAssetCtx", "@107") not in collector._last_msg_ms
    assert any("unrequested channel" in r.getMessage() for r in caplog.records)


def test_ctx_coins_limits_subscription():
    coins = ["BTC", "ETH", "@142"]
    script = [lambda ws: ws.connect(1_000), lambda ws: ws.message(asset_ctx_msg("ETH"), 1_010),
              lambda ws: ws.message(asset_ctx_msg("BTC"), 1_020)]
    collector, built, _, writer, _ = make_collector(script, coins=coins, channels=ALL_CHANNELS,
                                                    asset_sync=numbered_sync, ctx_coins=["BTC"])
    collector.run()
    assert [s for s in built[0].subscriptions if s[0] == "activeAssetCtx"] == [("activeAssetCtx", "BTC")]
    assert [r["coin_id"] for r in writer.of(AssetCtx.__table__)] == [1]      # ETH's ctx is unrequested


def test_ctx_record_without_a_connection_is_dropped_and_counted():
    script = [lambda ws: ws.message(asset_ctx_msg(), 1_010)]       # no on_connect: no connection row
    collector, _, _, writer, _ = make_collector(script, channels=ALL_CHANNELS)
    collector.run()
    assert writer.of(AssetCtx.__table__) == [] and collector._dropped_unattributed == 1


# -- hourly funding sync --------------------------------------------------------------------------------

HOUR_MS = 3_600_000


def _funding_run(client, fetches_wanted, *, coins=("BTC",), clock=None, **kwargs):
    """Run a collector until the funding thread made ``fetches_wanted`` fetches and its rows reached the writer."""
    holder = {}

    def wait_then_stop(ws):
        client.wait_for_calls(fetches_wanted)
        wait_until(lambda: holder["collector"]._funding_cycles_done >= 1)
        stop_run(ws)

    collector, _, _, writer, _ = make_collector([wait_then_stop], coins=coins, duration_s=60, funding_client=client,
                                                asset_sync=numbered_sync, clock=clock, **kwargs)
    holder["collector"] = collector
    collector.run()
    return collector, writer


def test_funding_sync_submits_rows():
    client = FakeFundingClient({"BTC": [funding_record(t) for t in (1_000, 2_000, 3_000)]})
    now = 10 * HOUR_MS + 5_000
    collector, writer = _funding_run(client, 1, clock=FakeClock(now))

    assert writer.of(FundingRate.__table__) == [
        {"coin_id": 1, "server_time": t, "funding_rate": 12_500_000, "premium": 400_000_000}
        for t in (1_000, 2_000, 3_000)
    ]
    assert client.calls == [("BTC", now - 6 * HOUR_MS, now)]
    assert collector.funding_sync_errors == 0


def test_funding_sync_failure_is_counted_not_raised(caplog):
    client = FakeFundingClient({"ETH": [funding_record(1_000)], "kPEPE": [funding_record(2_000)]},
                               fail={"BTC": requests.HTTPError("500")})
    with caplog.at_level(logging.WARNING):
        collector, writer = _funding_run(client, 3, coins=("BTC", "ETH", "kPEPE"))

    assert sorted(r["coin_id"] for r in writer.of(FundingRate.__table__)) == [2, 3]
    assert collector.funding_sync_errors == 1
    assert sum("funding sync" in r.getMessage() and "BTC" in r.getMessage() for r in caplog.records) == 1
    assert writer.stop_calls == 1   # the run ended normally


def test_funding_sync_skips_spot_and_bbo_only():
    client = FakeFundingClient()
    _funding_run(client, 2, coins=("BTC", "@107", "@166", "xyz:BIRD"), channels=ALL_CHANNELS, bbo_only=["@166"])
    assert sorted(t for t, *_ in client.calls) == ["BIRD", "BTC"]


def test_funding_sync_runs_every_hour_at_the_offset_past_the_hour():
    offset_ms = FUNDING_SYNC_OFFSET_S * 1000
    assert next_funding_sync_ms(10 * HOUR_MS + 5_000) == 10 * HOUR_MS + offset_ms
    assert next_funding_sync_ms(10 * HOUR_MS + offset_ms) == 11 * HOUR_MS + offset_ms   # strictly after now
    assert next_funding_sync_ms(10 * HOUR_MS + offset_ms + 1) == 11 * HOUR_MS + offset_ms


def test_no_funding_thread_without_a_funding_client():
    collector, *_ = make_collector([lambda ws: None])
    collector.run()
    assert not [t for t in threading.enumerate() if t.name == "marketdata-funding"]
    assert collector._funding_cycles_done == 0


def test_funding_rows_are_not_submitted_once_stop_is_set(caplog):
    holder = {}

    class StoppingClient(FakeFundingClient):
        def fetch_funding_history(self, dex, ticker, start_ms, end_ms):
            records = super().fetch_funding_history(dex, ticker, start_ms, end_ms)
            holder["collector"].stop()   # the run ends while the request is in flight
            return records

    client = StoppingClient({"BTC": [funding_record(1_000)], "ETH": [funding_record(2_000)]})
    collector, _, _, writer, _ = make_collector([lambda ws: client.wait_for_calls(1)], coins=("BTC", "ETH"),
                                                duration_s=60, funding_client=client, asset_sync=numbered_sync)
    holder["collector"] = collector
    with caplog.at_level(logging.INFO):
        collector.run()
    assert writer.of(FundingRate.__table__) == []
    assert collector.funding_sync_errors == 1 and [c[0] for c in client.calls] == ["BTC"]
    assert any("funding sync" in r.getMessage() and "BTC" in r.getMessage() for r in caplog.records)
