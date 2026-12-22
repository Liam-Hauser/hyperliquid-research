import json
import logging
import threading
import time

import pytest
import websocket
from _fakes import TIMEOUT, FakeClock, Recorder, ScriptSocket, SocketFactory

from research.marketdata import ws_client
from research.marketdata.ws_client import WS_URL, DisconnectInfo, HyperliquidWsClient

BBO_RAW = json.dumps({"channel": "bbo", "data": {"coin": "BTC", "time": 1, "bbo": [None, None]}})
PONG_RAW = json.dumps({"channel": "pong"})
CLOSED = websocket.WebSocketConnectionClosedException
REAL_WAIT = ws_client.wait_before_reconnect


@pytest.fixture
def make_client(monkeypatch):
    """A client over ``factory``'s sockets and ``clock``, reporting into ``rec``. ``sleep(seconds)``
    replaces the reconnect wait (default: record it); ``callbacks`` replace the recording ones."""

    def make(factory, clock, rec, *, sleep=None, **callbacks):
        sleep = sleep or rec.sleeps.append
        monkeypatch.setattr(ws_client, "create_socket", factory)
        monkeypatch.setattr(ws_client, "now_ms", clock)
        monkeypatch.setattr(ws_client, "wait_before_reconnect", lambda stop, seconds: sleep(seconds))
        recording = {
            "on_message": lambda msg, ms: rec.messages.append((msg, ms)),
            "on_connect": rec.connects.append,
            "on_subscribed": lambda ch, coin, ms: rec.subscribed.append((ch, coin, ms)),
            "on_disconnect": rec.disconnects.append,
        }
        return HyperliquidWsClient(**{**recording, **callbacks})

    return make


def stop_then_timeout(stop):
    def step():
        stop.set()
        return websocket.WebSocketTimeoutException("timed out")

    return step


def sub_msg(channel, coin):
    return {"method": "subscribe", "subscription": {"type": channel, "coin": coin}}


def test_subscribes_after_connect_and_resubscribes_after_drop(make_client, monkeypatch):
    stop = threading.Event()
    clock = FakeClock()
    rec = Recorder()
    sock1 = ScriptSocket([BBO_RAW, websocket.WebSocketConnectionClosedException("gone")])
    sock2 = ScriptSocket([BBO_RAW, stop_then_timeout(stop)])
    factory = SocketFactory([sock1, sock2])
    monkeypatch.setattr(ws_client, "RECV_POLL_S", 0.5)
    client = make_client(factory, clock, rec)
    client.subscribe("bbo", "BTC")
    client.subscribe("trades", "BTC")
    client.subscribe("bbo", "BTC")  # duplicate is ignored

    client.run(stop)

    expected_subs = [sub_msg("bbo", "BTC"), sub_msg("trades", "BTC")]
    assert factory.calls == [(WS_URL, 10.0), (WS_URL, 10.0)]  # default connect timeout
    assert sock1.timeouts == [0.5] and sock2.timeouts == [0.5]  # then recv poll
    assert sock1.sent == expected_subs
    assert sock2.sent == expected_subs
    assert [(ch, coin) for ch, coin, _ in rec.subscribed] == [
        ("bbo", "BTC"),
        ("trades", "BTC"),
        ("bbo", "BTC"),
        ("trades", "BTC"),
    ]
    assert len(rec.connects) == 2
    assert [m for m, _ in rec.messages] == [json.loads(BBO_RAW)] * 2
    assert [d.reason for d in rec.disconnects] == ["close", "shutdown"]
    assert rec.sleeps == [1.0]
    assert client.reconnect_count == 1
    assert sock2.closed


def test_ping_when_idle_and_timeout(make_client):
    stop = threading.Event()
    clock = FakeClock(1_000)
    rec = Recorder()

    def advance_then_timeout(to_ms):
        def step():
            clock.now = to_ms
            return websocket.WebSocketTimeoutException("timed out")

        return step

    sock = ScriptSocket(
        [
            BBO_RAW,  # last packet at t=1_000
            advance_then_timeout(20_999),  # idle < 20 s: no ping
            advance_then_timeout(21_000),  # idle 20 s: ping
            advance_then_timeout(50_999),  # 29.999 s after ping: still waiting
            advance_then_timeout(51_000),  # 30 s after ping, nothing received: dead
        ]
    )
    factory = SocketFactory([sock])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        stop.set()

    client = make_client(factory, clock, rec, sleep=sleep)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}] * 2      # 21_000 and, 20 s later, 50_999: still unanswered
    assert rec.messages == [(json.loads(BBO_RAW), 1_000)]
    assert len(rec.disconnects) == 1
    info = rec.disconnects[0]
    assert (info.reason, info.initiator, info.last_packet_ms) == ("timeout", "network", 1_000)
    assert info.detail == "no packet for 30 s after ping"
    assert sock.timeouts == [1.0]  # default recv poll
    assert sock.closed
    assert rec.sleeps == [1.0]


def test_pong_resets_heartbeat(make_client):
    stop = threading.Event()
    clock = FakeClock(1_000)
    rec = Recorder()

    def at(to_ms, value):
        def step():
            clock.now = to_ms
            return value

        return step

    timeout = websocket.WebSocketTimeoutException("timed out")
    sock = ScriptSocket(
        [
            at(21_000, timeout),  # idle since connect at 1_000: ping
            at(22_000, PONG_RAW),  # pong arrives
            at(40_999, timeout),  # 19.999 s since the last ping sent: no new ping, and no timeout
            at(51_000, timeout),  # 30 s after the first ping, but the pong cleared it: second ping, no timeout
            stop_then_timeout(stop),
        ]
    )
    client = make_client(SocketFactory([sock]), clock, rec)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}, {"method": "ping"}]
    assert rec.messages == [({"channel": "pong"}, 22_000)]
    assert [d.reason for d in rec.disconnects] == ["shutdown"]


def test_busy_connection_pings_every_20_s(make_client):
    """A connection whose recv never times out (a message every second) still pings 20 s after the last
    ping was sent: the server drops clients that send nothing for 60 s, however much it sends them."""
    stop = threading.Event()
    clock = FakeClock(1_000)
    rec = Recorder()
    ping_times: list[int] = []

    def data_at(to_ms):
        def step():
            clock.now = to_ms
            return BBO_RAW

        return step

    script = [data_at(1_000 + 1_000 * i) for i in range(1, 66)]  # 65 fake seconds of data
    script.append(stop_then_timeout(stop))
    sock = ScriptSocket(script)
    original_send = sock.send

    def send(payload):
        original_send(payload)
        if json.loads(payload) == {"method": "ping"}:
            ping_times.append(clock.now)

    sock.send = send
    client = make_client(SocketFactory([sock]), clock, rec)
    client.run(stop)

    assert ping_times == [21_000, 41_000, 61_000]
    assert len(rec.messages) == 65
    assert [d.reason for d in rec.disconnects] == ["shutdown"]


def test_a_ping_sent_on_the_data_path_is_cleared_by_the_next_packet(make_client):
    """A ping sent while data flows arms the dead-socket rule, and the next packet disarms it."""
    stop = threading.Event()
    clock = FakeClock(1_000)
    rec = Recorder()

    def at(to_ms, value):
        def step():
            clock.now = to_ms
            return value

        return step

    timeout = websocket.WebSocketTimeoutException("timed out")
    sock = ScriptSocket(
        [
            at(21_000, BBO_RAW),  # 20 s since connect without sending: ping on the data path
            at(22_000, BBO_RAW),  # any packet clears the outstanding ping
            at(40_999, timeout),  # 19.999 s since that ping: nothing
            at(51_000, timeout),  # 30 s after the data-path ping: not a timeout (cleared); ping again
            stop_then_timeout(stop),
        ]
    )
    client = make_client(SocketFactory([sock]), clock, rec)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}, {"method": "ping"}]
    assert [d.reason for d in rec.disconnects] == ["shutdown"]


def test_server_close(make_client):
    stop = threading.Event()
    clock = FakeClock(5_000)
    rec = Recorder()
    sock = ScriptSocket([BBO_RAW, websocket.WebSocketConnectionClosedException("Connection to remote host was lost.")])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        stop.set()

    client = make_client(SocketFactory([sock]), clock, rec, sleep=sleep)
    client.run(stop)

    assert len(rec.disconnects) == 1
    info = rec.disconnects[0]
    assert (info.reason, info.initiator, info.last_packet_ms) == ("close", "exchange", 5_000)
    assert sock.closed


def test_close_frame_counts_as_server_close(make_client):
    # websocket-client's recv() returns "" when it receives a close frame.
    stop = threading.Event()
    rec = Recorder()
    sock = ScriptSocket([""])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        stop.set()

    client = make_client(SocketFactory([sock]), FakeClock(), rec, sleep=sleep)
    client.run(stop)

    assert [(d.reason, d.initiator, d.last_packet_ms) for d in rec.disconnects] == [("close", "exchange", None)]
    assert rec.messages == []


def test_socket_error_is_error_network_with_the_full_detail(make_client):
    stop = threading.Event()
    rec = Recorder()
    sock = ScriptSocket([OSError("x" * 500)])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        stop.set()

    client = make_client(SocketFactory([sock]), FakeClock(), rec, sleep=sleep)
    client.run(stop)

    info = rec.disconnects[0]
    assert (info.reason, info.initiator) == ("error", "network")
    assert info.detail == repr(OSError("x" * 500))   # cut once, at the tracker


def test_backoff_doubles_and_caps(make_client, monkeypatch):
    for max_s, expected in [(60.0, [1.0, 2.0, 4.0, 8.0]), (5.0, [1.0, 2.0, 4.0, 5.0])]:
        stop = threading.Event()
        rec = Recorder()
        factory = SocketFactory([OSError("refused")] * 4)

        def sleep(seconds, rec=rec, stop=stop):
            rec.sleeps.append(seconds)
            if len(rec.sleeps) == 4:
                stop.set()

        monkeypatch.setattr(ws_client, "BACKOFF_MAX_S", max_s)
        client = make_client(factory, FakeClock(), rec, sleep=sleep)
        client.run(stop)

        assert rec.sleeps == expected
        assert len(factory.calls) == 4
        assert rec.connects == []
        assert rec.disconnects == []
        assert client.reconnect_count == 0


def test_backoff_resets_after_long_connection(make_client):
    stop = threading.Event()
    clock = FakeClock(0)
    rec = Recorder()

    def close_at(to_ms):
        def step():
            clock.now = to_ms
            return websocket.WebSocketConnectionClosedException("gone")

        return step

    # Fail twice (backoff grows to 4), then a connection lasting 61 s resets it.
    long_lived = ScriptSocket([close_at(61_000)])
    factory = SocketFactory([OSError("a"), OSError("b"), long_lived, OSError("c")])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        if len(rec.sleeps) == 4:
            stop.set()

    client = make_client(factory, clock, rec, sleep=sleep)
    client.run(stop)

    assert rec.sleeps == [1.0, 2.0, 1.0, 2.0]


def test_stop_sends_shutdown(make_client):
    stop = threading.Event()
    clock = FakeClock(7_000)
    rec = Recorder()
    sock = ScriptSocket([BBO_RAW, stop_then_timeout(stop)])
    client = make_client(SocketFactory([sock]), clock, rec)

    client.run(stop)

    assert sock.closed
    assert rec.disconnects == [DisconnectInfo("shutdown", "us", None, 7_000)]
    assert rec.sleeps == []


def test_stop_already_set_does_not_connect(make_client):
    stop = threading.Event()
    stop.set()
    rec = Recorder()
    factory = SocketFactory([])
    make_client(factory, FakeClock(), rec).run(stop)
    assert factory.calls == []
    assert rec.disconnects == []


def test_callback_exception_does_not_disconnect(caplog, make_client):
    stop = threading.Event()
    rec = Recorder()
    second = json.dumps({"channel": "trades", "data": []})
    sock = ScriptSocket([BBO_RAW, second, stop_then_timeout(stop)])

    def on_message(msg, ms):
        rec.messages.append((msg, ms))
        if msg["channel"] == "bbo":
            raise ValueError("boom")

    client = make_client(SocketFactory([sock]), FakeClock(), rec, on_message=on_message)
    with caplog.at_level(logging.ERROR, logger="research.marketdata.ws_client"):
        client.run(stop)

    assert [m["channel"] for m, _ in rec.messages] == ["bbo", "trades"]
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert errors[0].exc_info[0] is ValueError


def test_subscribe_while_connected_is_sent_by_run_thread(make_client):
    stop = threading.Event()
    rec = Recorder()
    holder = {}

    def subscribe_from_elsewhere():
        holder["client"].subscribe("trades", "ETH")
        return BBO_RAW

    sock = ScriptSocket([subscribe_from_elsewhere, BBO_RAW, stop_then_timeout(stop)])
    client = make_client(SocketFactory([sock]), FakeClock(), rec)
    holder["client"] = client
    client.subscribe("bbo", "ETH")

    client.run(stop)

    assert sock.sent == [sub_msg("bbo", "ETH"), sub_msg("trades", "ETH")]
    assert [(ch, coin) for ch, coin, _ in rec.subscribed] == [("bbo", "ETH"), ("trades", "ETH")]


def test_concurrent_duplicate_subscribes_are_sent_once(make_client):
    stop = threading.Event()
    rec = Recorder()
    sock = ScriptSocket([stop_then_timeout(stop)])
    client = make_client(SocketFactory([sock]), FakeClock(), rec)
    threads = [threading.Thread(target=client.subscribe, args=("bbo", "BTC")) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    client.run(stop)
    assert sock.sent == [sub_msg("bbo", "BTC")]


@pytest.mark.parametrize("bad", ["not json", "[1, 2]"])
def test_undecodable_packet_is_logged_not_fatal(bad, caplog, make_client):
    stop = threading.Event()
    rec = Recorder()
    sock = ScriptSocket([bad, BBO_RAW, stop_then_timeout(stop)])
    client = make_client(SocketFactory([sock]), FakeClock(), rec)
    with caplog.at_level(logging.ERROR, logger="research.marketdata.ws_client"):
        client.run(stop)
    assert [m for m, _ in rec.messages] == [json.loads(BBO_RAW)]
    assert [d.reason for d in rec.disconnects] == ["shutdown"]


def test_connect_timeout_separate_from_recv_poll(make_client, monkeypatch):
    stop = threading.Event()
    rec = Recorder()
    sock = ScriptSocket([stop_then_timeout(stop)])
    factory = SocketFactory([sock])
    monkeypatch.setattr(ws_client, "RECV_POLL_S", 0.25)
    monkeypatch.setattr(ws_client, "CONNECT_TIMEOUT_S", 3.0)
    client = make_client(factory, FakeClock(), rec)
    client.subscribe("bbo", "BTC")

    client.run(stop)

    assert factory.calls == [(WS_URL, 3.0)]
    assert sock.timeouts == [0.25]


def unsub_msg(channel, coin):
    return {"method": "unsubscribe", "subscription": {"type": channel, "coin": coin}}


def test_seed_subscriptions_follow_data_subscriptions_on_every_connection(make_client):
    stop = threading.Event()
    rec = Recorder()
    sock1 = ScriptSocket([BBO_RAW, websocket.WebSocketConnectionClosedException("gone")])
    sock2 = ScriptSocket([BBO_RAW, stop_then_timeout(stop)])
    client = make_client(SocketFactory([sock1, sock2]), FakeClock(), rec)
    client.subscribe_seed("l2Book", "BTC")          # requested first, still sent after data subs
    client.subscribe("bbo", "BTC")
    client.subscribe_seed("l2Book", "BTC")          # duplicate ignored

    client.run(stop)

    expected = [sub_msg("bbo", "BTC"), sub_msg("l2Book", "BTC")]
    assert sock1.sent == expected and sock2.sent == expected
    # snapshot subscriptions are not data subscriptions: no on_subscribed callback
    assert [(ch, coin) for ch, coin, _ in rec.subscribed] == [("bbo", "BTC"), ("bbo", "BTC")]


def test_unsubscribe_current_affects_only_the_live_connection(make_client):
    stop = threading.Event()
    rec = Recorder()
    holder = {}

    def unsubscribe_from_callback():
        holder["client"].unsubscribe_current("l2Book", "BTC")
        return BBO_RAW

    sock1 = ScriptSocket([unsubscribe_from_callback, BBO_RAW,
                        websocket.WebSocketConnectionClosedException("gone")])
    sock2 = ScriptSocket([BBO_RAW, stop_then_timeout(stop)])
    client = make_client(SocketFactory([sock1, sock2]), FakeClock(), rec)
    holder["client"] = client
    client.subscribe("bbo", "BTC")
    client.subscribe_seed("l2Book", "BTC")

    client.run(stop)

    assert sock1.sent == [sub_msg("bbo", "BTC"), sub_msg("l2Book", "BTC"), unsub_msg("l2Book", "BTC")]
    assert sock2.sent == [sub_msg("bbo", "BTC"), sub_msg("l2Book", "BTC")]   # resubscribed, not unsubscribed


def test_unsubscribe_queued_while_disconnected_is_not_sent_on_the_next_connection(make_client):
    stop = threading.Event()
    rec = Recorder()
    sock = ScriptSocket([stop_then_timeout(stop)])
    client = make_client(SocketFactory([sock]), FakeClock(), rec)
    client.subscribe_seed("l2Book", "BTC")
    client.unsubscribe_current("l2Book", "BTC")         # stale: belongs to no live connection

    client.run(stop)

    assert sock.sent == [sub_msg("l2Book", "BTC")]


def test_seed_subscription_added_while_connected_is_sent(make_client):
    stop = threading.Event()
    rec = Recorder()
    holder = {}

    def add_snapshot():
        holder["client"].subscribe_seed("l2Book", "ETH")
        return BBO_RAW

    sock = ScriptSocket([add_snapshot, BBO_RAW, stop_then_timeout(stop)])
    client = make_client(SocketFactory([sock]), FakeClock(), rec)
    holder["client"] = client
    client.subscribe("bbo", "ETH")

    client.run(stop)

    assert sock.sent == [sub_msg("bbo", "ETH"), sub_msg("l2Book", "ETH")]


def test_create_socket_skips_pure_python_utf8_validation(monkeypatch):
    seen = {}
    monkeypatch.setattr(ws_client.websocket, "create_connection", lambda url, **kw: seen.update(kw) or "sock")
    assert ws_client.create_socket("wss://x", timeout=3) == "sock"
    assert seen == {"skip_utf8_validation": True, "timeout": 3}


# -- hostile network behaviour -------------------------------------------------------------


def test_refused_n_times_then_success(make_client):
    """Connection refused 3x then accepted: backoff 1,2,4 s; on_connect only for the success."""
    stop = threading.Event()
    rec = Recorder()
    sock = ScriptSocket([BBO_RAW, stop_then_timeout(stop)])
    factory = SocketFactory([ConnectionRefusedError("refused")] * 3 + [sock])
    client = make_client(factory, FakeClock(), rec)
    client.subscribe("bbo", "BTC")
    client.run(stop)

    assert rec.sleeps == [1.0, 2.0, 4.0]
    assert len(rec.connects) == 1
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    assert sock.sent == [sub_msg("bbo", "BTC")]
    assert client.reconnect_count == 0


def test_server_closes_immediately_backoff_grows(make_client):
    """Server accepts then closes before sending data, repeatedly: backoff doubles to the cap
    (never a tight reconnect loop) and every connection is reported closed."""
    stop = threading.Event()
    rec = Recorder()
    socks = [ScriptSocket([CLOSED("bye")]) for _ in range(8)]

    def sleep(s):
        rec.sleeps.append(s)
        if len(rec.sleeps) == 8:
            stop.set()

    client = make_client(SocketFactory(socks), FakeClock(), rec, sleep=sleep)
    client.run(stop)

    assert rec.sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
    assert len(rec.connects) == 8
    assert [(d.reason, d.initiator, d.last_packet_ms) for d in rec.disconnects] == [("close", "exchange", None)] * 8
    assert all(s.closed for s in socks)


def test_recv_oserror_mid_stream_reconnects_and_resubscribes(make_client):
    """recv raising OSError / ConnectionResetError mid-stream ends that connection as
    error/network with last_packet_ms of the last packet, then reconnects and resubscribes."""
    stop = threading.Event()
    rec = Recorder()
    clock = FakeClock(1_000)

    def at(ms, value):
        def step():
            clock.now = ms
            return value
        return step

    s1 = ScriptSocket([at(1_100, BBO_RAW), at(1_200, OSError("net down"))])
    s2 = ScriptSocket([at(2_100, BBO_RAW), at(2_200, ConnectionResetError("reset"))])
    s3 = ScriptSocket([stop_then_timeout(stop)])
    client = make_client(SocketFactory([s1, s2, s3]), clock, rec)
    client.subscribe("bbo", "BTC")
    client.subscribe("trades", "BTC")
    client.run(stop)

    assert [(d.reason, d.initiator, d.last_packet_ms) for d in rec.disconnects] == [
        ("error", "network", 1_100), ("error", "network", 2_100), ("shutdown", "us", None)]
    assert "ConnectionResetError" in rec.disconnects[1].detail
    for s in (s1, s2, s3):
        assert s.sent == [sub_msg("bbo", "BTC"), sub_msg("trades", "BTC")]
    assert client.reconnect_count == 2


def test_send_ping_raises_ends_connection(make_client):
    """A failing ping send ends the connection as an error and the client reconnects."""
    stop = threading.Event()
    rec = Recorder()
    clock = FakeClock(0)

    def idle():
        clock.now = 25_000
        return TIMEOUT

    s1 = ScriptSocket([idle], send_raises=lambda m: OSError("broken pipe") if m == {"method": "ping"} else None)
    s2 = ScriptSocket([stop_then_timeout(stop)])
    client = make_client(SocketFactory([s1, s2]), clock, rec)
    client.run(stop)

    assert [d.reason for d in rec.disconnects] == ["error", "shutdown"]
    assert "broken pipe" in rec.disconnects[0].detail
    assert s1.closed and rec.sleeps == [1.0]


def test_send_subscribe_raises_during_resubscribe(make_client):
    """A subscribe send failing on a reconnect ends that connection; the next one sends every
    subscription again (none lost, the failed one not reported as subscribed)."""
    stop = threading.Event()
    rec = Recorder()
    s1 = ScriptSocket([CLOSED("bye")])
    s2 = ScriptSocket([], send_raises=lambda m: OSError("send failed") if m == sub_msg("trades", "BTC") else None)
    s3 = ScriptSocket([stop_then_timeout(stop)])
    client = make_client(SocketFactory([s1, s2, s3]), FakeClock(), rec)
    client.subscribe("bbo", "BTC")
    client.subscribe("trades", "BTC")
    client.run(stop)

    assert [d.reason for d in rec.disconnects] == ["close", "error", "shutdown"]
    assert s2.sent == [sub_msg("bbo", "BTC")]
    assert s3.sent == [sub_msg("bbo", "BTC"), sub_msg("trades", "BTC")]
    assert [(ch, coin) for ch, coin, _ in rec.subscribed] == [
        ("bbo", "BTC"), ("trades", "BTC"), ("bbo", "BTC"), ("bbo", "BTC"), ("trades", "BTC")]
    assert s2.closed


def test_only_pongs_for_a_long_time_stays_connected(make_client):
    """A server answering every ping but sending no data for an hour is alive: no timeout,
    no reconnect, one ping per idle interval."""
    stop = threading.Event()
    rec = Recorder()
    clock = FakeClock(0)
    script = []
    for i in range(1, 181):  # 180 x 20 s = 1 h
        t = i * 20_000 + (i - 1) * 1_000

        def idle(t=t):
            clock.now = t
            return TIMEOUT

        def pong(t=t):
            clock.now = t + 1_000
            return PONG_RAW

        script += [idle, pong]
    script.append(stop_then_timeout(stop))
    sock = ScriptSocket(script)
    client = make_client(SocketFactory([sock]), clock, rec)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}] * 180
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    assert len(rec.connects) == 1 and rec.sleeps == []


def test_silent_from_connect_times_out_with_no_last_packet(make_client):
    """A server that never sends anything (not even a pong) is detected as a timeout with
    last_packet_ms None."""
    stop = threading.Event()
    rec = Recorder()
    clock = FakeClock(0)

    def at(ms):
        def step():
            clock.now = ms
            return TIMEOUT
        return step

    sock = ScriptSocket([at(20_000), at(49_999), at(50_000)])

    def sleep(s):
        rec.sleeps.append(s)
        stop.set()

    client = make_client(SocketFactory([sock]), clock, rec, sleep=sleep)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}] * 2      # 20_000 and 49_999: pings go on while one is unanswered
    assert [(d.reason, d.initiator, d.last_packet_ms) for d in rec.disconnects] == [("timeout", "network", None)]


def test_subscribe_while_disconnected_sent_once_on_next_connection(make_client):
    """subscribe() called during a reconnect backoff is sent exactly once on the next connection."""
    stop = threading.Event()
    rec = Recorder()
    holder = {}

    def sleep(s):
        rec.sleeps.append(s)
        holder["c"].subscribe("trades", "ETH")

    s1 = ScriptSocket([CLOSED("bye")])
    s2 = ScriptSocket([BBO_RAW, BBO_RAW, stop_then_timeout(stop)])
    client = make_client(SocketFactory([s1, s2]), FakeClock(), rec, sleep=sleep)
    holder["c"] = client
    client.subscribe("bbo", "ETH")
    client.run(stop)

    assert s1.sent == [sub_msg("bbo", "ETH")]
    assert s2.sent == [sub_msg("bbo", "ETH"), sub_msg("trades", "ETH")]


def test_subscribe_from_other_threads_while_connected(make_client):
    """Many threads subscribing concurrently while connected: each pair is sent exactly once."""
    stop = threading.Event()
    rec = Recorder()
    holder = {}
    coins = [f"C{i}" for i in range(20)]

    def spawn():
        threads = [threading.Thread(target=holder["c"].subscribe, args=("bbo", c)) for c in coins * 3]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return TIMEOUT

    sock = ScriptSocket([spawn, TIMEOUT, stop_then_timeout(stop)])
    client = make_client(SocketFactory([sock]), FakeClock(), rec)
    holder["c"] = client
    client.run(stop)

    assert sorted(m["subscription"]["coin"] for m in sock.sent) == sorted(coins)


def test_stop_during_connect_attempt_returns_promptly(make_client):
    """stop set while a connect attempt fails: run returns without sleeping or retrying."""
    stop = threading.Event()
    rec = Recorder()

    def failing():
        stop.set()
        return ConnectionRefusedError("refused")

    factory = SocketFactory([failing])
    make_client(factory, FakeClock(), rec).run(stop)
    assert len(factory.calls) == 1 and rec.sleeps == [] and rec.connects == []


def test_stop_during_successful_connect_closes_as_shutdown(make_client):
    """stop set while the handshake completes: the socket is closed as 'shutdown', no reconnect."""
    stop = threading.Event()
    rec = Recorder()
    sock = ScriptSocket([])

    def connecting():
        stop.set()
        return sock

    factory = SocketFactory([connecting])
    make_client(factory, FakeClock(), rec).run(stop)
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    assert sock.closed and len(factory.calls) == 1 and rec.sleeps == []


def test_stop_during_backoff_returns_without_reconnecting(make_client):
    """stop set during the backoff sleep: no further connect attempt."""
    stop = threading.Event()
    rec = Recorder()

    def sleep(s):
        rec.sleeps.append(s)
        stop.set()

    factory = SocketFactory([OSError("down"), OSError("never reached")])
    make_client(factory, FakeClock(), rec, sleep=sleep).run(stop)
    assert len(factory.calls) == 1 and rec.sleeps == [1.0]


def test_stop_during_real_backoff_wait_returns_promptly(make_client, monkeypatch):
    """With the real reconnect wait and a long backoff, a stop from another thread during the
    backoff returns run() well under a second."""
    stop = threading.Event()
    rec = Recorder()
    factory = SocketFactory([OSError("down")] * 100)
    backoff_s = 30.0
    monkeypatch.setattr(ws_client, "BACKOFF_INITIAL_S", backoff_s)
    client = make_client(factory, FakeClock(), rec)
    monkeypatch.setattr(ws_client, "wait_before_reconnect", REAL_WAIT)
    t = threading.Thread(target=client.run, args=(stop,))
    started = time.monotonic()
    t.start()
    threading.Timer(0.05, stop.set).start()
    t.join(backoff_s / 3)
    assert not t.is_alive()
    assert time.monotonic() - started < backoff_s / 3      # waiting out the backoff would take all of it
    assert len(factory.calls) == 1


def test_hundred_coins_two_channels_resent_on_every_reconnect(make_client):
    """200 subscriptions are all re-sent, in order, on each of 4 connections."""
    stop = threading.Event()
    rec = Recorder()
    socks = [ScriptSocket([CLOSED("bye")]) for _ in range(3)] + [ScriptSocket([stop_then_timeout(stop)])]
    client = make_client(SocketFactory(socks), FakeClock(), rec)
    expected = []
    for channel in ("bbo", "trades"):
        for i in range(100):
            client.subscribe(channel, f"C{i}")
            expected.append(sub_msg(channel, f"C{i}"))
    client.run(stop)

    for s in socks:
        assert s.sent == expected
    assert len(rec.subscribed) == 800


def test_empty_binary_frame_is_not_a_close(make_client):
    """An empty bytes frame is logged as undecodable, not mistaken for a close frame."""
    stop = threading.Event()
    rec = Recorder()
    sock = ScriptSocket([b"", BBO_RAW, stop_then_timeout(stop)])
    make_client(SocketFactory([sock]), FakeClock(), rec).run(stop)
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    assert len(rec.messages) == 1


def test_raising_connect_and_disconnect_callbacks_do_not_break_reconnects(make_client):
    """on_connect / on_disconnect bugs are logged; subscribing and reconnecting continue."""
    stop = threading.Event()
    rec = Recorder()

    def boom(*_a):
        raise RuntimeError("callback bug")

    s1 = ScriptSocket([CLOSED("bye")])
    s2 = ScriptSocket([stop_then_timeout(stop)])
    client = make_client(SocketFactory([s1, s2]), FakeClock(), rec, on_connect=boom, on_disconnect=boom, on_subscribed=boom)
    client.subscribe("bbo", "BTC")
    client.run(stop)
    assert s1.sent == s2.sent == [sub_msg("bbo", "BTC")]
    assert rec.sleeps == [1.0]
