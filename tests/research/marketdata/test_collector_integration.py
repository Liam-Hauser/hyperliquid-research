"""End-to-end collector test: real CollectionTracker, BatchWriter and asset sync on
hl_general_test, driven by a scripted fake websocket client (no network)."""

from sqlalchemy import func, select

from research.marketdata.collector import MarketDataCollector
from research.marketdata.schema import (
    Bbo,
    Connection,
    ConnectionSubscription,
    Run,
    RunAssetActivity,
    Trade,
)
from research.marketdata.ws_client import DisconnectInfo

PX = 10**8


class FakeMarketClient:
    def meta(self):
        return {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}


def bbo(time, bid="100.0", ask="101.0"):
    level = lambda px: {"px": px, "sz": "1.5", "n": 3}  # noqa: E731
    return {"channel": "bbo", "data": {"coin": "BTC", "time": time, "bbo": [level(bid), level(ask)]}}


def trades(*tid_times):
    return {
        "channel": "trades",
        "data": [
            {"coin": "BTC", "side": "B", "px": "100.5", "sz": "0.1", "time": t, "hash": "0x1",
             "tid": tid, "users": ["0xb", "0xs"]}
            for tid, t in tid_times
        ],
    }


class ScriptedWs:
    """Plays the script on the ws thread like the real client, then waits for stop."""

    def __init__(self, script, **kw):
        self.script = script
        self.kw = kw
        self.subs = []
        self.reconnect_count = 0
        self.last_packet_ms = None
        self.connected = False

    def subscribe(self, channel, coin):
        self.subs.append((channel, coin))

    def subscribe_snapshot(self, channel, coin):
        pass

    def unsubscribe_current(self, channel, coin):
        pass

    def run(self, stop):
        for kind, *args in self.script:
            if kind == "connect":
                self.connected, self.last_packet_ms = True, None
                self.kw["on_connect"](args[0])
                for channel, coin in self.subs:
                    self.kw["on_subscribed"](channel, coin, args[0])
            elif kind == "msg":
                msg, recv_ms = args
                self.last_packet_ms = recv_ms
                self.kw["on_message"](msg, recv_ms)
            elif kind == "drop":
                self.connected = False
                self.kw["on_disconnect"](DisconnectInfo("close", "exchange", "gone", self.last_packet_ms))
        stop.wait()
        if self.connected:
            self.kw["on_disconnect"](DisconnectInfo("shutdown", "us", None, self.last_packet_ms))


SNAPSHOT_1 = trades((1, 900), (2, 950))
SNAPSHOT_2 = trades((1, 900), (2, 950), (3, 1_200), (5, 1_500))  # replay incl. a gap trade
SCRIPT = [
    ("connect", 1_000),
    ("msg", bbo(1_005), 1_005),  # bbo snapshot first, so the trades snapshot has a book to (not) use
    ("msg", SNAPSHOT_1, 1_010),
    ("msg", trades((3, 1_200)), 1_210),
    ("drop",),
    ("connect", 2_000),
    ("msg", bbo(2_005, bid="200.0", ask="201.0"), 2_005),
    ("msg", SNAPSHOT_2, 2_010),
    ("msg", trades((4, 2_200)), 2_210),
]


def test_collector_end_to_end(md_session, md_session_factory):
    collector = MarketDataCollector(
        ["BTC"],
        ["bbo", "trades"],
        md_session_factory,
        FakeMarketClient(),
        duration_s=0.3,
        ws_client_factory=lambda **kw: ScriptedWs(SCRIPT, **kw),
        clock_ms=lambda: 5_000,
    )
    run_id = collector.run()

    with md_session_factory() as s:
        run = s.get(Run, run_id)
        assert (run.ended_time, run.end_reason) == (5_000, "shutdown")
        assert s.scalars(select(RunAssetActivity.ended_at)).all() == [5_000]

        conns = s.scalars(select(Connection).order_by(Connection.init_time)).all()
        assert [(c.init_time, c.ended_time, c.end_reason) for c in conns] == [
            (1_000, 1_210, "close"),
            (2_000, 2_210, "shutdown"),
        ]
        assert [(c.num_packets, c.num_trades) for c in conns] == [(3, 3), (3, 5)]
        first, second = (c.id for c in conns)

        subs = s.scalars(select(ConnectionSubscription)).all()
        assert len(subs) == 4 and all(x.unsubscribed_at is not None for x in subs)

        for table in (Bbo, Trade):
            nulls = s.scalar(select(func.count()).select_from(table).where(table.connection_id.is_(None)))
            assert nulls == 0

        rows = {t.tid: t for t in s.scalars(select(Trade)).all()}
        assert sorted(rows) == [1, 2, 3, 4, 5]  # replays deduped by primary key
        annotated = {tid: (t.connection_id, t.best_bid_at_recv, t.mid_at_recv) for tid, t in rows.items()}
        assert annotated == {
            1: (first, None, None),  # snapshot
            2: (first, None, None),  # snapshot
            3: (first, 100 * PX, 10_050_000_000),  # live on connection 1 (first insert wins)
            5: (second, None, None),  # gap trade, only seen in connection 2's snapshot
            4: (second, 200 * PX, 20_050_000_000),  # live on connection 2
        }
        assert s.scalar(select(func.count()).select_from(Bbo)) == 2
