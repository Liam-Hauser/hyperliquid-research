"""Scenario tests: the reconnecting websocket client under hostile network behaviour (fake sockets)."""

import json
import threading

import websocket

from _scn_fakes import TIMEOUT, FakeClock, ScriptSocket, SocketFactory
from research.marketdata.ws_client import HyperliquidWsClient

BBO_RAW = json.dumps({"channel": "bbo", "data": {"coin": "BTC", "time": 1, "bbo": [None, None]}})
PONG_RAW = json.dumps({"channel": "pong"})
CLOSED = websocket.WebSocketConnectionClosedException


class Rec:
    def __init__(self):
        self.messages, self.connects, self.subscribed, self.disconnects, self.sleeps = [], [], [], [], []


def client_for(factory, rec, *, clock=None, sleep=None, **kw):
    return HyperliquidWsClient(
        on_message=lambda m, ms: rec.messages.append((m, ms)),
        on_connect=rec.connects.append,
        on_subscribed=lambda ch, coin, ms: rec.subscribed.append((ch, coin)),
        on_disconnect=rec.disconnects.append,
        socket_factory=factory,
        clock_ms=clock or FakeClock(),
        sleep=sleep or rec.sleeps.append,
        **kw,
    )


def stopper(stop):
    def step():
        stop.set()
        return TIMEOUT

    return step


def sub(channel, coin):
    return {"method": "subscribe", "subscription": {"type": channel, "coin": coin}}


def test_refused_n_times_then_success():
    """Connection refused 3x then accepted: backoff 1,2,4 s; on_connect only for the success."""
    stop = threading.Event()
    rec = Rec()
    sock = ScriptSocket([BBO_RAW, stopper(stop)])
    factory = SocketFactory([ConnectionRefusedError("refused")] * 3 + [sock])
    client = client_for(factory, rec)
    client.subscribe("bbo", "BTC")
    client.run(stop)

    assert rec.sleeps == [1.0, 2.0, 4.0]
    assert len(rec.connects) == 1
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    assert sock.sent == [sub("bbo", "BTC")]
    assert client.reconnect_count == 0


def test_server_closes_immediately_backoff_grows():
    """Server accepts then closes before sending data, repeatedly: backoff doubles to the cap
    (never a tight reconnect loop) and every connection is reported closed."""
    stop = threading.Event()
    rec = Rec()
    socks = [ScriptSocket([CLOSED("bye")]) for _ in range(7)]

    def sleep(s):
        rec.sleeps.append(s)
        if len(rec.sleeps) == 7:
            stop.set()

    client = client_for(SocketFactory(socks), rec, sleep=sleep, backoff_max_s=30.0)
    client.run(stop)

    assert rec.sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert len(rec.connects) == 7
    assert [(d.reason, d.initiator, d.last_packet_ms) for d in rec.disconnects] == [("close", "exchange", None)] * 7
    assert all(s.closed for s in socks)


def test_recv_oserror_mid_stream_reconnects_and_resubscribes():
    """recv raising OSError / ConnectionResetError mid-stream ends that connection as
    error/network with last_packet_ms of the last packet, then reconnects and resubscribes."""
    stop = threading.Event()
    rec = Rec()
    clock = FakeClock(1_000)

    def at(ms, value):
        def step():
            clock.now = ms
            return value
        return step

    s1 = ScriptSocket([at(1_100, BBO_RAW), at(1_200, OSError("net down"))])
    s2 = ScriptSocket([at(2_100, BBO_RAW), at(2_200, ConnectionResetError("reset"))])
    s3 = ScriptSocket([stopper(stop)])
    client = client_for(SocketFactory([s1, s2, s3]), rec, clock=clock)
    client.subscribe("bbo", "BTC")
    client.subscribe("trades", "BTC")
    client.run(stop)

    assert [(d.reason, d.initiator, d.last_packet_ms) for d in rec.disconnects] == [
        ("error", "network", 1_100), ("error", "network", 2_100), ("shutdown", "us", None)]
    assert "ConnectionResetError" in rec.disconnects[1].detail
    for s in (s1, s2, s3):
        assert s.sent == [sub("bbo", "BTC"), sub("trades", "BTC")]
    assert client.reconnect_count == 2


def test_send_ping_raises_ends_connection():
    """A failing ping send ends the connection as an error and the client reconnects."""
    stop = threading.Event()
    rec = Rec()
    clock = FakeClock(0)

    def idle():
        clock.now = 25_000
        return TIMEOUT

    s1 = ScriptSocket([idle], send_raises=lambda m: OSError("broken pipe") if m == {"method": "ping"} else None)
    s2 = ScriptSocket([stopper(stop)])
    client = client_for(SocketFactory([s1, s2]), rec, clock=clock)
    client.run(stop)

    assert [d.reason for d in rec.disconnects] == ["error", "shutdown"]
    assert "broken pipe" in rec.disconnects[0].detail
    assert s1.closed and rec.sleeps == [1.0]


def test_send_subscribe_raises_during_resubscribe():
    """A subscribe send failing on a reconnect ends that connection; the next one sends every
    subscription again (none lost, the failed one not reported as subscribed)."""
    stop = threading.Event()
    rec = Rec()
    s1 = ScriptSocket([CLOSED("bye")])
    s2 = ScriptSocket([], send_raises=lambda m: OSError("send failed") if m == sub("trades", "BTC") else None)
    s3 = ScriptSocket([stopper(stop)])
    client = client_for(SocketFactory([s1, s2, s3]), rec)
    client.subscribe("bbo", "BTC")
    client.subscribe("trades", "BTC")
    client.run(stop)

    assert [d.reason for d in rec.disconnects] == ["close", "error", "shutdown"]
    assert s2.sent == [sub("bbo", "BTC")]
    assert s3.sent == [sub("bbo", "BTC"), sub("trades", "BTC")]
    assert rec.subscribed == [("bbo", "BTC"), ("trades", "BTC"), ("bbo", "BTC"), ("bbo", "BTC"), ("trades", "BTC")]
    assert s2.closed


def test_only_pongs_for_a_long_time_stays_connected():
    """A server answering every ping but sending no data for an hour is alive: no timeout,
    no reconnect, one ping per idle interval."""
    stop = threading.Event()
    rec = Rec()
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
    script.append(stopper(stop))
    sock = ScriptSocket(script)
    client = client_for(SocketFactory([sock]), rec, clock=clock)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}] * 180
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    assert len(rec.connects) == 1 and rec.sleeps == []


def test_silent_from_connect_times_out_with_no_last_packet():
    """A server that never sends anything (not even a pong) is detected as a timeout with
    last_packet_ms None."""
    stop = threading.Event()
    rec = Rec()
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

    client = client_for(SocketFactory([sock]), rec, clock=clock, sleep=sleep)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}]
    assert [(d.reason, d.initiator, d.last_packet_ms) for d in rec.disconnects] == [("timeout", "network", None)]


def test_subscribe_while_disconnected_sent_once_on_next_connection():
    """subscribe() called during a reconnect backoff is sent exactly once on the next connection."""
    stop = threading.Event()
    rec = Rec()
    holder = {}

    def sleep(s):
        rec.sleeps.append(s)
        holder["c"].subscribe("trades", "ETH")

    s1 = ScriptSocket([CLOSED("bye")])
    s2 = ScriptSocket([BBO_RAW, BBO_RAW, stopper(stop)])
    client = client_for(SocketFactory([s1, s2]), rec, sleep=sleep)
    holder["c"] = client
    client.subscribe("bbo", "ETH")
    client.run(stop)

    assert s1.sent == [sub("bbo", "ETH")]
    assert s2.sent == [sub("bbo", "ETH"), sub("trades", "ETH")]


def test_subscribe_from_other_threads_while_connected():
    """Many threads subscribing concurrently while connected: each pair is sent exactly once."""
    stop = threading.Event()
    rec = Rec()
    holder = {}
    coins = [f"C{i}" for i in range(20)]

    def spawn():
        threads = [threading.Thread(target=holder["c"].subscribe, args=("bbo", c)) for c in coins * 3]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return TIMEOUT

    sock = ScriptSocket([spawn, TIMEOUT, stopper(stop)])
    client = client_for(SocketFactory([sock]), rec)
    holder["c"] = client
    client.run(stop)

    assert sorted(m["subscription"]["coin"] for m in sock.sent) == sorted(coins)


def test_stop_during_connect_attempt_returns_promptly():
    """stop set while a connect attempt fails: run returns without sleeping or retrying."""
    stop = threading.Event()
    rec = Rec()

    def failing():
        stop.set()
        return ConnectionRefusedError("refused")

    factory = SocketFactory([failing])
    client_for(factory, rec).run(stop)
    assert factory.calls == 1 and rec.sleeps == [] and rec.connects == []


def test_stop_during_successful_connect_closes_as_shutdown():
    """stop set while the handshake completes: the socket is closed as 'shutdown', no reconnect."""
    stop = threading.Event()
    rec = Rec()
    sock = ScriptSocket([])

    def connecting():
        stop.set()
        return sock

    factory = SocketFactory([connecting])
    client_for(factory, rec).run(stop)
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    assert sock.closed and factory.calls == 1 and rec.sleeps == []


def test_stop_during_backoff_returns_without_reconnecting():
    """stop set during the backoff sleep: no further connect attempt."""
    stop = threading.Event()
    rec = Rec()

    def sleep(s):
        rec.sleeps.append(s)
        stop.set()

    factory = SocketFactory([OSError("down"), OSError("never reached")])
    client_for(factory, rec, sleep=sleep).run(stop)
    assert factory.calls == 1 and rec.sleeps == [1.0]


def test_stop_during_real_backoff_wait_returns_promptly():
    """With the collector's sleep (stop.wait) and a long backoff, a stop from another thread
    during the backoff returns run() well under a second."""
    import time

    stop = threading.Event()
    rec = Rec()
    factory = SocketFactory([OSError("down")] * 100)
    client = client_for(factory, rec, sleep=stop.wait, backoff_initial_s=30.0)
    t = threading.Thread(target=client.run, args=(stop,))
    started = time.monotonic()
    t.start()
    threading.Timer(0.05, stop.set).start()
    t.join(5)
    assert not t.is_alive()
    assert time.monotonic() - started < 1.0
    assert factory.calls == 1


def test_hundred_coins_two_channels_resent_on_every_reconnect():
    """200 subscriptions are all re-sent, in order, on each of 4 connections."""
    stop = threading.Event()
    rec = Rec()
    socks = [ScriptSocket([CLOSED("bye")]) for _ in range(3)] + [ScriptSocket([stopper(stop)])]
    client = client_for(SocketFactory(socks), rec)
    expected = []
    for channel in ("bbo", "trades"):
        for i in range(100):
            client.subscribe(channel, f"C{i}")
            expected.append(sub(channel, f"C{i}"))
    client.run(stop)

    for s in socks:
        assert s.sent == expected
    assert len(rec.subscribed) == 800


def test_empty_binary_frame_is_not_a_close():
    """An empty bytes frame is logged as undecodable, not mistaken for a close frame."""
    stop = threading.Event()
    rec = Rec()
    sock = ScriptSocket([b"", BBO_RAW, stopper(stop)])
    client_for(SocketFactory([sock]), rec).run(stop)
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    assert len(rec.messages) == 1


def test_raising_connect_and_disconnect_callbacks_do_not_break_reconnects():
    """on_connect / on_disconnect bugs are logged; subscribing and reconnecting continue."""
    stop = threading.Event()
    sleeps = []

    def boom(*_a):
        raise RuntimeError("callback bug")

    s1 = ScriptSocket([CLOSED("bye")])
    s2 = ScriptSocket([stopper(stop)])
    client = HyperliquidWsClient(
        on_message=lambda m, ms: None, on_connect=boom, on_disconnect=boom, on_subscribed=boom,
        socket_factory=SocketFactory([s1, s2]), clock_ms=FakeClock(), sleep=sleeps.append,
    )
    client.subscribe("bbo", "BTC")
    client.run(stop)
    assert s1.sent == s2.sent == [sub("bbo", "BTC")]
    assert sleeps == [1.0]
