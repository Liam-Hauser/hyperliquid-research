"""Scenario tests: BatchWriter under outages, concurrency, backlogs and bad files (fake sessions)."""

import json
import threading
import time

import pytest
from sqlalchemy.exc import DataError, OperationalError

from research.marketdata.schema import Bbo, Trade
from research.marketdata.writer import BatchWriter

BBO = Bbo.__table__
TRADES = Trade.__table__


class FakeDb:
    """Thread-safe fake database: ``down`` makes every execute fail transiently;
    ``fail_flushes`` fails that many executes; ``poison`` server_times raise DataError."""

    def __init__(self, fail_flushes=0, poison=()):
        self.lock = threading.Lock()
        self.committed: list[tuple[str, dict]] = []
        self.executes: list[int] = []  # rows per committed execute
        self.fail_flushes = fail_flushes
        self.down = False
        self.poison = set(poison)
        self.transient_failures = 0
        self.failed = threading.Event()

    def __call__(self):
        return _Session(self)

    def rows(self, table):
        with self.lock:
            return [r for name, r in self.committed if name == table]


class _Session:
    def __init__(self, db):
        self.db, self.pending = db, []

    def execute(self, stmt, rows):
        with self.db.lock:
            if self.db.down or self.db.fail_flushes > 0:
                self.db.fail_flushes = max(0, self.db.fail_flushes - 1)
                self.db.transient_failures += 1
                self.db.failed.set()
                raise OperationalError("INSERT", {}, Exception("server closed the connection"))
        if any(r["server_time"] in self.db.poison for r in rows):
            raise DataError("INSERT", {}, Exception("bigint out of range"))
        self.pending.append((stmt.table.name, list(rows)))

    def commit(self):
        with self.db.lock:
            for name, rows in self.pending:
                self.db.committed.extend((name, r) for r in rows)
                self.db.executes.append(len(rows))
        self.pending = []

    def rollback(self):
        self.pending = []

    def close(self):
        pass


def bbo_row(i, producer=0):
    return {"coin_id": 1, "connection_id": 1, "server_time": i, "local_recv_time": producer,
            "bid_px": 1, "bid_sz": 1, "bid_n": 1, "ask_px": 2, "ask_sz": 2, "ask_n": 2}


def trade_row(tid):
    return {"coin_id": 1, "connection_id": 1, "tid": tid, "server_time": tid, "local_recv_time": tid,
            "side": "B", "px": 1, "sz": 1}


def tiny_sleep(_delay):
    threading.Event().wait(0.001)


def test_db_outage_mid_run_with_concurrent_submits_writes_each_row_once_in_order():
    """DB goes down for a while mid-run while another thread keeps submitting: after recovery
    every row is committed exactly once and per-table order is preserved."""
    db = FakeDb()
    writer = BatchWriter(db, max_batch_rows=50, max_batch_age_s=0.005, retry_delays_s=(0.001,), sleep=tiny_sleep)
    writer.start()
    n = 3_000

    def produce():
        for i in range(n):
            writer.submit(BBO, bbo_row(i))
            writer.submit(TRADES, trade_row(i))
            if i == 1_000:
                db.down = True
            if i == 2_000:
                assert db.failed.wait(5)  # the outage must really have hit a flush
                db.down = False
            if i % 200 == 0:
                threading.Event().wait(0.002)

    producer = threading.Thread(target=produce)
    producer.start()
    producer.join(10)
    writer.stop(timeout_s=10)

    assert [r["server_time"] for r in db.rows("bbo")] == list(range(n))
    assert [r["tid"] for r in db.rows("trades")] == list(range(n))
    stats = writer.stats()
    assert stats["written"] == {"bbo": n, "trades": n}
    assert stats["queued"] == 0 and stats["quarantined"] == 0
    assert stats["failed_attempts"] > 0 and stats["failed_attempts"] == db.transient_failures


def test_k_failed_flushes_then_ok():
    """K consecutive transient failures, then success: nothing dropped, K retries counted."""
    db = FakeDb(fail_flushes=7)
    sleeps = []
    writer = BatchWriter(db, max_batch_rows=10, max_batch_age_s=60, retry_delays_s=(1, 2), sleep=sleeps.append)
    for i in range(35):
        writer.submit(BBO, bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)
    assert [r["server_time"] for r in db.rows("bbo")] == list(range(35))
    assert sleeps == [1, 2, 2, 2, 2, 2, 2]
    assert writer.stats()["failed_attempts"] == 7


def test_three_producers_concurrently():
    """3 producer threads submitting 10k rows each concurrently: all 30k written once, and each
    producer's rows keep their submission order."""
    db = FakeDb()
    writer = BatchWriter(db, max_batch_rows=2_000, max_batch_age_s=0.01)
    writer.start()
    barrier = threading.Barrier(3)

    def produce(p):
        barrier.wait()
        for i in range(10_000):
            writer.submit(BBO, bbo_row(i, producer=p))

    threads = [threading.Thread(target=produce, args=(p,)) for p in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    writer.stop(timeout_s=10)

    rows = db.rows("bbo")
    assert len(rows) == 30_000
    for p in range(3):
        assert [r["server_time"] for r in rows if r["local_recv_time"] == p] == list(range(10_000))


def test_large_backlog_drains_respecting_max_batch_rows():
    """A 50k-row backlog (e.g. after an outage) drains completely in batches <= max_batch_rows."""
    db = FakeDb()
    writer = BatchWriter(db, max_batch_rows=1_000, max_batch_age_s=60)
    for i in range(50_000):
        writer.submit(BBO, bbo_row(i))
    writer.start()
    writer.stop(timeout_s=20)
    assert len(db.rows("bbo")) == 50_000
    assert max(db.executes) <= 1_000
    assert len(db.executes) >= 50


def test_data_error_is_poison_not_transient(tmp_path):
    """A DataError (e.g. value out of BigInteger range) is quarantined at once, never retried."""
    db = FakeDb(poison={13})
    q = tmp_path / "q.jsonl"
    writer = BatchWriter(db, max_batch_age_s=60, quarantine_path=q,
                         sleep=lambda _d: pytest.fail("DataError must not be retried"))
    for i in range(20):
        writer.submit(BBO, bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)
    assert sorted(r["server_time"] for r in db.rows("bbo")) == [i for i in range(20) if i != 13]
    (line,) = q.read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["row"]["server_time"] == 13
    assert "DataError" in json.loads(line)["error"]


def test_unwritable_quarantine_file_logs_rows_and_keeps_going(tmp_path, caplog):
    """Quarantine path is unusable (a directory): the bad row is logged at ERROR with its
    contents and the writer keeps writing later batches."""
    db = FakeDb(poison={1})
    writer = BatchWriter(db, max_batch_rows=2, max_batch_age_s=60, quarantine_path=tmp_path)
    for i in range(6):
        writer.submit(BBO, bbo_row(i))
    writer.start()
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.stop(timeout_s=10)
    assert sorted(r["server_time"] for r in db.rows("bbo")) == [0, 2, 3, 4, 5]
    assert any("could not write quarantine file" in r.getMessage() for r in caplog.records)
    assert any("'server_time': 1" in r.getMessage() for r in caplog.records)
    assert writer.stats()["quarantined"] == 1


def test_stop_twice_is_harmless():
    """Calling stop() a second time after a clean stop returns quietly."""
    db = FakeDb()
    writer = BatchWriter(db, max_batch_age_s=60)
    writer.submit(BBO, bbo_row(1))
    writer.start()
    writer.stop(timeout_s=10)
    writer.stop(timeout_s=10)
    assert writer.stats()["queued"] == 0
    assert len(db.rows("bbo")) == 1


def test_stop_before_start_is_a_noop_and_submit_after_raises():
    """stop() on a never-started writer does nothing; submit after a stop raises."""
    writer = BatchWriter(FakeDb())
    writer.stop()
    writer.start()
    writer.stop(timeout_s=10)
    with pytest.raises(RuntimeError):
        writer.submit(BBO, bbo_row(1))


def test_thread_exits_after_timeout_spill_once_db_recovers(tmp_path):
    """stop() times out while the DB is down (rows spilled); when the DB comes back the
    daemon thread finishes its batch and EXITS within a bounded time (no idle-forever thread)."""
    db = FakeDb()
    db.down = True
    release = threading.Event()
    in_sleep = threading.Event()

    def sleep(_d):
        in_sleep.set()
        release.wait(5)

    writer = BatchWriter(db, max_batch_rows=2, max_batch_age_s=0.01, retry_delays_s=(1,), sleep=sleep,
                         spill_path=tmp_path / "unwritten.jsonl")
    writer.start()
    for i in range(5):
        writer.submit(BBO, bbo_row(i))
    assert in_sleep.wait(5)
    with pytest.raises(TimeoutError):
        writer.stop(timeout_s=0.1)
    db.down = False
    release.set()
    writer._thread.join(2)
    assert not writer._thread.is_alive()
