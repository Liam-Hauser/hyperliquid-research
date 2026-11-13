"""Background batched database writer for the market-data collector.

Single responsibility: accept rows from the websocket thread without ever
blocking it, and insert them into Postgres in batches on a dedicated thread.
A failed batch is retried (same rows, last retry delay repeating forever) so
nothing is ever dropped; duplicate keys are silently ignored.

Error handling: transient database errors (connection loss etc.) retry the same
batch forever. A non-transient error (e.g. a foreign-key violation) isolates the
offending rows by bisection, writes the good rows, and quarantines each bad row
(JSON lines file and/or ERROR log) so a poison row can never stall the writer.

Shutdown with the database down: if ``stop()`` times out (the thread is still
retrying) or the thread died, every row not yet committed -- still queued or in
the batch being retried -- is first written as JSON lines
``{"table": name, "row": row}`` to ``spill_path`` (or, without one, counted in
an ERROR log), and only then is the error raised. The daemon thread may still
commit a spilled batch afterwards, so a spill file can contain rows that are
already in the database; ``reload_jsonl`` re-inserts with ON CONFLICT DO
NOTHING, so trades dedupe by primary key on reload (bbo rows would duplicate).

Queue cap during a long outage: with a ``spill_path``, whenever a transient
failure leaves more than ``max_queue_rows`` rows queued, the writer thread moves
the oldest queued rows (down to half the cap) to the spill file before its next
retry, so memory stays bounded for weeks-long outages. The batch being retried
is never spilled, and a spilled row is never written to the database by this
writer, so each row ends up in exactly one place (reload the file with
``reload_jsonl``). Without a ``spill_path`` there is no cap: nothing is dropped.

Known limitation: if a commit succeeds server-side but the connection drops
before the acknowledgement arrives, the retry re-inserts the batch. `trades`
dedupes on its primary key, but `bbo` rows get a fresh identity id, so that
rare ambiguous-commit case can leave duplicate bbo rows.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from sqlalchemy import Table
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from research.marketdata.schema import MarketDataBase

logger = logging.getLogger(__name__)

_STOP = object()
_QUEUE_WARN_INTERVAL_S = 60.0
RELOAD_CHUNK_ROWS = 1000
# stop()'s spill waits at most this long for the spill lock (a queue-cap write in progress).
_SPILL_LOCK_TIMEOUT_S = 30.0

_Item = tuple[Table, dict[str, Any]]


def _is_transient(exc: Exception) -> bool:
    """Connection-level failures worth retrying; everything else is poison."""
    if isinstance(exc, (OperationalError, InterfaceError)):
        return True
    return isinstance(exc, DBAPIError) and bool(exc.connection_invalidated)


def _insert_rows(session: Any, table: Table, rows: list[dict[str, Any]]) -> None:
    """INSERT ... ON CONFLICT DO NOTHING for rows sharing one key set.

    On a real PostgreSQL session this uses psycopg2's ``execute_values`` on the session's own
    connection and transaction: one statement per batch, ~5x less CPU than SQLAlchemy's
    executemany (measured 19 vs 100 us CPU and 85 vs 430 us wall per row). Driver errors are
    re-raised as the matching SQLAlchemy exception, so retry/bisect classification is unchanged.
    Sessions without a DBAPI connection (test doubles) use the plain SQLAlchemy statement."""
    dbapi = _dbapi_connection(session)
    if dbapi is None:
        session.execute(insert(table).on_conflict_do_nothing(), rows)
        return
    import psycopg2
    from psycopg2.extras import execute_values

    columns = list(rows[0])
    sql = (f'INSERT INTO "{table.name}" ({", ".join(f'"{c}"' for c in columns)}) VALUES %s '
           "ON CONFLICT DO NOTHING")
    values = [tuple(row[c] for c in columns) for row in rows]
    try:
        with dbapi.cursor() as cursor:
            execute_values(cursor, sql, values, page_size=max(len(values), 1))
    except psycopg2.Error as exc:
        # Mark disconnects the way SQLAlchemy itself would (e.g. "SSL SYSCALL error: EOF" arrives as
        # a plain DatabaseError), so _is_transient retries them instead of bisecting the batch.
        try:
            lost = session.get_bind().dialect.is_disconnect(exc, dbapi, None)
        except Exception:  # noqa: BLE001
            lost = False
        raise DBAPIError.instance(sql, None, exc, psycopg2.Error,
                                  connection_invalidated=bool(lost)) from exc


def _dbapi_connection(session: Any) -> Any:
    """The raw psycopg2 connection behind a SQLAlchemy Session, or None (test doubles, other drivers)."""
    connection = getattr(session, "connection", None)
    if connection is None:
        return None
    try:
        raw = connection().connection.dbapi_connection
    except (AttributeError, TypeError):   # not a real Session: fall back to session.execute
        return None
    return raw if type(raw).__module__.startswith("psycopg2") else None


class BatchWriter:
    def __init__(
        self,
        session_factory: Callable[[], Any],
        *,
        max_batch_rows: int = 5000,
        max_batch_age_s: float = 2.0,
        retry_delays_s: tuple[float, ...] = (1, 2, 5, 10, 30),
        warn_queue_rows: int = 200_000,
        sleep: Callable[[float], None] = time.sleep,
        quarantine_path: str | os.PathLike | None = None,
        spill_path: str | os.PathLike | None = None,
        max_queue_rows: int = 1_000_000,
    ) -> None:
        if not retry_delays_s:
            raise ValueError("retry_delays_s must not be empty")
        self._session_factory = session_factory
        self._max_batch_rows = max_batch_rows
        self._max_batch_age_s = max_batch_age_s
        self._retry_delays_s = retry_delays_s
        self._warn_queue_rows = warn_queue_rows
        self._sleep = sleep
        self._quarantine_path = quarantine_path
        self._spill_path = spill_path
        self._max_queue_rows = max_queue_rows

        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._written: Counter[str] = Counter()
        self._failed_attempts = 0
        self._quarantined = 0
        self._stop_requested = False
        self._died = False
        # Rows taken off the queue but not yet committed (guarded by _lock; the
        # writer thread appends to this list only while holding _lock).
        self._in_flight: list[_Item] = []
        self._wake = threading.Event()  # set by stop(): ends a batch wait early
        self._spilled = False  # guarded by _lock; set once stop() spilled the backlog
        # Serialises appends to spill_path. Lock order: _lock -> _spill_lock (the queue cap takes
        # _spill_lock while still holding _lock); nothing takes _lock while holding _spill_lock.
        self._spill_lock = threading.Lock()
        self._cap_idle = threading.Event()  # clear while the queue cap holds rows not yet on disk
        self._cap_idle.set()
        self._last_warn = float("-inf")
        self._cap_spilled = 0  # guarded by _lock; rows moved to spill_path by the queue cap
        self._cap_moving = 0  # guarded by _lock; rows taken by the cap, not yet in the file
        self._cap_logged = False  # writer thread only; the cap ERROR was logged this outage

    def submit(self, table: Table, row: dict[str, Any]) -> None:
        """Thread-safe and non-blocking (the queue is unbounded)."""
        if self._stop_requested:
            raise RuntimeError("BatchWriter.submit() called after stop()")
        self._queue.put((table, row))

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("BatchWriter already started")
        self._thread = threading.Thread(
            target=self._run, name="marketdata-batch-writer", daemon=True
        )
        self._thread.start()

    def stop(self, timeout_s: float = 60) -> None:
        """Flush every row submitted before this call, then join the thread.

        Raises TimeoutError if the thread is still draining after timeout_s,
        and RuntimeError if it died or left rows unwritten -- in both cases
        only after the unwritten rows were spilled (see the module docstring).
        """
        if self._thread is None:
            return
        if not self._stop_requested:  # a second stop() must not queue a second sentinel
            self._stop_requested = True
            self._queue.put(_STOP)
            self._wake.set()  # cut a batch wait short
        self._thread.join(timeout_s)
        if self._thread.is_alive():
            spilled = self._spill_remaining()
            raise TimeoutError(
                f"BatchWriter did not drain within {timeout_s}s "
                f"({spilled} rows unwritten, spilled to {self._spill_path})"
            )
        queued = self.stats()["queued"]
        if self._died or queued:
            spilled = self._spill_remaining()
            raise RuntimeError(
                f"BatchWriter thread {'died' if self._died else 'exited'} with "
                f"{spilled} rows unwritten (spilled to {self._spill_path})"
            )

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "queued": self._queue.qsize() + len(self._in_flight) + self._cap_moving,
                "written": dict(self._written),
                "failed_attempts": self._failed_attempts,
                "quarantined": self._quarantined,
                "alive": self._thread is not None and self._thread.is_alive(),
                "spilled": self._cap_spilled,
            }

    # -- writer thread ---------------------------------------------------

    def _run(self) -> None:
        try:
            self._loop()
        except Exception:
            self._died = True
            logger.critical(
                "batch writer thread died; %d rows unwritten",
                self.stats()["queued"],
                exc_info=True,
            )

    def _loop(self) -> None:
        """Wake once per batch, not once per row: block for a batch's first row, sleep
        until the batch is due (stop() wakes it early), then take everything queued in
        one pass. Per-row wake-ups cost more CPU than the inserts themselves."""
        backlog = False  # the last pass hit max_batch_rows: flush again without waiting
        while True:
            if self._spilled:
                # stop() timed out and spilled every uncommitted row -- the _STOP
                # sentinel included -- so nothing is left to do: exit, don't idle.
                return
            try:
                item = self._queue.get(timeout=self._max_batch_age_s)  # idle: block, don't spin
            except queue.Empty:
                self._maybe_warn()
                continue
            pending: list[_Item] = []
            if item is _STOP:
                self._drain(pending)
                return
            self._take(pending, item)
            if not backlog:
                self._wake.wait(self._max_batch_age_s)
            stop_seen = False
            backlog = True
            while len(pending) < self._max_batch_rows:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    backlog = False
                    break
                if item is _STOP:
                    stop_seen = True
                    break
                self._take(pending, item)
            self._maybe_warn()
            if stop_seen:
                self._drain(pending)
                return
            self._flush(pending)
            self._set_in_flight([])

    def _drain(self, pending: list[_Item]) -> None:
        """Final flush: everything still queued, in max_batch_rows chunks."""
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is not _STOP:
                self._take(pending, item)
        for start in range(0, len(pending), self._max_batch_rows):
            self._flush(pending[start : start + self._max_batch_rows])
            self._set_in_flight(pending[start + self._max_batch_rows :])
        self._set_in_flight([])

    def _flush(self, batch: list[_Item]) -> None:
        """Write one batch; transient errors retry, poison rows are quarantined."""
        # Group by (table, key set) so every executemany has uniform keys.
        groups: dict[tuple[Table, tuple[str, ...]], list[dict[str, Any]]] = {}
        for table, row in batch:
            groups.setdefault((table, tuple(sorted(row))), []).append(row)
        grouped = [(table, rows) for (table, _keys), rows in groups.items()]

        exc = self._try_write(grouped)
        if exc is None:
            self._record_written(grouped)
            return
        logger.error(
            "batch write of %d rows failed non-transiently; isolating bad rows",
            len(batch),
            exc_info=exc,
        )
        for table, rows in grouped:
            self._write_isolating(table, rows)

    def _write_isolating(self, table: Table, rows: list[dict[str, Any]]) -> None:
        """Write rows, bisecting on non-transient failure down to single rows."""
        exc = self._try_write([(table, rows)])
        if exc is None:
            self._record_written([(table, rows)])
        elif len(rows) == 1:
            self._quarantine(table, rows[0], exc)
        else:
            mid = len(rows) // 2
            self._write_isolating(table, rows[:mid])
            self._write_isolating(table, rows[mid:])

    def _try_write(
        self, groups: list[tuple[Table, list[dict[str, Any]]]]
    ) -> Exception | None:
        """One transaction over groups. Transient failures retry forever with
        backoff; returns None on commit or the first non-transient exception."""
        attempt = 0
        while True:
            session = None
            connecting = True
            try:
                session = self._session_factory()
                connecting = False
                for table, rows in groups:
                    _insert_rows(session, table, rows)
                session.commit()
            except Exception as exc:
                self._rollback(session)
                self._close(session)
                if not connecting and not _is_transient(exc):
                    return exc
                with self._lock:
                    self._failed_attempts += 1
                delay = self._retry_delays_s[min(attempt, len(self._retry_delays_s) - 1)]
                attempt += 1
                logger.exception(
                    "batch write failed (attempt %d, %d rows queued); retrying in %ss",
                    attempt,
                    self._queue.qsize(),
                    delay,
                )
                self._cap_queue()
                self._sleep(delay)
                continue
            self._close(session)
            self._cap_logged = False  # a write succeeded: the outage episode is over
            return None

    def _record_written(
        self, groups: list[tuple[Table, list[dict[str, Any]]]]
    ) -> None:
        with self._lock:
            for table, rows in groups:
                self._written[table.name] += len(rows)

    def _quarantine(self, table: Table, row: dict[str, Any], exc: Exception) -> None:
        with self._lock:
            self._quarantined += 1
        if self._quarantine_path is not None:
            try:
                line = json.dumps(
                    {"table": table.name, "row": row, "error": repr(exc)}, default=repr
                )
                with open(self._quarantine_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                    f.flush()
                logger.error("quarantined bad %s row", table.name, exc_info=exc)
                return
            except Exception:
                logger.exception("could not write quarantine file")
        logger.error("quarantined bad %s row: %r", table.name, row, exc_info=exc)

    @staticmethod
    def _rollback(session: Any) -> None:
        if session is None:
            return
        try:
            session.rollback()
        except Exception:
            logger.exception("rollback failed")

    @staticmethod
    def _close(session: Any) -> None:
        if session is None:
            return
        try:
            session.close()
        except Exception:
            logger.exception("session close failed")

    def _set_in_flight(self, rows: list[_Item]) -> None:
        with self._lock:
            self._in_flight = rows

    def _take(self, pending: list[_Item], item: _Item) -> None:
        """Writer thread: move one item into the in-flight batch, or -- if stop()
        already spilled the backlog -- straight to the spill file."""
        with self._lock:
            late = self._spilled
            if not late:
                pending.append(item)
                self._in_flight = pending
        if late:
            self._write_spill([item])

    def _cap_queue(self) -> None:
        """Writer thread, between retries: spill the oldest queued rows while the
        queue is over max_queue_rows. Each item leaves the queue exactly once
        (SimpleQueue.get), so a row taken here is never also taken by
        _spill_remaining or the writer loop; a taken _STOP is put back."""
        if self._spill_path is None or self._queue.qsize() <= self._max_queue_rows:
            return
        target = self._max_queue_rows // 2
        rows: list[_Item] = []
        stop_taken = False
        with self._lock:
            if self._spilled:  # stop() already spilled the backlog
                return
            while self._queue.qsize() > target:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is _STOP:
                    stop_taken = True
                else:
                    rows.append(item)
            self._cap_moving = len(rows)  # still counted as queued until on disk
            self._cap_idle.clear()
            # Take the spill lock before releasing _lock: stop()'s _spill_remaining sets _spilled
            # under _lock and then passes through _spill_lock, so it cannot return mid-write.
            self._spill_lock.acquire()
        written = False
        try:
            if rows:
                self._append_spill_locked(rows)
            written = True
        except Exception:
            logger.exception("could not write spill file %s (%d rows taken by the queue cap)",
                             self._spill_path, len(rows))
        finally:
            self._spill_lock.release()
        orphaned = False
        with self._lock:
            if written:
                self._cap_spilled += len(rows)
                self._cap_moving = 0
            elif self._spilled:
                # stop() already spilled the backlog and nobody reads the queue any more:
                # re-queueing would strand the rows, so write them to the spill file below.
                orphaned = True
            else:
                for item in rows:  # never drop: back into the queue (order is irrelevant)
                    self._queue.put(item)
                self._cap_moving = 0
            if stop_taken:  # after the rows, so stop() still flushes everything
                self._queue.put(_STOP)
        if orphaned:
            try:
                self._write_spill(rows)  # logs "N unwritten rows lost" if this fails too
            finally:
                with self._lock:
                    self._cap_moving = 0
                self._cap_idle.set()
            return
        self._cap_idle.set()
        if not written or not rows:
            return
        if not self._cap_logged:
            self._cap_logged = True
            logger.error(
                "writer queue over the cap (%d rows) during a database outage; spilled the "
                "oldest %d rows to %s (reload with reload_jsonl); further spills this outage "
                "are logged at WARNING",
                self._max_queue_rows, len(rows), self._spill_path,
            )
        else:
            logger.warning("writer queue over the cap: spilled %d more rows to %s",
                           len(rows), self._spill_path)

    # -- spill (runs on the thread that called stop()) ---------------------

    def _spill_remaining(self) -> int:
        """Spill every uncommitted row (in flight + queued); returns the count.

        Always passes through _spill_lock (bounded wait), even with nothing to spill, and then waits
        (bounded) for the queue cap to settle its rows, so stop() never returns while the writer
        thread is still writing rows it took off the queue."""
        with self._lock:
            self._spilled = True
            rows = list(self._in_flight)  # copy: the writer thread may still retry it
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is not _STOP:
                    rows.append(item)
        deadline = time.monotonic() + _SPILL_LOCK_TIMEOUT_S
        acquired = self._spill_lock.acquire(timeout=_SPILL_LOCK_TIMEOUT_S)
        if not acquired:
            logger.error("spill lock still held after %.0f s (a spill-file write is stuck); "
                         "writing %d rows without it", _SPILL_LOCK_TIMEOUT_S, len(rows))
        try:
            if rows:
                self._write_spill_locked(rows)
        finally:
            if acquired:
                self._spill_lock.release()
        if not self._cap_idle.wait(max(deadline - time.monotonic(), 0.0)):
            logger.error("queue cap still writing spilled rows to %s after %.0f s",
                         self._spill_path, _SPILL_LOCK_TIMEOUT_S)
        return len(rows)

    def _append_spill_locked(self, rows: list[_Item]) -> None:
        """Append rows to spill_path as JSON lines; the caller holds _spill_lock. Raises on failure."""
        with open(self._spill_path, "a", encoding="utf-8") as f:
            for table, row in rows:
                f.write(json.dumps({"table": table.name, "row": row}, default=repr) + "\n")
            f.flush()

    def _write_spill(self, rows: list[_Item]) -> None:
        with self._spill_lock:
            self._write_spill_locked(rows)

    def _write_spill_locked(self, rows: list[_Item]) -> None:
        """Spill rows (caller holds _spill_lock, or gave up waiting for it); never raises."""
        if self._spill_path is not None:
            try:
                self._append_spill_locked(rows)
                logger.error("spilled %d unwritten rows to %s", len(rows), self._spill_path)
                return
            except Exception:
                logger.exception("could not write spill file %s", self._spill_path)
        logger.error("%d unwritten rows lost (no spill file written)", len(rows))

    def _maybe_warn(self) -> None:
        queued = self._queue.qsize()
        now = time.monotonic()
        if queued > self._warn_queue_rows and now - self._last_warn >= _QUEUE_WARN_INTERVAL_S:
            self._last_warn = now
            logger.warning("writer queue backlog: %d rows waiting", queued)


def reload_jsonl(path: str | os.PathLike, session_factory: Callable[[], Any]) -> int:
    """Re-insert rows from a spill (``unwritten_*.jsonl``) or quarantine file.

    Each line is ``{"table": name, "row": {...}}`` (extra keys such as
    ``error`` are ignored). Inserts with ON CONFLICT DO NOTHING in one
    transaction and returns the number of rows actually inserted (rows already
    present -- e.g. trades with the same primary key -- are not counted).

    A row the database rejects non-transiently (e.g. a foreign-key violation)
    is isolated by bisection inside savepoints, skipped and logged at ERROR
    (with a final ERROR giving the skipped count), so one bad row never fails
    the whole reload. Transient (connection) errors still raise.

    An undecodable *last* line (a hard kill cut the final append short) is skipped with a
    WARNING; an undecodable line anywhere else still raises ValueError.
    """
    tables = MarketDataBase.metadata.tables
    groups: dict[tuple[str, tuple[str, ...]], list[dict[str, Any]]] = {}
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()
    last = max((i for i, line in enumerate(lines) if line.strip()), default=-1)
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            if index != last:
                raise
            # A hard kill can cut the final append short; the rest of the file is intact.
            logger.warning("%s:%d: skipping truncated last line (%d chars)", path, index + 1,
                           len(line.rstrip("\n")))
            continue
        name, row = record["table"], record["row"]
        if name not in tables:
            raise ValueError(f"{path}:{index + 1}: unknown table {name!r}")
        groups.setdefault((name, tuple(sorted(row))), []).append(row)
    inserted = skipped = 0
    with session_factory() as session:
        for (name, _keys), rows in groups.items():
            table = tables[name]
            for start in range(0, len(rows), RELOAD_CHUNK_ROWS):
                ok, bad = _reload_rows(session, table, rows[start : start + RELOAD_CHUNK_ROWS])
                inserted += ok
                skipped += bad
        session.commit()
    if skipped:
        logger.error("reload of %s skipped %d bad row(s); inserted %d", path, skipped, inserted)
    return inserted


def _reload_rows(session: Any, table: Table, rows: list[dict[str, Any]]) -> tuple[int, int]:
    """Insert rows in a savepoint; on a non-transient error bisect down to the
    bad rows and skip them. Returns (inserted, skipped)."""
    stmt = insert(table).on_conflict_do_nothing().returning(*table.primary_key.columns)
    try:
        with session.begin_nested():
            return len(session.execute(stmt, rows).all()), 0
    except DBAPIError as exc:
        if _is_transient(exc):
            raise
        if len(rows) == 1:
            logger.error("reload: skipping bad %s row %r", table.name, rows[0], exc_info=exc)
            return 0, 1
    mid = len(rows) // 2
    first = _reload_rows(session, table, rows[:mid])
    second = _reload_rows(session, table, rows[mid:])
    return first[0] + second[0], first[1] + second[1]
