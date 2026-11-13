import json
import logging
import threading

import pytest
import websocket

from research.marketdata.ws_client import WS_URL, DisconnectInfo, HyperliquidWsClient

BBO_RAW = json.dumps({"channel": "bbo", "data": {"coin": "BTC", "time": 1, "bbo": [None, None]}})
PONG_RAW = json.dumps({"channel": "pong"})


class FakeClock:
    def __init__(self, start_ms: int = 1_000) -> None:
        self.now = start_ms

    def __call__(self) -> int:
        return self.now


class ScriptExhausted(BaseException):
    """Not an Exception, so the client cannot swallow it: a runaway test fails fast."""


class FakeSocket:
    """Scripted socket: each recv() pops one step.

    A step is a str (returned), an Exception (raised), or a callable whose
    result is treated the same way. An exhausted script raises ScriptExhausted.
    """

    def __init__(self, script) -> None:
        self.script = list(script)
        self.sent: list[dict] = []
        self.closed = False
        self.timeouts: list[float] = []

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
        self.sent.append(json.loads(payload))

    def close(self) -> None:
        self.closed = True


class FakeFactory:
    """Returns the scripted outcomes in order: a FakeSocket or an Exception to raise."""

    def __init__(self, outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        if not self.outcomes:
            raise ScriptExhausted("no more scripted connections")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class Recorder:
    def __init__(self) -> None:
        self.messages: list[tuple[dict, int]] = []
        self.connects: list[int] = []
        self.subscribed: list[tuple[str, str, int]] = []
        self.disconnects: list[DisconnectInfo] = []
        self.sleeps: list[float] = []


def make_client(factory, clock, rec, *, sleep=None, on_message=None, **kwargs):
    def default_sleep(seconds):
        rec.sleeps.append(seconds)

    return HyperliquidWsClient(
        on_message=on_message or (lambda msg, ms: rec.messages.append((msg, ms))),
        on_connect=rec.connects.append,
        on_subscribed=lambda ch, coin, ms: rec.subscribed.append((ch, coin, ms)),
        on_disconnect=rec.disconnects.append,
        socket_factory=factory,
        clock_ms=clock,
        sleep=sleep or default_sleep,
        **kwargs,
    )


def stop_then_timeout(stop):
    def step():
        stop.set()
        return websocket.WebSocketTimeoutException("timed out")

    return step


def sub_msg(channel, coin):
    return {"method": "subscribe", "subscription": {"type": channel, "coin": coin}}


def test_subscribes_after_connect_and_resubscribes_after_drop():
    stop = threading.Event()
    clock = FakeClock()
    rec = Recorder()
    sock1 = FakeSocket([BBO_RAW, websocket.WebSocketConnectionClosedException("gone")])
    sock2 = FakeSocket([BBO_RAW, stop_then_timeout(stop)])
    factory = FakeFactory([sock1, sock2])
    client = make_client(factory, clock, rec, recv_poll_s=0.5)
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


def test_ping_when_idle_and_timeout():
    stop = threading.Event()
    clock = FakeClock(1_000)
    rec = Recorder()

    def advance_then_timeout(to_ms):
        def step():
            clock.now = to_ms
            return websocket.WebSocketTimeoutException("timed out")

        return step

    sock = FakeSocket(
        [
            BBO_RAW,  # last packet at t=1_000
            advance_then_timeout(20_999),  # idle < 20 s: no ping
            advance_then_timeout(21_000),  # idle 20 s: ping
            advance_then_timeout(50_999),  # 29.999 s after ping: still waiting
            advance_then_timeout(51_000),  # 30 s after ping, nothing received: dead
        ]
    )
    factory = FakeFactory([sock])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        stop.set()

    client = make_client(factory, clock, rec, sleep=sleep, ping_interval_s=20.0, pong_timeout_s=30.0)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}]
    assert rec.messages == [(json.loads(BBO_RAW), 1_000)]
    assert len(rec.disconnects) == 1
    info = rec.disconnects[0]
    assert (info.reason, info.initiator, info.last_packet_ms) == ("timeout", "network", 1_000)
    assert sock.closed
    assert rec.sleeps == [1.0]


def test_pong_resets_heartbeat():
    stop = threading.Event()
    clock = FakeClock(1_000)
    rec = Recorder()

    def at(to_ms, value):
        def step():
            clock.now = to_ms
            return value

        return step

    timeout = websocket.WebSocketTimeoutException("timed out")
    sock = FakeSocket(
        [
            at(21_000, timeout),  # idle since connect at 1_000: ping
            at(22_000, PONG_RAW),  # pong arrives
            at(41_999, timeout),  # 19.999 s since pong: no new ping, and no timeout
            at(51_000, timeout),  # 30 s after first ping, but pong cleared it: second ping, no timeout
            stop_then_timeout(stop),
        ]
    )
    client = make_client(FakeFactory([sock]), clock, rec)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}, {"method": "ping"}]
    assert rec.messages == [({"channel": "pong"}, 22_000)]
    assert [d.reason for d in rec.disconnects] == ["shutdown"]


def test_busy_connection_still_pings_every_30_s():
    """A connection whose recv never times out (data every 500 ms) still sends a ping every 30 s:
    the server drops clients that send nothing for 60 s, however much it sends them."""
    stop = threading.Event()
    clock = FakeClock(1_000)
    rec = Recorder()
    ping_times: list[int] = []

    def data_at(to_ms):
        def step():
            clock.now = to_ms
            return BBO_RAW

        return step

    script = [data_at(1_000 + 500 * i) for i in range(1, 131)]  # 65 fake seconds of data
    script.append(stop_then_timeout(stop))
    sock = FakeSocket(script)
    original_send = sock.send

    def send(payload):
        original_send(payload)
        if json.loads(payload) == {"method": "ping"}:
            ping_times.append(clock.now)

    sock.send = send
    client = make_client(FakeFactory([sock]), clock, rec, ping_interval_s=20.0, pong_timeout_s=30.0)
    client.run(stop)

    assert ping_times == [31_000, 61_000]
    assert len(rec.messages) == 130
    assert [d.reason for d in rec.disconnects] == ["shutdown"]


def test_max_gap_ping_on_busy_connection_is_cleared_by_the_next_packet():
    """A ping sent on the data path arms the dead-socket rule, and the next packet disarms it."""
    stop = threading.Event()
    clock = FakeClock(1_000)
    rec = Recorder()

    def at(to_ms, value):
        def step():
            clock.now = to_ms
            return value

        return step

    timeout = websocket.WebSocketTimeoutException("timed out")
    sock = FakeSocket(
        [
            at(31_000, BBO_RAW),  # 30 s since connect without sending: ping on the data path
            at(32_000, BBO_RAW),  # any packet clears the outstanding ping
            at(51_999, timeout),  # idle 19.999 s, last ping 20.999 s ago: nothing
            at(61_000, timeout),  # 30 s after the data-path ping: not a timeout (cleared); ping again
            stop_then_timeout(stop),
        ]
    )
    client = make_client(FakeFactory([sock]), clock, rec)
    client.run(stop)

    assert sock.sent == [{"method": "ping"}, {"method": "ping"}]
    assert [d.reason for d in rec.disconnects] == ["shutdown"]


def test_server_close():
    stop = threading.Event()
    clock = FakeClock(5_000)
    rec = Recorder()
    sock = FakeSocket([BBO_RAW, websocket.WebSocketConnectionClosedException("Connection to remote host was lost.")])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        stop.set()

    client = make_client(FakeFactory([sock]), clock, rec, sleep=sleep)
    client.run(stop)

    assert len(rec.disconnects) == 1
    info = rec.disconnects[0]
    assert (info.reason, info.initiator, info.last_packet_ms) == ("close", "exchange", 5_000)
    assert sock.closed


def test_close_frame_counts_as_server_close():
    # websocket-client's recv() returns "" when it receives a close frame.
    stop = threading.Event()
    rec = Recorder()
    sock = FakeSocket([""])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        stop.set()

    client = make_client(FakeFactory([sock]), FakeClock(), rec, sleep=sleep)
    client.run(stop)

    assert [(d.reason, d.initiator, d.last_packet_ms) for d in rec.disconnects] == [("close", "exchange", None)]
    assert rec.messages == []


def test_socket_error_is_error_network_with_truncated_detail():
    stop = threading.Event()
    rec = Recorder()
    sock = FakeSocket([OSError("x" * 500)])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        stop.set()

    client = make_client(FakeFactory([sock]), FakeClock(), rec, sleep=sleep)
    client.run(stop)

    info = rec.disconnects[0]
    assert (info.reason, info.initiator) == ("error", "network")
    assert info.detail == repr(OSError("x" * 500))[:128]
    assert len(info.detail) == 128


def test_backoff_doubles_and_caps():
    for max_s, expected in [(60.0, [1.0, 2.0, 4.0, 8.0]), (5.0, [1.0, 2.0, 4.0, 5.0])]:
        stop = threading.Event()
        rec = Recorder()
        factory = FakeFactory([OSError("refused")] * 4)

        def sleep(seconds, rec=rec, stop=stop):
            rec.sleeps.append(seconds)
            if len(rec.sleeps) == 4:
                stop.set()

        client = make_client(
            factory, FakeClock(), rec, sleep=sleep, backoff_initial_s=1.0, backoff_max_s=max_s
        )
        client.run(stop)

        assert rec.sleeps == expected
        assert len(factory.calls) == 4
        assert rec.connects == []
        assert rec.disconnects == []
        assert client.reconnect_count == 0


def test_backoff_resets_after_long_connection():
    stop = threading.Event()
    clock = FakeClock(0)
    rec = Recorder()

    def close_at(to_ms):
        def step():
            clock.now = to_ms
            return websocket.WebSocketConnectionClosedException("gone")

        return step

    # Fail twice (backoff grows to 4), then a connection lasting 61 s resets it.
    long_lived = FakeSocket([close_at(61_000)])
    factory = FakeFactory([OSError("a"), OSError("b"), long_lived, OSError("c")])

    def sleep(seconds):
        rec.sleeps.append(seconds)
        if len(rec.sleeps) == 4:
            stop.set()

    client = make_client(factory, clock, rec, sleep=sleep)
    client.run(stop)

    assert rec.sleeps == [1.0, 2.0, 1.0, 2.0]


def test_stop_sends_shutdown():
    stop = threading.Event()
    clock = FakeClock(7_000)
    rec = Recorder()
    sock = FakeSocket([BBO_RAW, stop_then_timeout(stop)])
    client = make_client(FakeFactory([sock]), clock, rec)

    client.run(stop)

    assert sock.closed
    assert rec.disconnects == [DisconnectInfo("shutdown", "us", None, 7_000)]
    assert rec.sleeps == []


def test_stop_already_set_does_not_connect():
    stop = threading.Event()
    stop.set()
    rec = Recorder()
    factory = FakeFactory([])
    make_client(factory, FakeClock(), rec).run(stop)
    assert factory.calls == []
    assert rec.disconnects == []


def test_callback_exception_does_not_disconnect(caplog):
    stop = threading.Event()
    rec = Recorder()
    second = json.dumps({"channel": "trades", "data": []})
    sock = FakeSocket([BBO_RAW, second, stop_then_timeout(stop)])

    def on_message(msg, ms):
        rec.messages.append((msg, ms))
        if msg["channel"] == "bbo":
            raise ValueError("boom")

    client = make_client(FakeFactory([sock]), FakeClock(), rec, on_message=on_message)
    with caplog.at_level(logging.ERROR, logger="research.marketdata.ws_client"):
        client.run(stop)

    assert [m["channel"] for m, _ in rec.messages] == ["bbo", "trades"]
    assert [d.reason for d in rec.disconnects] == ["shutdown"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert errors[0].exc_info[0] is ValueError


def test_subscribe_while_connected_is_sent_by_run_thread():
    stop = threading.Event()
    rec = Recorder()
    holder = {}

    def subscribe_from_elsewhere():
        holder["client"].subscribe("trades", "ETH")
        return BBO_RAW

    sock = FakeSocket([subscribe_from_elsewhere, BBO_RAW, stop_then_timeout(stop)])
    client = make_client(FakeFactory([sock]), FakeClock(), rec)
    holder["client"] = client
    client.subscribe("bbo", "ETH")

    client.run(stop)

    assert sock.sent == [sub_msg("bbo", "ETH"), sub_msg("trades", "ETH")]
    assert [(ch, coin) for ch, coin, _ in rec.subscribed] == [("bbo", "ETH"), ("trades", "ETH")]


def test_concurrent_duplicate_subscribes_are_sent_once():
    stop = threading.Event()
    rec = Recorder()
    sock = FakeSocket([stop_then_timeout(stop)])
    client = make_client(FakeFactory([sock]), FakeClock(), rec)
    threads = [threading.Thread(target=client.subscribe, args=("bbo", "BTC")) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    client.run(stop)
    assert sock.sent == [sub_msg("bbo", "BTC")]


@pytest.mark.parametrize("bad", ["not json", "[1, 2]"])
def test_undecodable_packet_is_logged_not_fatal(bad, caplog):
    stop = threading.Event()
    rec = Recorder()
    sock = FakeSocket([bad, BBO_RAW, stop_then_timeout(stop)])
    client = make_client(FakeFactory([sock]), FakeClock(), rec)
    with caplog.at_level(logging.ERROR, logger="research.marketdata.ws_client"):
        client.run(stop)
    assert [m for m, _ in rec.messages] == [json.loads(BBO_RAW)]
    assert [d.reason for d in rec.disconnects] == ["shutdown"]


def test_connect_timeout_separate_from_recv_poll():
    stop = threading.Event()
    rec = Recorder()
    sock = FakeSocket([stop_then_timeout(stop)])
    factory = FakeFactory([sock])
    client = make_client(factory, FakeClock(), rec, recv_poll_s=0.25, connect_timeout_s=3.0)
    client.subscribe("bbo", "BTC")

    client.run(stop)

    assert factory.calls == [(WS_URL, 3.0)]
    assert sock.timeouts == [0.25]


def unsub_msg(channel, coin):
    return {"method": "unsubscribe", "subscription": {"type": channel, "coin": coin}}


def test_snapshot_subscriptions_follow_data_subscriptions_on_every_connection():
    stop = threading.Event()
    rec = Recorder()
    sock1 = FakeSocket([BBO_RAW, websocket.WebSocketConnectionClosedException("gone")])
    sock2 = FakeSocket([BBO_RAW, stop_then_timeout(stop)])
    client = make_client(FakeFactory([sock1, sock2]), FakeClock(), rec)
    client.subscribe_snapshot("l2Book", "BTC")          # requested first, still sent after data subs
    client.subscribe("bbo", "BTC")
    client.subscribe_snapshot("l2Book", "BTC")          # duplicate ignored

    client.run(stop)

    expected = [sub_msg("bbo", "BTC"), sub_msg("l2Book", "BTC")]
    assert sock1.sent == expected and sock2.sent == expected
    # snapshot subscriptions are not data subscriptions: no on_subscribed callback
    assert [(ch, coin) for ch, coin, _ in rec.subscribed] == [("bbo", "BTC"), ("bbo", "BTC")]


def test_unsubscribe_current_affects_only_the_live_connection():
    stop = threading.Event()
    rec = Recorder()
    holder = {}

    def unsubscribe_from_callback():
        holder["client"].unsubscribe_current("l2Book", "BTC")
        return BBO_RAW

    sock1 = FakeSocket([unsubscribe_from_callback, BBO_RAW,
                        websocket.WebSocketConnectionClosedException("gone")])
    sock2 = FakeSocket([BBO_RAW, stop_then_timeout(stop)])
    client = make_client(FakeFactory([sock1, sock2]), FakeClock(), rec)
    holder["client"] = client
    client.subscribe("bbo", "BTC")
    client.subscribe_snapshot("l2Book", "BTC")

    client.run(stop)

    assert sock1.sent == [sub_msg("bbo", "BTC"), sub_msg("l2Book", "BTC"), unsub_msg("l2Book", "BTC")]
    assert sock2.sent == [sub_msg("bbo", "BTC"), sub_msg("l2Book", "BTC")]   # resubscribed, not unsubscribed


def test_unsubscribe_queued_while_disconnected_is_not_sent_on_the_next_connection():
    stop = threading.Event()
    rec = Recorder()
    sock = FakeSocket([stop_then_timeout(stop)])
    client = make_client(FakeFactory([sock]), FakeClock(), rec)
    client.subscribe_snapshot("l2Book", "BTC")
    client.unsubscribe_current("l2Book", "BTC")         # stale: belongs to no live connection

    client.run(stop)

    assert sock.sent == [sub_msg("l2Book", "BTC")]


def test_snapshot_subscription_added_while_connected_is_sent():
    stop = threading.Event()
    rec = Recorder()
    holder = {}

    def add_snapshot():
        holder["client"].subscribe_snapshot("l2Book", "ETH")
        return BBO_RAW

    sock = FakeSocket([add_snapshot, BBO_RAW, stop_then_timeout(stop)])
    client = make_client(FakeFactory([sock]), FakeClock(), rec)
    holder["client"] = client
    client.subscribe("bbo", "ETH")

    client.run(stop)

    assert sock.sent == [sub_msg("bbo", "ETH"), sub_msg("l2Book", "ETH")]


def test_default_socket_factory_skips_pure_python_utf8_validation(monkeypatch):
    from research.marketdata import ws_client
    seen = {}
    monkeypatch.setattr(ws_client.websocket, "create_connection", lambda url, **kw: seen.update(kw) or "sock")
    assert ws_client.create_socket("wss://x", timeout=3) == "sock"
    assert seen == {"skip_utf8_validation": True, "timeout": 3}
    client = HyperliquidWsClient(on_message=lambda *_: None)
    assert client._socket_factory is ws_client.create_socket
