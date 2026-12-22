"""End-to-end collector tests: real CollectionTracker, BatchWriter and asset sync on hl_general_test,
driven by a scripted fake websocket client (no network)."""

import json
import threading

import pytest
from _fakes import PX, FakeMarketClient, ScriptedWs, asset_ctx_msg, bbo_msg, patch_run, trades_msg
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from research.marketdata.collector import MarketDataCollector
from research.marketdata.schema import (
    AssetCtx,
    Bbo,
    Connection,
    ConnectionSubscription,
    Run,
    RunAssetActivity,
    Trade,
)
from research.marketdata.units import Grid
from research.marketdata.writer import BatchWriter

pytestmark = pytest.mark.integration

SNAPSHOT_1 = trades_msg("BTC", (1, 900), (2, 950))
SNAPSHOT_2 = trades_msg("BTC", (1, 900), (2, 950), (3, 1_200), (5, 1_500))  # replay incl. a gap trade
SCRIPT = [
    lambda ws: ws.connect(1_000),
    lambda ws: ws.message(bbo_msg("BTC", 1_005), 1_005),  # bbo snapshot first, so the trades snapshot has a book to (not) use
    lambda ws: ws.message(SNAPSHOT_1, 1_010),
    lambda ws: ws.message(trades_msg("BTC", (3, 1_200)), 1_210),
    lambda ws: ws.disconnect(),
    lambda ws: ws.connect(2_000),
    lambda ws: ws.message(bbo_msg("BTC", 2_005, bid="200.0", ask="201.0"), 2_005),
    lambda ws: ws.message(SNAPSHOT_2, 2_010),
    lambda ws: ws.message(trades_msg("BTC", (4, 2_200)), 2_210),
]


def run_scripted(script, coins_and_channels, session_factory, *, writer, duration_s, now_ms):
    """A real collector (tracker and asset sync included) whose websocket client plays ``script``."""
    coins, channels = coins_and_channels
    collector = MarketDataCollector(coins, channels, session_factory, FakeMarketClient(), duration_s=duration_s, writer=writer)
    patch_run(collector, HyperliquidWsClient=lambda **kw: ScriptedWs(script, **kw), now_ms=lambda: now_ms)
    return collector, collector.run()


def test_collector_end_to_end(md_session, md_session_factory):
    collector, run_id = run_scripted(SCRIPT, (["BTC"], ["bbo", "trades"]), md_session_factory,
                                     writer=BatchWriter(md_session_factory), duration_s=0.3, now_ms=5_000)

    assert collector._grids == {"BTC": Grid(5, False)}   # the real asset sync and grid query ran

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


def test_asset_ctx_is_stored_change_only_with_exact_integers(md_session, md_session_factory):
    script = [
        lambda ws: ws.connect(1_000),
        lambda ws: ws.message(asset_ctx_msg(), 1_010),
        lambda ws: ws.message(asset_ctx_msg(), 1_020),                       # unchanged: skipped
        lambda ws: ws.message(asset_ctx_msg(funding="-0.0000012345", impactPxs=None), 1_030),
    ]
    run_scripted(script, (["BTC"], ["activeAssetCtx"]), md_session_factory,
                 writer=BatchWriter(md_session_factory), duration_s=0.3, now_ms=5_000)

    with md_session_factory() as s:
        (conn_id,) = s.scalars(select(Connection.id)).all()
        first, second = s.scalars(select(AssetCtx).order_by(AssetCtx.local_recv_time)).all()
        assert (first.connection_id, first.local_recv_time) == (conn_id, 1_010)
        assert (first.oracle_px, first.mark_px, first.mid_px) == (6_048_360_000_000, 6_044_600_000_000, 6_044_450_000_000)
        assert (first.impact_bid_px, first.impact_ask_px) == (6_044_400_000_000, 6_044_500_000_000)
        assert (first.premium, first.funding, first.open_interest) == (-638_189_500, 3_147_600, 3_619_867_150_000)
        assert (second.local_recv_time, second.funding) == (1_030, -1_234_500)
        assert (second.impact_bid_px, second.impact_ask_px) == (None, None)
        subs = s.scalars(select(ConnectionSubscription.channel)).all()
        assert subs == ["activeAssetCtx"]


class OutageFactory:
    """Wraps the test session factory; after ``outage(n)`` the next n sessions fail to connect."""

    def __init__(self, factory):
        self.factory = factory
        self.lock = threading.Lock()
        self.fail_next = 0
        self.failed = 0

    def outage(self, n):
        with self.lock:
            self.fail_next = n

    def __call__(self):
        with self.lock:
            if self.fail_next:
                self.fail_next -= 1
                self.failed += 1
                raise OperationalError("connect", {}, Exception("connection refused (simulated outage)"))
        return self.factory()


def trades(*tids):
    """A replayed trade keeps its original time, so (server_time, coin_id, tid) dedupes it."""
    return trades_msg("BTC", *((tid, 1_000 * tid) for tid in tids))


def test_storm_poison_and_outage_end_to_end(md_session, md_session_factory, tmp_path, monkeypatch):
    """5 reconnect cycles, one bbo whose order count overflows INTEGER (poison) and a 4-call DB
    outage mid-run: every run/connection/subscription/activity row is closed, no row lacks a
    connection, trade tids are unique, the poison row is quarantined and row counts match."""
    monkeypatch.setattr("research.marketdata.collector.DB_RETRY_DELAYS_S", (0.01,))
    db = OutageFactory(md_session_factory)
    script = []
    for k in range(5):
        base = 10_000 * (k + 1)
        replay = [(k - 1) * 10 + 5] if k else []
        script += [
            lambda ws, base=base: ws.connect(base),
            lambda ws, base=base, k=k: ws.message(bbo_msg("BTC", base + 1, bid=f"{100 + k}.0", ask=f"{101 + k}.0"),
                                                  base + 1),
            lambda ws, base=base, k=k, replay=replay: ws.message(trades(k * 10 + 1, *replay), base + 2),
            lambda ws, base=base, k=k: ws.message(trades(k * 10 + 5), base + 3),
        ]
        if k == 2:
            poison = bbo_msg("BTC", base + 4)
            poison["data"]["bbo"][0]["n"] = 2**31
            script.append(lambda ws, base=base, poison=poison: ws.message(poison, base + 4))
            script.append(lambda ws: db.outage(4))
        if k < 4:
            script.append(lambda ws: ws.disconnect())

    quarantine = tmp_path / "quarantine.jsonl"
    monkeypatch.setattr("research.marketdata.writer.MAX_BATCH_AGE_S", 0.02)
    monkeypatch.setattr("research.marketdata.writer.RETRY_DELAYS_S", (0.01,))
    writer = BatchWriter(db, quarantine_path=quarantine, spill_path=tmp_path / "unwritten.jsonl")
    _, run_id = run_scripted(script, (["BTC"], ["bbo", "trades"]), db, writer=writer, duration_s=0.5, now_ms=90_000)

    assert db.failed == 4  # the outage really happened
    with md_session_factory() as s:
        run = s.get(Run, run_id)
        assert (run.ended_time, run.end_reason) == (90_000, "shutdown")
        assert s.scalar(select(func.count()).select_from(RunAssetActivity).where(RunAssetActivity.ended_at.is_(None))) == 0
        conns = s.scalars(select(Connection).order_by(Connection.init_time)).all()
        assert len(conns) == 5
        assert [c.ended_time for c in conns] == [10_000 * (k + 1) + (4 if k == 2 else 3) for k in range(4)] + [50_003]
        assert [c.end_reason for c in conns] == ["close"] * 4 + ["shutdown"]
        assert s.scalar(select(func.count()).select_from(ConnectionSubscription)) == 10
        assert s.scalar(select(func.count()).select_from(ConnectionSubscription)
                        .where(ConnectionSubscription.unsubscribed_at.is_(None))) == 0
        for table in (Bbo, Trade):
            assert s.scalar(select(func.count()).select_from(table).where(table.connection_id.is_(None))) == 0
        tids = s.scalars(select(Trade.tid).order_by(Trade.tid)).all()
        assert tids == sorted(k * 10 + d for k in range(5) for d in (1, 5))
        assert s.scalar(select(func.count()).select_from(Bbo)) == 5
        conn_ids = {c.id for c in conns}
        assert set(s.scalars(select(Bbo.connection_id)).all()) == conn_ids

    (line,) = quarantine.read_text(encoding="utf-8").splitlines()
    record = json.loads(line)
    assert record["table"] == "bbo" and record["row"]["bid_n"] == 2**31
    assert not (tmp_path / "unwritten.jsonl").exists()
