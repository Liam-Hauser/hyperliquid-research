import threading

from sqlalchemy.exc import OperationalError

from research.marketdata.schema import Bbo, Trade
from research.marketdata.writer import BatchWriter


class FakeSession:
    def __init__(self, sink):
        self._sink = sink
        self._pending = []

    def execute(self, stmt, rows):
        self._sink.maybe_fail()
        self._pending.append((stmt.table.name, list(rows)))

    def commit(self):
        self._sink.executes.extend(self._pending)
        self._pending = []
        self._sink.commits += 1

    def rollback(self):
        self._pending = []
        self._sink.rollbacks += 1

    def close(self):
        pass


class FakeSink:
    """Callable session factory that records committed executes."""

    def __init__(self, failures=0):
        self.executes = []  # (table name, rows) committed
        self.commits = 0
        self.rollbacks = 0
        self.failures_left = failures

    def maybe_fail(self):
        if self.failures_left > 0:
            self.failures_left -= 1
            raise OperationalError("INSERT", {}, Exception("db down"))

    def __call__(self):
        return FakeSession(self)

    def rows(self, table_name):
        return [r for name, rows in self.executes if name == table_name for r in rows]


def _bbo_row(i):
    return {
        "coin_id": 1,
        "connection_id": None,
        "server_time": i,
        "local_recv_time": i,
        "bid_px": 1,
        "bid_sz": 1,
        "bid_n": 1,
        "ask_px": 2,
        "ask_sz": 2,
        "ask_n": 2,
    }


def test_batches_by_size_and_flushes_on_stop():
    sink = FakeSink()
    writer = BatchWriter(sink, max_batch_rows=5, max_batch_age_s=60)
    for i in range(12):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)

    sizes = [len(rows) for _, rows in sink.executes]
    assert all(s <= 5 for s in sizes)
    assert sum(sizes) == 12
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == list(range(12))
    assert writer.stats() == {"queued": 0, "written": {"bbo": 12}, "failed_attempts": 0}


def test_flushes_by_age_without_stop():
    sink = FakeSink()
    writer = BatchWriter(sink, max_batch_rows=1000, max_batch_age_s=0.05)
    writer.start()
    try:
        writer.submit(Bbo.__table__, _bbo_row(1))
        waiter = threading.Event()
        for _ in range(100):
            if sink.rows("bbo"):
                break
            waiter.wait(0.05)
        assert len(sink.rows("bbo")) == 1
    finally:
        writer.stop(timeout_s=10)


def test_groups_rows_by_table_and_key_set():
    sink = FakeSink()
    writer = BatchWriter(sink, max_batch_rows=100, max_batch_age_s=60)
    trade = {
        "coin_id": 1,
        "tid": 7,
        "server_time": 1,
        "local_recv_time": 1,
        "side": "B",
        "px": 1,
        "sz": 1,
    }
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.submit(Trade.__table__, trade)
    writer.submit(Trade.__table__, {**trade, "tid": 8, "hash": "0xabc"})
    writer.start()
    writer.stop(timeout_s=10)

    assert len(sink.rows("bbo")) == 1
    assert sorted(r["tid"] for r in sink.rows("trades")) == [7, 8]
    assert sink.commits == 1
    # Every execute has a homogeneous key set.
    for _, rows in sink.executes:
        assert len({frozenset(r) for r in rows}) == 1
    assert writer.stats()["written"] == {"bbo": 1, "trades": 2}


def test_retries_without_dropping_rows():
    sink = FakeSink(failures=2)
    sleeps = []
    writer = BatchWriter(
        sink,
        max_batch_rows=100,
        max_batch_age_s=60,
        retry_delays_s=(1, 2, 5),
        sleep=sleeps.append,
    )
    for i in range(7):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)

    assert sleeps == [1, 2]
    assert sink.rollbacks == 2
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == list(range(7))
    stats = writer.stats()
    assert stats["written"] == {"bbo": 7}
    assert stats["failed_attempts"] == 2


def test_last_retry_delay_repeats():
    sink = FakeSink(failures=5)
    sleeps = []
    writer = BatchWriter(
        sink,
        max_batch_age_s=60,
        retry_delays_s=(1, 2),
        sleep=sleeps.append,
    )
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    writer.stop(timeout_s=10)

    assert sleeps == [1, 2, 2, 2, 2]
    assert len(sink.rows("bbo")) == 1


def test_rows_submitted_during_retry_sleep_are_flushed_on_stop():
    sink = FakeSink(failures=1)
    in_sleep = threading.Event()
    release = threading.Event()

    def blocking_sleep(_delay):
        in_sleep.set()
        assert release.wait(10)

    writer = BatchWriter(
        sink, max_batch_age_s=0.05, retry_delays_s=(1,), sleep=blocking_sleep
    )
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    assert in_sleep.wait(10)
    writer.submit(Bbo.__table__, _bbo_row(2))
    writer.submit(Bbo.__table__, _bbo_row(3))
    stopper = threading.Thread(target=writer.stop, kwargs={"timeout_s": 10})
    stopper.start()
    release.set()
    stopper.join(10)

    assert sorted(r["server_time"] for r in sink.rows("bbo")) == [1, 2, 3]
    assert writer.stats()["queued"] == 0


def test_idle_writer_writes_nothing_and_stops_cleanly():
    sink = FakeSink()
    writer = BatchWriter(sink, max_batch_age_s=0.01)
    writer.start()
    threading.Event().wait(0.2)
    writer.stop(timeout_s=10)
    assert sink.executes == []
    assert sink.commits == 0
