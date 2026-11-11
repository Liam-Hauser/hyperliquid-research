"""Scenario test: full collector on hl_general_test -- real tracker, real BatchWriter, real asset
sync -- through a reconnect storm with a poison row and a database outage window (no network)."""

import json
import threading
import time

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from _scn_fakes import ScriptedWs, bbo_msg
from research.marketdata.collector import MarketDataCollector
from research.marketdata.schema import (
    Bbo,
    Connection,
    ConnectionSubscription,
    Run,
    RunAssetActivity,
    Trade,
)
from research.marketdata.tracker import CollectionTracker
from research.marketdata.writer import BatchWriter

pytestmark = pytest.mark.integration


class FakeMarketClient:
    def meta(self):
        return {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}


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
    return {"channel": "trades", "data": [
        {"coin": "BTC", "side": "B", "px": "100.5", "sz": "0.1", "time": 1_000 * tid, "hash": "0x1",
         "tid": tid, "users": ["0xb", "0xs"]} for tid in tids]}


def test_storm_poison_and_outage_end_to_end(md_session, md_session_factory, tmp_path):
    """5 reconnect cycles, one bbo whose order count overflows INTEGER (poison) and a 4-call DB
    outage mid-run: every run/connection/subscription/activity row is closed, no row lacks a
    connection, trade tids are unique, the poison row is quarantined and row counts match."""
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
    writer = BatchWriter(db, max_batch_age_s=0.02, retry_delays_s=(0.01,), sleep=lambda _d: time.sleep(0.01),
                         quarantine_path=quarantine, spill_path=tmp_path / "unwritten.jsonl")
    collector = MarketDataCollector(
        ["BTC"], ["bbo", "trades"], db, FakeMarketClient(),
        duration_s=0.5,
        ws_client_factory=lambda **kw: ScriptedWs(script, **kw),
        tracker=CollectionTracker(db),
        writer=writer,
        clock_ms=lambda: 90_000,
        db_retry_wait=lambda _d: time.sleep(0.01),
    )
    run_id = collector.run()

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
