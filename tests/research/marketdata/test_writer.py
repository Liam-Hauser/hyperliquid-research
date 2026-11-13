import json
import threading

import pytest
from sqlalchemy.exc import DataError, IntegrityError, InterfaceError, OperationalError

from research.marketdata.schema import Bbo, Trade
from research.marketdata.writer import _STOP, BatchWriter


class _SinkSession:
    def __init__(self, sink):
        self._sink = sink
        self._pending = []

    def execute(self, stmt, rows):
        self._sink.maybe_fail()
        if any(r.get("server_time") in self._sink.poison_times for r in rows):
            raise self._sink.poison_error("INSERT", {}, Exception("poison row"))
        self._pending.append((stmt.table.name, list(rows)))

    def commit(self):
        with self._sink.lock:
            self._sink.executes.extend(self._pending)
            self._sink.commits += 1
        self._pending = []

    def rollback(self):
        self._pending = []
        self._sink.rollbacks += 1

    def close(self):
        pass


class FakeSink:
    """Thread-safe callable session factory that records committed executes. ``failures`` (or ``down``)
    make executes fail transiently with ``error``; rows whose server_time is in ``poison_times`` fail
    with ``poison_error``."""

    def __init__(self, failures=0, poison_times=(), error=OperationalError, poison_error=IntegrityError):
        self.lock = threading.Lock()
        self.poison_times = set(poison_times)
        self.error = error
        self.poison_error = poison_error
        self.executes = []  # (table name, rows) committed
        self.commits = 0
        self.rollbacks = 0
        self.failures_left = failures
        self.down = False
        self.transient_failures = 0
        self.failed = threading.Event()  # set once an execute has failed transiently

    def maybe_fail(self):
        with self.lock:
            if self.down or self.failures_left > 0:
                self.failures_left = max(0, self.failures_left - 1)
                self.transient_failures += 1
                self.failed.set()
                raise self.error("INSERT", {}, Exception("db down"))

    def __call__(self):
        return _SinkSession(self)

    def rows(self, table_name):
        with self.lock:
            return [r for name, rows in self.executes if name == table_name for r in rows]


def _bbo_row(i, **over):
    row = {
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
    row.update(over)
    return row


def _trade_row(tid):
    return {"coin_id": 1, "connection_id": 1, "tid": tid, "server_time": tid, "local_recv_time": tid,
            "side": "B", "px": 1, "sz": 1}


def _tiny_sleep(_delay):
    threading.Event().wait(0.001)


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
    assert writer.stats() == {
        "queued": 0,
        "written": {"bbo": 12},
        "failed_attempts": 0,
        "quarantined": 0,
        "alive": False,
        "spilled": 0,
    }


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

    stop_errors = []

    def run_stop():
        try:
            writer.stop(timeout_s=10)
        except BaseException as exc:  # captured and asserted below
            stop_errors.append(exc)

    stopper = threading.Thread(target=run_stop)
    stopper.start()
    # Deterministic ordering: only release the retry sleep once stop() has
    # been requested, so the sentinel is queued behind rows 2 and 3.
    for _ in range(1000):
        if writer._stop_requested:
            break
        threading.Event().wait(0.01)
    assert writer._stop_requested
    release.set()
    stopper.join(10)

    assert not stopper.is_alive()
    assert stop_errors == []
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == [1, 2, 3]
    assert writer.stats()["queued"] == 0


@pytest.mark.parametrize("error", [OperationalError, InterfaceError])
def test_transient_error_retries_same_batch(error):
    sink = FakeSink(failures=1, error=error)
    sleeps = []
    writer = BatchWriter(
        sink, max_batch_age_s=60, retry_delays_s=(1,), sleep=sleeps.append
    )
    for i in range(3):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)

    assert sleeps == [1]
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == [0, 1, 2]
    assert writer.stats()["quarantined"] == 0


def test_session_construction_failure_is_transient():
    calls = []
    sink = FakeSink()

    def factory():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("cannot connect")
        return sink()

    sleeps = []
    writer = BatchWriter(
        factory, max_batch_age_s=60, retry_delays_s=(1,), sleep=sleeps.append
    )
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    writer.stop(timeout_s=10)

    assert sleeps == [1]
    assert len(sink.rows("bbo")) == 1


def test_poison_row_is_quarantined_and_rest_written(tmp_path):
    sink = FakeSink(poison_times={3})
    quarantine = tmp_path / "quarantine.jsonl"
    writer = BatchWriter(
        sink,
        max_batch_rows=100,
        max_batch_age_s=60,
        sleep=lambda _d: pytest.fail("must not retry a non-transient error"),
        quarantine_path=quarantine,
    )
    for i in range(8):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)

    assert sorted(r["server_time"] for r in sink.rows("bbo")) == [0, 1, 2, 4, 5, 6, 7]
    lines = quarantine.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["table"] == "bbo"
    assert record["row"] == _bbo_row(3)
    assert "IntegrityError" in record["error"]
    stats = writer.stats()
    assert stats["quarantined"] == 1
    assert stats["written"] == {"bbo": 7}
    assert stats["failed_attempts"] == 0


def test_poison_row_without_quarantine_path_is_logged(caplog):
    sink = FakeSink(poison_times={1})
    writer = BatchWriter(sink, max_batch_age_s=60)
    writer.submit(Bbo.__table__, _bbo_row(0))
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.stop(timeout_s=10)

    assert [r["server_time"] for r in sink.rows("bbo")] == [0]
    assert writer.stats()["quarantined"] == 1
    assert any("'server_time': 1" in rec.getMessage() for rec in caplog.records)


def test_stop_raises_if_writer_thread_died(caplog):
    sink = FakeSink()
    writer = BatchWriter(sink, max_batch_age_s=0.01)
    writer.start()
    writer.submit(Bbo.__table__, 5)  # not a dict: grouping blows up
    with caplog.at_level("CRITICAL", logger="research.marketdata.writer"):
        with pytest.raises(RuntimeError, match="unwritten"):
            writer.stop(timeout_s=10)

    stats = writer.stats()
    assert stats["alive"] is False
    assert stats["queued"] == 1


def test_submit_after_stop_raises():
    writer = BatchWriter(FakeSink())
    writer.start()
    writer.stop(timeout_s=10)
    with pytest.raises(RuntimeError, match="after stop"):
        writer.submit(Bbo.__table__, _bbo_row(1))


def test_retry_log_includes_queue_depth(caplog):
    sink = FakeSink(failures=1)
    writer = BatchWriter(
        sink, max_batch_age_s=60, retry_delays_s=(1,), sleep=lambda _d: None
    )
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.stop(timeout_s=10)

    assert any("rows queued" in rec.getMessage() for rec in caplog.records)


def test_idle_writer_writes_nothing_and_stops_cleanly():
    sink = FakeSink()
    writer = BatchWriter(sink, max_batch_age_s=0.01)
    writer.start()
    threading.Event().wait(0.2)
    writer.stop(timeout_s=10)
    assert sink.executes == []
    assert sink.commits == 0


def _db_down_writer(tmp_path, spill=True):
    """Writer whose database never comes back while `release` is unset."""
    sink = FakeSink(failures=10**9)
    release = threading.Event()
    in_sleep = threading.Event()

    def sleep(_delay):
        in_sleep.set()
        release.wait(10)
        if release.is_set():
            sink.failures_left = 0  # database back: let the daemon thread finish

    writer = BatchWriter(
        sink,
        max_batch_rows=2,
        max_batch_age_s=0.01,
        retry_delays_s=(1,),
        sleep=sleep,
        spill_path=(tmp_path / "unwritten.jsonl") if spill else None,
    )
    return writer, sink, release, in_sleep


def test_stop_timeout_spills_every_unwritten_row(tmp_path):
    writer, sink, release, in_sleep = _db_down_writer(tmp_path)
    writer.start()
    for i in range(5):
        writer.submit(Bbo.__table__, _bbo_row(i))
    assert in_sleep.wait(10)  # first batch is being retried; the rest is queued
    try:
        with pytest.raises(TimeoutError, match="5 rows unwritten"):
            writer.stop(timeout_s=0.2)
        lines = (tmp_path / "unwritten.jsonl").read_text(encoding="utf-8").splitlines()
        records = [json.loads(line) for line in lines]
        assert {r["table"] for r in records} == {"bbo"}
        assert sorted(r["row"]["server_time"] for r in records) == list(range(5))
        assert records[0]["row"] == _bbo_row(records[0]["row"]["server_time"])
    finally:
        release.set()


def test_stop_timeout_without_spill_path_logs_count(tmp_path, caplog):
    writer, _sink, release, in_sleep = _db_down_writer(tmp_path, spill=False)
    writer.start()
    for i in range(3):
        writer.submit(Bbo.__table__, _bbo_row(i))
    assert in_sleep.wait(10)
    try:
        with caplog.at_level("ERROR", logger="research.marketdata.writer"):
            with pytest.raises(TimeoutError):
                writer.stop(timeout_s=0.2)
        assert any("3 unwritten rows" in r.getMessage() for r in caplog.records)
    finally:
        release.set()


def test_dead_thread_rows_are_spilled(tmp_path):
    spill = tmp_path / "unwritten.jsonl"
    writer = BatchWriter(FakeSink(), max_batch_age_s=60, spill_path=spill)
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.submit(Bbo.__table__, 5)  # not a dict: grouping blows up, thread dies
    writer.start()
    with pytest.raises(RuntimeError, match="died"):
        writer.stop(timeout_s=10)
    records = [json.loads(line) for line in spill.read_text(encoding="utf-8").splitlines()]
    assert [r["row"] for r in records] == [_bbo_row(1), 5]


def test_rows_arriving_during_a_batch_wait_commit_together():
    """One wake-up per batch: rows submitted while the batch waits land in one commit."""
    import time
    sink = FakeSink()
    writer = BatchWriter(sink, max_batch_age_s=0.3)
    writer.start()
    for i in range(20):
        writer.submit(Bbo.__table__, _bbo_row(i))
        time.sleep(0.005)
    time.sleep(0.5)
    assert sink.commits == 1
    assert len(sink.rows("bbo")) == 20
    writer.stop(timeout_s=5)


def test_stop_cuts_a_batch_wait_short():
    import time
    sink = FakeSink()
    writer = BatchWriter(sink, max_batch_age_s=30)
    writer.start()
    writer.submit(Bbo.__table__, _bbo_row(1))
    time.sleep(0.05)                      # the writer is now waiting on its 30 s batch
    t = time.monotonic()
    writer.stop(timeout_s=5)
    assert time.monotonic() - t < 2
    assert len(sink.rows("bbo")) == 1


def test_backlog_beyond_max_batch_rows_flushes_back_to_back():
    import time
    sink = FakeSink()
    writer = BatchWriter(sink, max_batch_rows=10, max_batch_age_s=0.5)
    for i in range(35):                   # queued before the thread starts: a backlog
        writer.submit(Bbo.__table__, _bbo_row(i))
    t = time.monotonic()
    writer.start()
    while len(sink.rows("bbo")) < 35 and time.monotonic() - t < 5:
        time.sleep(0.01)
    assert len(sink.rows("bbo")) == 35
    assert time.monotonic() - t < 1.5      # one batch wait, not four
    assert sink.commits == 4
    writer.stop(timeout_s=5)


def test_default_batch_age_is_two_seconds():
    import inspect
    assert inspect.signature(BatchWriter).parameters["max_batch_age_s"].default == 2.0


# -- queue cap during database outages ----------------------------------------


def _spilled_times(path):
    if not path.exists():
        return []
    return [json.loads(line)["row"]["server_time"]
            for line in path.read_text(encoding="utf-8").splitlines()]


def _cap_errors(caplog):
    return [r for r in caplog.records
            if r.levelname == "ERROR" and "over the cap" in r.getMessage()]


def test_queue_over_the_cap_spills_oldest_rows_during_an_outage(tmp_path, caplog):
    spill = tmp_path / "unwritten.jsonl"
    sink = FakeSink(failures=4)
    observed = []
    feed = iter(range(10, 50))  # rows 0-9 are queued before start; 40 more arrive mid-outage

    def sleep(_delay):
        # Runs on the writer thread between attempts: record the backlog, then
        # let the producer add 10 rows while the database is still down.
        observed.append(writer.stats()["queued"])
        for i in [next(feed, None) for _ in range(10)]:
            if i is not None:
                writer.submit(Bbo.__table__, _bbo_row(i))

    writer = BatchWriter(sink, max_batch_rows=5, max_batch_age_s=0.01, retry_delays_s=(0.01,),
                         sleep=sleep, spill_path=spill, max_queue_rows=10)
    for i in range(10):
        writer.submit(Bbo.__table__, _bbo_row(i))
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.start()
        for _ in range(500):  # wait until the first outage is over and its rows are settled
            if writer.stats()["queued"] == 0 and not sink.failures_left:
                break
            threading.Event().wait(0.01)
        assert len(_cap_errors(caplog)) == 1  # one ERROR for the whole first outage
        first_outage = list(observed)
        # A second outage is a new episode: one more ERROR.
        sink.failures_left = 3
        for i in range(50, 80):
            writer.submit(Bbo.__table__, _bbo_row(i))
        writer.stop(timeout_s=10)

    written = [r["server_time"] for r in sink.rows("bbo")]
    spilled = _spilled_times(spill)
    stats = writer.stats()
    assert stats["spilled"] == len(spilled) > 0
    assert sum(stats["written"].values()) == len(written)
    assert sorted(written + spilled) == list(range(80))  # every row exactly once
    assert len(first_outage) >= 4 and max(first_outage) <= 10 + 5  # never above cap + one batch
    assert len(_cap_errors(caplog)) == 2
    assert stats["queued"] == 0


def test_stop_during_an_over_cap_outage_keeps_the_sentinel(tmp_path):
    spill = tmp_path / "unwritten.jsonl"
    sink = FakeSink(failures=10**9)
    in_sleep = threading.Event()
    release = threading.Event()
    sleeps = []

    def sleep(_delay):
        sleeps.append(_delay)
        if len(sleeps) == 1:
            in_sleep.set()
            assert release.wait(10)
        elif len(sleeps) == 3:
            sink.failures_left = 0  # database back after the capped attempt

    writer = BatchWriter(sink, max_batch_rows=5, max_batch_age_s=0.01, retry_delays_s=(0.01,),
                         sleep=sleep, spill_path=spill, max_queue_rows=10)
    for i in range(5):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    assert in_sleep.wait(10)  # batch 0-4 is being retried
    for i in range(5, 25):
        writer.submit(Bbo.__table__, _bbo_row(i))

    stop_errors = []

    def run_stop():
        try:
            writer.stop(timeout_s=10)
        except BaseException as exc:  # asserted below
            stop_errors.append(exc)

    stopper = threading.Thread(target=run_stop)
    stopper.start()
    for _ in range(1000):
        if writer._stop_requested:
            break
        threading.Event().wait(0.01)
    assert writer._stop_requested
    # Rows racing stop() can land behind the sentinel; the cap then takes the
    # sentinel too and must put it back.
    for i in range(25, 40):
        writer._queue.put((Bbo.__table__, _bbo_row(i)))
    release.set()
    stopper.join(10)

    assert not stopper.is_alive()
    assert stop_errors == []
    assert not writer.stats()["alive"]
    written = [r["server_time"] for r in sink.rows("bbo")]
    spilled = _spilled_times(spill)
    assert writer.stats()["spilled"] == len(spilled) > 0
    assert sorted(written + spilled) == list(range(40))  # all written or spilled, exactly once
    assert writer.stats()["queued"] == 0
    assert writer._queue.qsize() == 0


def test_cap_and_stop_timeout_spill_each_row_once(tmp_path):
    """stop() times out while the cap is active: every row is in the spill file
    exactly once (the in-flight batch may also reach the DB later -- documented)."""
    spill = tmp_path / "unwritten.jsonl"
    sink = FakeSink(failures=10**9)
    in_sleep = threading.Event()
    release = threading.Event()

    def sleep(_delay):
        in_sleep.set()
        release.wait(10)
        if release.is_set():
            sink.failures_left = 0  # database back: let the daemon thread finish

    writer = BatchWriter(sink, max_batch_rows=5, max_batch_age_s=0.01, retry_delays_s=(0.01,),
                         sleep=sleep, spill_path=spill, max_queue_rows=10)
    for i in range(30):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    assert in_sleep.wait(10)  # first failure already capped the backlog
    capped = writer.stats()["spilled"]
    assert capped > 0
    try:
        with pytest.raises(TimeoutError, match=f"{30 - capped} rows unwritten"):
            writer.stop(timeout_s=0.2)
        assert sorted(_spilled_times(spill)) == list(range(30))
    finally:
        release.set()


def test_no_spill_path_means_no_cap():
    sink = FakeSink(failures=3)
    observed = []

    def sleep(_delay):
        observed.append(writer._queue.qsize() + len(writer._in_flight))

    writer = BatchWriter(sink, max_batch_rows=5, max_batch_age_s=0.01, retry_delays_s=(0.01,),
                         sleep=sleep, max_queue_rows=10)
    for i in range(50):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == list(range(50))
    assert writer.stats()["spilled"] == 0
    assert len(observed) == 3 and min(observed) >= 50  # nothing was taken off the queue


# -- cap-write failures and stop() races --------------------------------------


def _capping_writer(tmp_path, max_queue_rows, n_rows):
    """Writer (thread not started) with n_rows queued over a cap of max_queue_rows."""
    writer = BatchWriter(FakeSink(), max_batch_rows=5, spill_path=tmp_path / "unwritten.jsonl",
                         max_queue_rows=max_queue_rows)
    for i in range(n_rows):
        writer.submit(Bbo.__table__, _bbo_row(i))
    return writer


def test_cap_write_failure_before_stop_keeps_the_rows_queued(tmp_path, monkeypatch):
    writer = _capping_writer(tmp_path, max_queue_rows=10, n_rows=30)

    def fail(_rows):
        raise OSError("disk full")

    monkeypatch.setattr(writer, "_append_spill_locked", fail)
    writer._cap_queue()

    assert writer._queue.qsize() == 30  # nothing dropped: the rows went back into the queue
    assert writer.stats() == {"queued": 30, "written": {}, "failed_attempts": 0, "quarantined": 0,
                              "alive": False, "spilled": 0}
    assert not writer._spill_lock.locked()


def _stop_during_cap_write(writer, outcomes):
    """Patch the locked spill append: the first call (the cap's) starts stop()'s spill on another
    thread, waits until it has marked the writer spilled and is blocked on the spill lock, then
    plays outcomes[0]; later calls play the following outcomes (None writes, an exception raises)."""
    calls = []
    real_append = writer._append_spill_locked
    stopper_result = []
    stopper = threading.Thread(target=lambda: stopper_result.append(writer._spill_remaining()))

    def append(rows):
        calls.append(len(rows))
        if len(calls) == 1:
            stopper.start()
            for _ in range(500):
                if writer._spilled:
                    break
                threading.Event().wait(0.01)
            assert writer._spilled
            threading.Event().wait(0.2)
            calls.append(("stopper alive during the cap write", stopper.is_alive()))
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        real_append(rows)

    writer._append_spill_locked = append
    return calls, stopper, stopper_result


def test_stop_waits_for_a_cap_write_in_progress(tmp_path):
    """stop()'s spill passes through the spill lock even with nothing left to spill, so it never
    returns while the cap is still writing rows it already took off the queue."""
    writer = _capping_writer(tmp_path, max_queue_rows=1, n_rows=6)  # cap takes every row
    calls, stopper, stopper_result = _stop_during_cap_write(writer, [None])
    writer._cap_queue()
    stopper.join(10)

    assert ("stopper alive during the cap write", True) in calls
    assert stopper_result == [0]
    assert sorted(_spilled_times(tmp_path / "unwritten.jsonl")) == list(range(6))
    assert writer.stats()["queued"] == 0


def test_cap_write_failure_after_stop_spilled_writes_the_rows_itself(tmp_path, caplog):
    """The cap write fails after stop() already spilled the backlog: nobody reads the queue any
    more, so the cap writes its rows to the spill file itself instead of re-queueing them."""
    writer = _capping_writer(tmp_path, max_queue_rows=10, n_rows=30)  # cap takes 25, 5 stay queued
    calls, stopper, stopper_result = _stop_during_cap_write(
        writer, [OSError("transient disk error"), None, None])
    writer._cap_queue()
    stopper.join(10)

    assert ("stopper alive during the cap write", True) in calls
    assert stopper_result == [5]
    assert sorted(_spilled_times(tmp_path / "unwritten.jsonl")) == list(range(30))  # each once
    assert writer._queue.qsize() == 0
    assert writer.stats()["queued"] == 0


def test_cap_write_failure_after_stop_spilled_logs_the_lost_rows(tmp_path, caplog):
    writer = _capping_writer(tmp_path, max_queue_rows=10, n_rows=30)
    calls, stopper, _ = _stop_during_cap_write(
        writer, [OSError("disk gone"), OSError("disk gone"), OSError("disk gone")])
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer._cap_queue()
        stopper.join(10)

    messages = [r.getMessage() for r in caplog.records]
    assert any("25 unwritten rows lost" in m for m in messages)  # the cap's rows
    assert any("5 unwritten rows lost" in m for m in messages)   # stop()'s rows
    assert writer._queue.qsize() == 0  # not re-queued into a queue nobody reads


def test_stop_spill_does_not_wait_forever_on_a_stuck_spill_lock(tmp_path, monkeypatch, caplog):
    import research.marketdata.writer as writer_module

    monkeypatch.setattr(writer_module, "_SPILL_LOCK_TIMEOUT_S", 0.2)
    writer = _capping_writer(tmp_path, max_queue_rows=10**6, n_rows=3)
    writer._spill_lock.acquire()  # a writer hung inside a file write
    try:
        with caplog.at_level("ERROR", logger="research.marketdata.writer"):
            assert writer._spill_remaining() == 3
    finally:
        writer._spill_lock.release()
    assert sorted(_spilled_times(tmp_path / "unwritten.jsonl")) == [0, 1, 2]
    assert any("spill lock" in r.getMessage() for r in caplog.records)


# -- reload_jsonl --------------------------------------------------------------


class _ReloadSession:
    def __init__(self):
        self.inserted = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def begin_nested(self):
        return self

    def execute(self, _stmt, rows):
        self.inserted.extend(rows)

        class _Result:
            def all(self_inner):
                return list(rows)

        return _Result()

    def commit(self):
        pass


def test_reload_skips_a_truncated_last_line_with_a_warning(tmp_path, caplog):
    from research.marketdata.writer import reload_jsonl

    path = tmp_path / "unwritten.jsonl"
    good = [json.dumps({"table": "bbo", "row": _bbo_row(i)}) for i in range(2)]
    truncated = json.dumps({"table": "bbo", "row": _bbo_row(2)})[:40]  # hard kill mid-write
    path.write_text("\n".join([*good, truncated]), encoding="utf-8")
    session = _ReloadSession()

    with caplog.at_level("WARNING", logger="research.marketdata.writer"):
        assert reload_jsonl(path, lambda: session) == 2
    assert [r["server_time"] for r in session.inserted] == [0, 1]
    assert any(r.levelname == "WARNING" and "truncated" in r.getMessage() for r in caplog.records)


def test_reload_still_rejects_a_corrupt_line_that_is_not_the_last(tmp_path):
    from research.marketdata.writer import reload_jsonl

    path = tmp_path / "unwritten.jsonl"
    lines = [json.dumps({"table": "bbo", "row": _bbo_row(0)}), "{not json",
             json.dumps({"table": "bbo", "row": _bbo_row(1)})]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        reload_jsonl(path, lambda: _ReloadSession())


# -- scenarios: outages, concurrency, backlogs and bad files -----------------------------------


def test_db_outage_mid_run_with_concurrent_submits_writes_each_row_once_in_order():
    """DB goes down for a while mid-run while another thread keeps submitting: after recovery
    every row is committed exactly once and per-table order is preserved."""
    db = FakeSink()
    writer = BatchWriter(db, max_batch_rows=50, max_batch_age_s=0.005, retry_delays_s=(0.001,), sleep=_tiny_sleep)
    writer.start()
    n = 3_000

    def produce():
        for i in range(n):
            writer.submit(Bbo.__table__, _bbo_row(i))
            writer.submit(Trade.__table__, _trade_row(i))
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
    db = FakeSink(failures=7)
    sleeps = []
    writer = BatchWriter(db, max_batch_rows=10, max_batch_age_s=60, retry_delays_s=(1, 2), sleep=sleeps.append)
    for i in range(35):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)
    assert [r["server_time"] for r in db.rows("bbo")] == list(range(35))
    assert sleeps == [1, 2, 2, 2, 2, 2, 2]
    assert writer.stats()["failed_attempts"] == 7


def test_three_producers_concurrently():
    """3 producer threads submitting 10k rows each concurrently: all 30k written once, and each
    producer's rows keep their submission order."""
    db = FakeSink()
    writer = BatchWriter(db, max_batch_rows=2_000, max_batch_age_s=0.01)
    writer.start()
    barrier = threading.Barrier(3)

    def produce(p):
        barrier.wait()
        for i in range(10_000):
            writer.submit(Bbo.__table__, _bbo_row(i, local_recv_time=p))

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
    db = FakeSink()
    writer = BatchWriter(db, max_batch_rows=1_000, max_batch_age_s=60)
    for i in range(50_000):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=20)
    assert len(db.rows("bbo")) == 50_000
    sizes = [len(rows) for _, rows in db.executes]
    assert max(sizes) <= 1_000
    assert len(sizes) >= 50


def test_data_error_is_poison_not_transient(tmp_path):
    """A DataError (e.g. value out of BigInteger range) is quarantined at once, never retried."""
    db = FakeSink(poison_times={13}, poison_error=DataError)
    q = tmp_path / "q.jsonl"
    writer = BatchWriter(db, max_batch_age_s=60, quarantine_path=q,
                         sleep=lambda _d: pytest.fail("DataError must not be retried"))
    for i in range(20):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)
    assert sorted(r["server_time"] for r in db.rows("bbo")) == [i for i in range(20) if i != 13]
    (line,) = q.read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["row"]["server_time"] == 13
    assert "DataError" in json.loads(line)["error"]


def test_unwritable_quarantine_file_logs_rows_and_keeps_going(tmp_path, caplog):
    """Quarantine path is unusable (a directory): the bad row is logged at ERROR with its
    contents and the writer keeps writing later batches."""
    db = FakeSink(poison_times={1})
    writer = BatchWriter(db, max_batch_rows=2, max_batch_age_s=60, quarantine_path=tmp_path)
    for i in range(6):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.stop(timeout_s=10)
    assert sorted(r["server_time"] for r in db.rows("bbo")) == [0, 2, 3, 4, 5]
    assert any("could not write quarantine file" in r.getMessage() for r in caplog.records)
    assert any("'server_time': 1" in r.getMessage() for r in caplog.records)
    assert writer.stats()["quarantined"] == 1


def test_stop_twice_is_harmless():
    """Calling stop() a second time after a clean stop returns quietly."""
    db = FakeSink()
    writer = BatchWriter(db, max_batch_age_s=60)
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    writer.stop(timeout_s=10)
    writer.stop(timeout_s=10)
    assert writer.stats()["queued"] == 0
    assert len(db.rows("bbo")) == 1


def test_stop_before_start_is_a_noop_and_submit_after_raises():
    """stop() on a never-started writer does nothing; submit after a stop raises."""
    writer = BatchWriter(FakeSink())
    writer.stop()
    writer.start()
    writer.stop(timeout_s=10)
    with pytest.raises(RuntimeError):
        writer.submit(Bbo.__table__, _bbo_row(1))


def test_thread_exits_after_timeout_spill_once_db_recovers(tmp_path):
    """stop() times out while the DB is down (rows spilled); when the DB comes back the
    daemon thread finishes its batch and EXITS within a bounded time (no idle-forever thread)."""
    db = FakeSink()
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
        writer.submit(Bbo.__table__, _bbo_row(i))
    assert in_sleep.wait(5)
    with pytest.raises(TimeoutError):
        writer.stop(timeout_s=0.1)
    db.down = False
    release.set()
    writer._thread.join(2)
    assert not writer._thread.is_alive()
