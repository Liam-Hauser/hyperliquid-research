"""Scenario tests: the collector orchestrator under reconnect storms, interrupts, DB trouble and load
(fake tracker/writer; the real HyperliquidWsClient over scripted sockets where it matters)."""

import json
import logging
import threading
import time

import pytest
import websocket

from _scn_fakes import (
    PX,
    TIMEOUT,
    FakeClock,
    FakeTracker,
    FakeWriter,
    ScriptedWs,
    ScriptSocket,
    SocketFactory,
    bbo_msg,
    make_collector,
    real_ws_factory,
    run_with_safety,
    trade_msg,
)
from research.marketdata.schema import Bbo, Trade

CLOSED = websocket.WebSocketConnectionClosedException
FAST_BACKOFF = {"backoff_initial_s": 0.001, "backoff_max_s": 0.001}


def at(clock, ms, value):
    def step():
        clock.now = ms
        return value

    return step


def scripted(script):
    return lambda **kw: ScriptedWs(script, **kw)


def test_reconnect_storm_twenty_cycles():
    """20 connect/drop cycles with data in between (real ws client): 20 connection rows opened and
    closed with ended_ms = last packet, no row without a connection, no bbo leaking across
    connections, every subscribe snapshot unannotated."""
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
    collector, tracker, writer = make_collector(real_ws_factory(socks, **FAST_BACKOFF), clock=clock)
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
    collector, _tracker, writer = make_collector(scripted(script), duration_s=0.05)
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
    collector, _tracker, writer = make_collector(scripted(script), duration_s=0.05)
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
    collector, tracker, writer = make_collector(scripted(script), coins=("BTC", "ETH"), channels=requested,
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
    collector, _tracker, writer = make_collector(scripted(script), duration_s=0.05)
    with caplog.at_level(logging.WARNING, logger="research.marketdata.collector"):
        collector.run()
    assert writer.rows == []
    assert sum("DOGE" in r.getMessage() for r in caplog.records) == 1


def test_open_connection_fails_three_times_then_data_attributed():
    """DB down at connect (open_connection fails 3x; real ws client): waits 1,2,5 s are recorded and
    every stored row carries the eventually-opened connection id."""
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
    waits = []
    collector, tracker, writer = make_collector(real_ws_factory([sock]), tracker=Flaky(), db_retry_wait=waits.append)
    holder["c"] = collector
    run_with_safety(collector)
    assert waits == [1, 2, 5]
    (conn,) = tracker.opened_ids()
    assert len(writer.rows) == 2 and all(r["connection_id"] == conn for _t, r in writer.rows)
    assert tracker.closed_ids() == [conn]


def test_duration_elapses_during_reconnect_backoff_shuts_down_promptly():
    """Every connect fails and the backoff is 30 s; a 0.1 s duration still ends the run in well under
    a second (the backoff waits on the stop event)."""
    factory = SocketFactory([OSError("refused")] * 50)
    collector, tracker, writer = make_collector(
        real_ws_factory(factory, backoff_initial_s=30.0, backoff_max_s=30.0), duration_s=0.1)
    started = time.monotonic()
    run_with_safety(collector)
    assert time.monotonic() - started < 1.5
    assert factory.calls == 1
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

    built = []
    collector, tracker, writer = make_collector(lambda **kw: built.append(kw), asset_sync=sync)
    with pytest.raises(KeyboardInterrupt):
        collector.run()
    assert tracker.calls == [] and built == [] and not writer.started


def test_ctrl_c_during_start_run_propagates_with_nothing_opened():
    """Ctrl+C inside start_run: KeyboardInterrupt propagates; no run row to close, writer never started."""
    class T(FakeTracker):
        def start_run(self, *a):
            raise KeyboardInterrupt

    collector, tracker, writer = make_collector(scripted([]), tracker=T())
    with pytest.raises(KeyboardInterrupt):
        collector.run()
    assert tracker.calls == [] and not writer.started and writer.stop_calls == 0


def test_ctrl_c_during_first_connect_closes_everything_once():
    """Ctrl+C while the first connection row is being opened (ws thread): clean 'shutdown', the run
    and activities end once, no connection row exists to close."""
    class T(FakeTracker):
        def open_connection(self, run_id, init_ms):
            raise KeyboardInterrupt

    collector, tracker, writer = make_collector(scripted([lambda ws: ws.connect(1_000)]), tracker=T())
    assert run_with_safety(collector) == 7
    _assert_all_closed_once(tracker)
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert writer.stop_calls == 1


def test_ctrl_c_in_steady_state_on_ws_thread_closes_connection_once():
    """KeyboardInterrupt raised on the ws thread while handling a message (real ws client): the
    connection row is closed exactly once by the shutdown fallback, run ends 'shutdown'."""
    class W(FakeWriter):
        def submit(self, table, row):
            super().submit(table, row)
            if len(self.rows) == 2:
                raise KeyboardInterrupt

    raw = [json.dumps(bbo_msg("BTC", t)) for t in range(5)]
    collector, tracker, writer = make_collector(real_ws_factory([ScriptSocket(raw)]), writer=W())
    assert run_with_safety(collector) == 7
    _assert_all_closed_once(tracker)
    assert len(tracker.opened_ids()) == 1
    assert len(writer.rows) == 2 and writer.stop_calls == 1
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_ctrl_c_during_writer_stop_after_reconnects_closes_each_row_once():
    """Ctrl+C inside writer.stop() after several reconnects: every connection closed exactly once,
    activities and run ended, KeyboardInterrupt propagates."""
    script = []
    for k in range(4):
        script += [lambda ws, k=k: ws.connect(1_000 * k), lambda ws, k=k: ws.message(bbo_msg("BTC", k), 1_000 * k + 1)]
        if k < 3:
            script.append(lambda ws: ws.disconnect())
    collector, tracker, writer = make_collector(scripted(script), writer=FakeWriter(stop_exc=KeyboardInterrupt()),
                                                duration_s=0.05)
    with pytest.raises(KeyboardInterrupt):
        collector.run()
    _assert_all_closed_once(tracker)
    assert len(tracker.opened_ids()) == 4
    assert tracker.named("end_run")[0][3] == "error"


def test_stale_channel_warns_once_per_tick_without_reconnecting(caplog):
    """One coin never sends trades: exactly one staleness WARNING per status tick for it (bbo is
    fresh) and the collector never reconnects."""
    clock = FakeClock(5_000)

    def fresh_bbo(ws):
        clock.now = 7_000
        ws.message(bbo_msg("BTC", 7_000), 7_000)

    script = [lambda ws: ws.connect(5_000), fresh_bbo]
    collector, tracker, _writer = make_collector(scripted(script), clock=clock, duration_s=0.25,
                                                 status_every_s=0.03, stale_warn_s=1)
    with caplog.at_level(logging.INFO, logger="research.marketdata.collector"):
        collector.run()
    ticks = [r for r in caplog.records if r.getMessage().startswith("status:")]
    stale = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    # Each tick logs its warnings right after its status line: at most one per tick, and every
    # tick after the bbo arrived (all but possibly a first one racing the ws thread) has one.
    per_tick = []
    for r in caplog.records:
        if r.getMessage().startswith("status:"):
            per_tick.append(0)
        elif r.levelno == logging.WARNING and per_tick:
            per_tick[-1] += 1
    assert len(ticks) >= 3
    assert max(per_tick) == 1 and sum(per_tick) >= len(ticks) - 1
    assert all("trades" in m and "BTC" in m for m in stale)
    assert len(tracker.opened_ids()) == 1


def test_on_message_throughput():
    """20k synthetic bbo+trade messages through _on_message with a no-op writer run at >= 5k msg/s."""
    class NoopWriter(FakeWriter):
        def submit(self, table, row):
            pass

    collector, _tracker, _writer = make_collector(scripted([]), writer=NoopWriter())
    collector._coin_ids = {"BTC": 11}
    collector._connection_id = 101
    msgs = []
    for i in range(10_000):
        msgs.append(bbo_msg("BTC", i, bid=f"{100 + i % 7}.5", ask=f"{108 + i % 5}.25"))
        msgs.append(trade_msg("BTC", i, tid=i))
    started = time.perf_counter()
    for i, m in enumerate(msgs):
        collector._on_message(m, i)
    elapsed = time.perf_counter() - started
    assert len(msgs) / elapsed >= 5_000, f"{len(msgs) / elapsed:.0f} msg/s"
    assert collector._num_packets == 20_000 and collector._num_trades == 10_000


def test_writer_submit_raising_is_contained_per_message():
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
    collector, tracker, writer = make_collector(real_ws_factory([ScriptSocket(raw)]), writer=W())
    holder["c"] = collector
    run_with_safety(collector)
    assert [r["server_time"] for r in writer.of(Bbo.__table__)] == [1, 3]
    assert [c[2] for c in tracker.named("close_connection")] == ["shutdown"]


def test_status_log_survives_stop_from_another_thread():
    """stop() from a different thread mid-run (e.g. a signal handler) ends the run 'shutdown' promptly."""
    collector, tracker, _w = make_collector(scripted([lambda ws: ws.connect(1)]), duration_s=30)
    threading.Timer(0.05, collector.stop).start()
    started = time.monotonic()
    collector.run()
    assert time.monotonic() - started < 2
    assert tracker.named("end_run")[0][3] == "shutdown"
    _assert_all_closed_once(tracker)
