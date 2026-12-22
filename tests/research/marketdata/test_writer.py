import json
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import psycopg2
import pytest

from research.marketdata import writer as writer_module
from research.marketdata.schema import Bbo, Trade
from research.marketdata.writer import BatchWriter, WriterStats


class _SinkSession:
    """The psycopg2-like part of a Session that the writer uses: it is its own connection, DBAPI connection
    and cursor, and keeps what execute_values sends until commit."""

    def __init__(self, sink):
        self.sink = sink
        self.pending = []
        self.dbapi_connection = self

    def connection(self):
        return SimpleNamespace(connection=self)

    def cursor(self):
        return nullcontext(self)

    def execute(self, sql):
        """The writer's SET LOCAL."""

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(is_disconnect=self.sink.is_disconnect))

    def commit(self):
        with self.sink.lock:
            self.sink.executes.extend(self.pending)
            self.sink.commits += 1
        self.pending = []

    def rollback(self):
        self.pending = []
        self.sink.rollbacks += 1

    def close(self):
        pass


def _fake_execute_values(cursor, sql, values, page_size):
    table = sql.split('"')[1]
    columns = [c.strip('" ') for c in sql.split("(", 1)[1].split(")", 1)[0].split(",")]
    rows = [dict(zip(columns, value, strict=True)) for value in values]
    assert page_size >= len(rows)  # one statement per batch
    cursor.sink.maybe_fail()
    if any(r.get("server_time") in cursor.sink.poison_times for r in rows):
        raise cursor.sink.poison_error("poison row")
    cursor.pending.append((table, rows))


@pytest.fixture(autouse=True)
def _fake_psycopg2(monkeypatch):
    monkeypatch.setattr(writer_module, "execute_values", _fake_execute_values)


class FakeSink:
    """Thread-safe callable session factory that records committed executes. ``failures`` (or ``down``)
    make executes fail with the psycopg2 ``error``; rows whose server_time is in ``poison_times`` fail
    with ``poison_error``. ``disconnect`` is the dialect's answer about a driver error."""

    def __init__(self, failures=0, poison_times=(), error=psycopg2.OperationalError, poison_error=psycopg2.IntegrityError,
                 disconnect=False):
        self.is_disconnect = lambda exc, connection, cursor: disconnect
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
                raise self.error("db down")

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


def test_batches_by_size_and_flushes_on_stop(patch_writer):
    sink = FakeSink()
    patch_writer(MAX_BATCH_ROWS=5, MAX_BATCH_AGE_S=60)
    writer = BatchWriter(sink)
    for i in range(12):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)

    sizes = [len(rows) for _, rows in sink.executes]
    assert all(s <= 5 for s in sizes)
    assert sum(sizes) == 12
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == list(range(12))
    assert writer.stats() == WriterStats(queued=0, written={"bbo": 12}, failed_attempts=0, quarantined=0, alive=False, spilled=0)


def test_flushes_by_age_without_stop(patch_writer):
    sink = FakeSink()
    patch_writer(MAX_BATCH_ROWS=1000, MAX_BATCH_AGE_S=0.05)
    writer = BatchWriter(sink)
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


def test_groups_rows_by_table_and_key_set(patch_writer):
    sink = FakeSink()
    patch_writer(MAX_BATCH_ROWS=100, MAX_BATCH_AGE_S=60)
    writer = BatchWriter(sink)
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
    # Each row arrived with exactly its own key set.
    assert sink.rows("bbo") == [_bbo_row(1)]
    assert sorted(sink.rows("trades"), key=lambda r: r["tid"]) == [trade, {**trade, "tid": 8, "hash": "0xabc"}]
    assert writer.stats().written == {"bbo": 1, "trades": 2}


def test_retries_without_dropping_rows(patch_writer):
    sink = FakeSink(failures=2)
    sleeps = []
    patch_writer(MAX_BATCH_ROWS=100, MAX_BATCH_AGE_S=60, RETRY_DELAYS_S=(1, 2, 5), sleep=sleeps.append)
    writer = BatchWriter(sink)
    for i in range(7):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)

    assert sleeps == [1, 2]
    assert sink.rollbacks == 2
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == list(range(7))
    stats = writer.stats()
    assert stats.written == {"bbo": 7}
    assert stats.failed_attempts == 2


def test_last_retry_delay_repeats(patch_writer):
    sink = FakeSink(failures=5)
    sleeps = []
    patch_writer(MAX_BATCH_AGE_S=60, RETRY_DELAYS_S=(1, 2), sleep=sleeps.append)
    writer = BatchWriter(sink)
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    writer.stop(timeout_s=10)

    assert sleeps == [1, 2, 2, 2, 2]
    assert len(sink.rows("bbo")) == 1


def test_rows_submitted_during_retry_sleep_are_flushed_on_stop(patch_writer):
    sink = FakeSink(failures=1)
    in_sleep = threading.Event()
    release = threading.Event()

    def blocking_sleep(_delay):
        in_sleep.set()
        assert release.wait(10)

    patch_writer(MAX_BATCH_AGE_S=0.05, RETRY_DELAYS_S=(1,), sleep=blocking_sleep)
    writer = BatchWriter(sink)
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    assert in_sleep.wait(10)
    writer.submit(Bbo.__table__, _bbo_row(2))
    writer.submit(Bbo.__table__, _bbo_row(3))

    stop_errors = []

    def run_stop():
        try:
            writer.stop(timeout_s=10)
        except BaseException as exc:  # noqa: BLE001 - captured and asserted below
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
    assert writer.stats().queued == 0


@pytest.mark.parametrize("error", [psycopg2.OperationalError, psycopg2.InterfaceError])
def test_transient_error_retries_same_batch(error, patch_writer):
    sink = FakeSink(failures=1, error=error)
    sleeps = []
    patch_writer(MAX_BATCH_AGE_S=60, RETRY_DELAYS_S=(1,), sleep=sleeps.append)
    writer = BatchWriter(sink)
    for i in range(3):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)

    assert sleeps == [1]
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == [0, 1, 2]
    assert writer.stats().quarantined == 0


def test_session_construction_failure_is_transient(patch_writer):
    calls = []
    sink = FakeSink()

    def factory():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("cannot connect")
        return sink()

    sleeps = []
    patch_writer(MAX_BATCH_AGE_S=60, RETRY_DELAYS_S=(1,), sleep=sleeps.append)
    writer = BatchWriter(factory)
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    writer.stop(timeout_s=10)

    assert sleeps == [1]
    assert len(sink.rows("bbo")) == 1


def test_poison_row_is_quarantined_and_rest_written(tmp_path, patch_writer):
    sink = FakeSink(poison_times={3})
    quarantine = tmp_path / "quarantine.jsonl"
    patch_writer(MAX_BATCH_ROWS=100, MAX_BATCH_AGE_S=60, sleep=lambda _d: pytest.fail("must not retry a non-transient error"))
    writer = BatchWriter(sink, quarantine_path=quarantine)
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
    assert stats.quarantined == 1
    assert stats.written == {"bbo": 7}
    assert stats.failed_attempts == 0


def test_poison_row_without_quarantine_path_is_logged(caplog, patch_writer):
    sink = FakeSink(poison_times={1})
    patch_writer(MAX_BATCH_AGE_S=60)
    writer = BatchWriter(sink)
    writer.submit(Bbo.__table__, _bbo_row(0))
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.stop(timeout_s=10)

    assert [r["server_time"] for r in sink.rows("bbo")] == [0]
    assert writer.stats().quarantined == 1
    assert any("'server_time': 1" in rec.getMessage() for rec in caplog.records)


def test_stop_raises_if_writer_thread_died(caplog, patch_writer):
    sink = FakeSink()
    patch_writer(MAX_BATCH_AGE_S=0.01)
    writer = BatchWriter(sink)
    writer.start()
    writer.submit(Bbo.__table__, 5)  # not a dict: grouping blows up
    with caplog.at_level("CRITICAL", logger="research.marketdata.writer"):
        with pytest.raises(RuntimeError, match="unwritten"):
            writer.stop(timeout_s=10)

    stats = writer.stats()
    assert stats.alive is False
    assert stats.queued == 1


def test_submit_after_stop_raises():
    writer = BatchWriter(FakeSink())
    writer.start()
    writer.stop(timeout_s=10)
    with pytest.raises(RuntimeError, match="after stop"):
        writer.submit(Bbo.__table__, _bbo_row(1))


def test_retry_log_includes_queue_depth(caplog, patch_writer):
    sink = FakeSink(failures=1)
    patch_writer(MAX_BATCH_AGE_S=60, RETRY_DELAYS_S=(1,), sleep=lambda _d: None)
    writer = BatchWriter(sink)
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.stop(timeout_s=10)

    assert any("rows queued" in rec.getMessage() for rec in caplog.records)


def test_idle_writer_writes_nothing_and_stops_cleanly(patch_writer):
    sink = FakeSink()
    patch_writer(MAX_BATCH_AGE_S=0.01)
    writer = BatchWriter(sink)
    writer.start()
    threading.Event().wait(0.2)
    writer.stop(timeout_s=10)
    assert sink.executes == []
    assert sink.commits == 0


def _db_down_writer(tmp_path, patch_writer, spill=True):
    """Writer whose database never comes back while `release` is unset."""
    sink = FakeSink(failures=10**9)
    release = threading.Event()
    in_sleep = threading.Event()

    def sleep(_delay):
        in_sleep.set()
        release.wait(10)
        if release.is_set():
            sink.failures_left = 0  # database back: let the daemon thread finish

    patch_writer(MAX_BATCH_ROWS=2, MAX_BATCH_AGE_S=0.01, RETRY_DELAYS_S=(1,), sleep=sleep)
    writer = BatchWriter(sink, spill_path=(tmp_path / "unwritten.jsonl") if spill else None)
    return writer, sink, release, in_sleep


def test_stop_timeout_spills_every_unwritten_row(tmp_path, patch_writer):
    writer, sink, release, in_sleep = _db_down_writer(tmp_path, patch_writer)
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


def test_stop_timeout_without_spill_path_logs_count(tmp_path, caplog, patch_writer):
    writer, _sink, release, in_sleep = _db_down_writer(tmp_path, patch_writer, spill=False)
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


def test_dead_thread_rows_are_spilled(tmp_path, patch_writer):
    spill = tmp_path / "unwritten.jsonl"
    patch_writer(MAX_BATCH_AGE_S=60)
    writer = BatchWriter(FakeSink(), spill_path=spill)
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.submit(Bbo.__table__, 5)  # not a dict: grouping blows up, thread dies
    writer.start()
    with pytest.raises(RuntimeError, match="died"):
        writer.stop(timeout_s=10)
    records = [json.loads(line) for line in spill.read_text(encoding="utf-8").splitlines()]
    assert [r["row"] for r in records] == [_bbo_row(1), 5]


def test_rows_arriving_during_a_batch_wait_commit_together(patch_writer):
    """One wake-up per batch: rows submitted while the batch waits land in one commit."""
    import time
    sink = FakeSink()
    patch_writer(MAX_BATCH_AGE_S=0.3)
    writer = BatchWriter(sink)
    writer.start()
    for i in range(20):
        writer.submit(Bbo.__table__, _bbo_row(i))
        time.sleep(0.005)
    time.sleep(0.5)
    assert sink.commits == 1
    assert len(sink.rows("bbo")) == 20
    writer.stop(timeout_s=5)


def test_stop_cuts_a_batch_wait_short(patch_writer):
    import time
    sink = FakeSink()
    batch_age_s = 30
    patch_writer(MAX_BATCH_AGE_S=batch_age_s)
    writer = BatchWriter(sink)
    writer.start()
    writer.submit(Bbo.__table__, _bbo_row(1))
    time.sleep(0.05)                      # the writer is now waiting on its 30 s batch
    t = time.monotonic()
    writer.stop(timeout_s=5)
    assert time.monotonic() - t < batch_age_s / 3      # waiting out the batch would take all of it
    assert len(sink.rows("bbo")) == 1


def test_backlog_beyond_max_batch_rows_flushes_back_to_back(patch_writer):
    import time
    sink = FakeSink()
    patch_writer(MAX_BATCH_ROWS=10)
    writer = BatchWriter(sink)
    waits = []
    writer._wake.wait = lambda timeout=None: waits.append(timeout) or False      # count the batch waits, do not sit them out
    for i in range(35):                   # queued before the thread starts: a backlog
        writer.submit(Bbo.__table__, _bbo_row(i))
    t = time.monotonic()
    writer.start()
    while len(sink.rows("bbo")) < 35 and time.monotonic() - t < 10:
        time.sleep(0.01)
    assert len(sink.rows("bbo")) == 35 and sink.commits == 4
    assert len(waits) == 1                # one batch wait, not four
    writer.stop(timeout_s=5)


# -- queue cap during database outages ----------------------------------------


def _spilled_times(path):
    if not path.exists():
        return []
    return [json.loads(line)["row"]["server_time"]
            for line in path.read_text(encoding="utf-8").splitlines()]


def _cap_errors(caplog):
    return [r for r in caplog.records
            if r.levelname == "ERROR" and "over the cap" in r.getMessage()]


def test_queue_over_the_cap_spills_oldest_rows_during_an_outage(tmp_path, caplog, patch_writer):
    spill = tmp_path / "unwritten.jsonl"
    sink = FakeSink(failures=4)
    observed = []
    feed = iter(range(10, 50))  # rows 0-9 are queued before start; 40 more arrive mid-outage

    def sleep(_delay):
        # Runs on the writer thread between attempts: record the backlog, then
        # let the producer add 10 rows while the database is still down.
        observed.append(writer.stats().queued)
        for i in [next(feed, None) for _ in range(10)]:
            if i is not None:
                writer.submit(Bbo.__table__, _bbo_row(i))

    patch_writer(MAX_BATCH_ROWS=5, MAX_BATCH_AGE_S=0.01, RETRY_DELAYS_S=(0.01,), sleep=sleep, MAX_QUEUE_ROWS=10)
    writer = BatchWriter(sink, spill_path=spill)
    for i in range(10):
        writer.submit(Bbo.__table__, _bbo_row(i))
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.start()
        for _ in range(500):  # wait until the first outage is over and its rows are settled
            if writer.stats().queued == 0 and not sink.failures_left:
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
    assert stats.spilled == len(spilled) > 0
    assert sum(stats.written.values()) == len(written)
    assert sorted(written + spilled) == list(range(80))  # every row exactly once
    assert len(first_outage) >= 4 and max(first_outage) <= 10 + 5  # never above cap + one batch
    assert len(_cap_errors(caplog)) == 2
    assert stats.queued == 0


def test_stop_during_an_over_cap_outage_still_ends_the_writer_and_loses_nothing(tmp_path, patch_writer):
    """A cap of one row makes the cap take everything, the stop request included: stop() must still end the
    writer, and every row is written or spilled exactly once."""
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

    patch_writer(MAX_BATCH_ROWS=5, MAX_BATCH_AGE_S=0.01, RETRY_DELAYS_S=(0.01,), sleep=sleep, MAX_QUEUE_ROWS=1)
    writer = BatchWriter(sink, spill_path=spill)
    expected = list(range(25))
    for i in expected[:5]:
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    assert in_sleep.wait(10)  # batch 0-4 is being retried
    for i in expected[5:]:
        writer.submit(Bbo.__table__, _bbo_row(i))

    stop_errors = []

    def run_stop():
        try:
            writer.stop(timeout_s=10)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            stop_errors.append(exc)

    stopper = threading.Thread(target=run_stop)
    stopper.start()
    while stopper.is_alive():  # rows racing stop() are submitted until it has refused one
        try:
            writer.submit(Bbo.__table__, _bbo_row(len(expected)))
            expected.append(len(expected))
        except RuntimeError:
            break
        threading.Event().wait(0.001)
    release.set()
    stopper.join(10)

    assert not stopper.is_alive() and stop_errors == []
    assert not writer.stats().alive and writer.stats().queued == 0
    written = [r["server_time"] for r in sink.rows("bbo")]
    spilled = _spilled_times(spill)
    assert writer.stats().spilled == len(spilled) > 0
    assert sorted(written + spilled) == expected  # all written or spilled, exactly once


def test_cap_and_stop_timeout_spill_each_row_once(tmp_path, patch_writer):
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

    patch_writer(MAX_BATCH_ROWS=5, MAX_BATCH_AGE_S=0.01, RETRY_DELAYS_S=(0.01,), sleep=sleep, MAX_QUEUE_ROWS=10)
    writer = BatchWriter(sink, spill_path=spill)
    for i in range(30):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    assert in_sleep.wait(10)  # first failure already capped the backlog
    capped = writer.stats().spilled
    assert capped > 0
    try:
        with pytest.raises(TimeoutError, match=f"{30 - capped} rows unwritten"):
            writer.stop(timeout_s=0.2)
        assert sorted(_spilled_times(spill)) == list(range(30))
    finally:
        release.set()


def test_stop_spills_without_the_lock_when_another_spill_is_stuck(tmp_path, caplog, patch_writer):
    writer, _sink, release, in_sleep = _db_down_writer(tmp_path, patch_writer)
    patch_writer(_SPILL_LOCK_TIMEOUT_S=0.05)
    writer.start()
    writer.submit(Bbo.__table__, _bbo_row(1))
    assert in_sleep.wait(10)
    try:
        with writer._spill_lock, pytest.raises(TimeoutError, match="1 rows unwritten"):    # a spill that never ends
            writer.stop(timeout_s=0.05)
        assert _spilled_times(tmp_path / "unwritten.jsonl") == [1] and "spill lock still held" in caplog.text
    finally:
        release.set()


def test_no_spill_path_means_no_cap(patch_writer):
    sink = FakeSink(failures=3)
    observed = []

    def sleep(_delay):
        observed.append(writer.stats().queued)

    patch_writer(MAX_BATCH_ROWS=5, MAX_BATCH_AGE_S=0.01, RETRY_DELAYS_S=(0.01,), sleep=sleep, MAX_QUEUE_ROWS=10)
    writer = BatchWriter(sink)
    for i in range(50):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == list(range(50))
    assert writer.stats().spilled == 0
    assert len(observed) == 3 and min(observed) >= 50  # nothing was taken off the queue


# -- a spill file that cannot be written, and stop() racing the cap's write --------


def test_a_spill_file_that_cannot_be_written_never_drops_rows(tmp_path, caplog, patch_writer):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, so the spill file cannot be created under it")
    sink = FakeSink(failures=4)
    patch_writer(MAX_BATCH_ROWS=5, MAX_BATCH_AGE_S=0.01, RETRY_DELAYS_S=(0.01,), sleep=_tiny_sleep, MAX_QUEUE_ROWS=10)
    writer = BatchWriter(sink, spill_path=blocker / "unwritten.jsonl")
    for i in range(40):
        writer.submit(Bbo.__table__, _bbo_row(i))
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.start()
        writer.stop(timeout_s=10)
    assert sorted(r["server_time"] for r in sink.rows("bbo")) == list(range(40))  # the rows stayed queued, all written
    assert writer.stats().spilled == 0
    assert any("could not write spill file" in r.getMessage() for r in caplog.records)


def _block_the_first_spill_open(monkeypatch, path, outcomes):
    """Patch the OS boundary: each append-open of ``path`` plays the next outcome (None opens it for real, an
    exception is raised). The first open also signals ``entered`` and waits for ``gate``."""
    import builtins
    real_open = builtins.open
    entered, gate, lock, plays = threading.Event(), threading.Event(), threading.Lock(), list(outcomes)

    def fake_open(file, mode="r", *args, **kwargs):
        if str(file) != str(path) or not mode.startswith("a"):
            return real_open(file, mode, *args, **kwargs)
        with lock:
            outcome = plays.pop(0) if plays else None
            first = not entered.is_set()
            entered.set()
        if first:
            assert gate.wait(10)
        if outcome is not None:
            raise outcome
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    return entered, gate


@pytest.mark.parametrize("outcomes, lost", [
    ([None, None], ()),                                  # the cap's write finishes after stop() asked
    ([OSError("transient"), None, None], ()),            # the cap's write fails: its rows are written once anyway
    ([OSError("gone")] * 3, (3, 5)),                     # nothing can be written: the lost rows are reported
])
def test_stop_racing_the_caps_spill_write_loses_no_row_and_reports_what_it_cannot_write(
        tmp_path, monkeypatch, caplog, outcomes, lost, patch_writer):
    spill = tmp_path / "unwritten.jsonl"
    entered, gate = _block_the_first_spill_open(monkeypatch, spill, outcomes)
    sink = FakeSink(failures=10**9)
    patch_writer(MAX_BATCH_ROWS=5, MAX_BATCH_AGE_S=0.01, RETRY_DELAYS_S=(0.01,), sleep=_tiny_sleep, MAX_QUEUE_ROWS=1)
    writer = BatchWriter(sink, spill_path=spill)
    for i in range(8):  # 5 go in flight, 3 stay queued over the cap of 1
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    try:
        assert entered.wait(10)  # the cap is writing its 3 rows
        threading.Timer(0.5, gate.set).start()
        with caplog.at_level("ERROR", logger="research.marketdata.writer"):
            with pytest.raises(TimeoutError):
                writer.stop(timeout_s=0.2)
            assert gate.is_set()  # stop() waited for the cap's write instead of returning past it
        messages = [r.getMessage() for r in caplog.records]
        if lost:
            assert not spill.exists()
            assert all(any(f"{n} unwritten rows lost" in m for m in messages) for n in lost)
        else:
            assert sorted(_spilled_times(spill)) == list(range(8))  # each row once
    finally:
        gate.set()
        sink.failures_left = 0  # database back: let the daemon thread finish
        for _ in range(500):
            if not writer.stats().alive:
                break
            threading.Event().wait(0.01)


# -- the insert statement ------------------------------------------------------


def test_single_column_rows_are_sent_as_tuples(patch_writer):
    sink = FakeSink()
    patch_writer(MAX_BATCH_AGE_S=60)
    writer = BatchWriter(sink)
    writer.submit(Bbo.__table__, {"coin_id": 1})
    writer.submit(Bbo.__table__, {"coin_id": 2})
    writer.start()
    writer.stop(timeout_s=10)
    assert sink.rows("bbo") == [{"coin_id": 1}, {"coin_id": 2}]
    assert writer.stats().quarantined == 0


def test_a_plain_database_error_the_dialect_calls_a_disconnect_is_retried(patch_writer):
    sink = FakeSink(failures=1, error=psycopg2.DatabaseError, disconnect=True)
    sleeps = []
    patch_writer(MAX_BATCH_AGE_S=60, RETRY_DELAYS_S=(1,), sleep=sleeps.append)
    writer = BatchWriter(sink)
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    writer.stop(timeout_s=10)
    assert sleeps == [1]
    assert len(sink.rows("bbo")) == 1 and writer.stats().quarantined == 0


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


def test_db_outage_mid_run_with_concurrent_submits_writes_each_row_once_in_order(patch_writer):
    """DB goes down for a while mid-run while another thread keeps submitting: after recovery
    every row is committed exactly once and per-table order is preserved."""
    db = FakeSink()
    patch_writer(MAX_BATCH_ROWS=50, MAX_BATCH_AGE_S=0.005, RETRY_DELAYS_S=(0.001,), sleep=_tiny_sleep)
    writer = BatchWriter(db)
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
    assert stats.written == {"bbo": n, "trades": n}
    assert stats.queued == 0 and stats.quarantined == 0
    assert stats.failed_attempts > 0 and stats.failed_attempts == db.transient_failures


def test_k_failed_flushes_then_ok(patch_writer):
    """K consecutive transient failures, then success: nothing dropped, K retries counted."""
    db = FakeSink(failures=7)
    sleeps = []
    patch_writer(MAX_BATCH_ROWS=10, MAX_BATCH_AGE_S=60, RETRY_DELAYS_S=(1, 2), sleep=sleeps.append)
    writer = BatchWriter(db)
    for i in range(35):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)
    assert [r["server_time"] for r in db.rows("bbo")] == list(range(35))
    assert sleeps == [1, 2, 2, 2, 2, 2, 2]
    assert writer.stats().failed_attempts == 7


def test_three_producers_concurrently(patch_writer):
    """3 producer threads submitting 10k rows each concurrently: all 30k written once, and each
    producer's rows keep their submission order."""
    db = FakeSink()
    patch_writer(MAX_BATCH_ROWS=2_000, MAX_BATCH_AGE_S=0.01)
    writer = BatchWriter(db)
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


def test_large_backlog_drains_respecting_max_batch_rows(patch_writer):
    """A 50k-row backlog (e.g. after an outage) drains completely in batches <= max_batch_rows."""
    db = FakeSink()
    patch_writer(MAX_BATCH_ROWS=1_000, MAX_BATCH_AGE_S=60)
    writer = BatchWriter(db)
    for i in range(50_000):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=20)
    assert len(db.rows("bbo")) == 50_000
    sizes = [len(rows) for _, rows in db.executes]
    assert max(sizes) <= 1_000
    assert len(sizes) >= 50


def test_data_error_is_poison_not_transient(tmp_path, patch_writer):
    """A DataError (e.g. value out of BigInteger range) is quarantined at once, never retried."""
    db = FakeSink(poison_times={13}, poison_error=psycopg2.DataError)
    q = tmp_path / "q.jsonl"
    patch_writer(MAX_BATCH_AGE_S=60, sleep=lambda _d: pytest.fail("DataError must not be retried"))
    writer = BatchWriter(db, quarantine_path=q)
    for i in range(20):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    writer.stop(timeout_s=10)
    assert sorted(r["server_time"] for r in db.rows("bbo")) == [i for i in range(20) if i != 13]
    (line,) = q.read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["row"]["server_time"] == 13
    assert "DataError" in json.loads(line)["error"]


def test_unwritable_quarantine_file_logs_rows_and_keeps_going(tmp_path, caplog, patch_writer):
    """Quarantine path is unusable (a directory): the bad row is logged at ERROR with its
    contents and the writer keeps writing later batches."""
    db = FakeSink(poison_times={1})
    patch_writer(MAX_BATCH_ROWS=2, MAX_BATCH_AGE_S=60)
    writer = BatchWriter(db, quarantine_path=tmp_path)
    for i in range(6):
        writer.submit(Bbo.__table__, _bbo_row(i))
    writer.start()
    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        writer.stop(timeout_s=10)
    assert sorted(r["server_time"] for r in db.rows("bbo")) == [0, 2, 3, 4, 5]
    assert any("could not write quarantine file" in r.getMessage() for r in caplog.records)
    assert any("'server_time': 1" in r.getMessage() for r in caplog.records)
    assert writer.stats().quarantined == 1


def test_stop_twice_is_harmless(patch_writer):
    """Calling stop() a second time after a clean stop returns quietly."""
    db = FakeSink()
    patch_writer(MAX_BATCH_AGE_S=60)
    writer = BatchWriter(db)
    writer.submit(Bbo.__table__, _bbo_row(1))
    writer.start()
    writer.stop(timeout_s=10)
    writer.stop(timeout_s=10)
    assert writer.stats().queued == 0
    assert len(db.rows("bbo")) == 1


def test_stop_before_start_is_a_noop_and_submit_after_raises():
    """stop() on a never-started writer does nothing; submit after a stop raises."""
    writer = BatchWriter(FakeSink())
    writer.stop()
    writer.start()
    writer.stop(timeout_s=10)
    with pytest.raises(RuntimeError):
        writer.submit(Bbo.__table__, _bbo_row(1))


def test_thread_exits_after_timeout_spill_once_db_recovers(tmp_path, patch_writer):
    """stop() times out while the DB is down (rows spilled); when the DB comes back the
    daemon thread finishes its batch and EXITS within a bounded time (no idle-forever thread)."""
    db = FakeSink()
    db.down = True
    release = threading.Event()
    in_sleep = threading.Event()

    def sleep(_d):
        in_sleep.set()
        release.wait(5)

    patch_writer(MAX_BATCH_ROWS=2, MAX_BATCH_AGE_S=0.01, RETRY_DELAYS_S=(1,), sleep=sleep)
    writer = BatchWriter(db, spill_path=tmp_path / "unwritten.jsonl")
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
