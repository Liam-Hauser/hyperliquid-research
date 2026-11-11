"""Background batched database writer for the market-data collector.

Single responsibility: accept rows from the websocket thread without ever
blocking it, and insert them into Postgres in batches on a dedicated thread.
A failed batch is retried (same rows, last retry delay repeating forever) so
nothing is ever dropped; duplicate keys are silently ignored.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from sqlalchemy import Table
from sqlalchemy.dialects.postgresql import insert

logger = logging.getLogger(__name__)

_STOP = object()
_QUEUE_WARN_INTERVAL_S = 60.0


class BatchWriter:
    def __init__(
        self,
        session_factory: Callable[[], Any],
        *,
        max_batch_rows: int = 5000,
        max_batch_age_s: float = 0.5,
        retry_delays_s: tuple[float, ...] = (1, 2, 5, 10, 30),
        warn_queue_rows: int = 200_000,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not retry_delays_s:
            raise ValueError("retry_delays_s must not be empty")
        self._session_factory = session_factory
        self._max_batch_rows = max_batch_rows
        self._max_batch_age_s = max_batch_age_s
        self._retry_delays_s = retry_delays_s
        self._warn_queue_rows = warn_queue_rows
        self._sleep = sleep

        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._written: Counter[str] = Counter()
        self._failed_attempts = 0
        self._in_flight = 0  # rows taken off the queue but not yet committed
        self._last_warn = float("-inf")

    def submit(self, table: Table, row: dict[str, Any]) -> None:
        """Thread-safe and non-blocking (the queue is unbounded)."""
        self._queue.put((table, row))

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("BatchWriter already started")
        self._thread = threading.Thread(
            target=self._run, name="marketdata-batch-writer", daemon=True
        )
        self._thread.start()

    def stop(self, timeout_s: float = 60) -> None:
        """Flush every row submitted before this call, then join the thread."""
        if self._thread is None:
            return
        self._queue.put(_STOP)
        self._thread.join(timeout_s)
        if self._thread.is_alive():
            raise TimeoutError(
                f"BatchWriter did not drain within {timeout_s}s "
                f"({self.stats()['queued']} rows still unwritten)"
            )

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "queued": self._queue.qsize() + self._in_flight,
                "written": dict(self._written),
                "failed_attempts": self._failed_attempts,
            }

    # -- writer thread ---------------------------------------------------

    def _run(self) -> None:
        pending: list[tuple[Table, dict[str, Any]]] = []
        first_at = 0.0
        while True:
            if pending:
                timeout = max(0.0, first_at + self._max_batch_age_s - time.monotonic())
            else:
                timeout = self._max_batch_age_s  # idle: block, don't spin
            try:
                item = self._queue.get(timeout=timeout)
            except queue.Empty:
                item = None

            if item is _STOP:
                self._drain(pending)
                return
            if item is not None:
                if not pending:
                    first_at = time.monotonic()
                pending.append(item)
                self._set_in_flight(len(pending))
            self._maybe_warn()

            if pending and (
                len(pending) >= self._max_batch_rows
                or time.monotonic() - first_at >= self._max_batch_age_s
            ):
                self._flush(pending)
                pending = []
                self._set_in_flight(0)

    def _drain(self, pending: list[tuple[Table, dict[str, Any]]]) -> None:
        """Final flush: everything still queued, in max_batch_rows chunks."""
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is not _STOP:
                pending.append(item)
        self._set_in_flight(len(pending))
        for start in range(0, len(pending), self._max_batch_rows):
            self._flush(pending[start : start + self._max_batch_rows])
        self._set_in_flight(0)

    def _flush(self, batch: list[tuple[Table, dict[str, Any]]]) -> None:
        """Write one batch in a single transaction; retry it until it commits."""
        # Group by (table, key set) so every executemany has uniform keys.
        groups: dict[tuple[Table, tuple[str, ...]], list[dict[str, Any]]] = {}
        for table, row in batch:
            groups.setdefault((table, tuple(sorted(row))), []).append(row)

        attempt = 0
        while True:
            session = None
            try:
                session = self._session_factory()
                for (table, _keys), rows in groups.items():
                    session.execute(insert(table).on_conflict_do_nothing(), rows)
                session.commit()
            except Exception:
                with self._lock:
                    self._failed_attempts += 1
                delay = self._retry_delays_s[min(attempt, len(self._retry_delays_s) - 1)]
                attempt += 1
                logger.exception(
                    "batch write of %d rows failed (attempt %d); retrying in %ss",
                    len(batch),
                    attempt,
                    delay,
                )
                if session is not None:
                    try:
                        session.rollback()
                    except Exception:
                        logger.exception("rollback failed")
                self._close(session)
                self._sleep(delay)
                continue
            self._close(session)
            break

        with self._lock:
            for (table, _keys), rows in groups.items():
                self._written[table.name] += len(rows)

    @staticmethod
    def _close(session: Any) -> None:
        if session is None:
            return
        try:
            session.close()
        except Exception:
            logger.exception("session close failed")

    def _set_in_flight(self, n: int) -> None:
        with self._lock:
            self._in_flight = n

    def _maybe_warn(self) -> None:
        queued = self._queue.qsize()
        now = time.monotonic()
        if queued > self._warn_queue_rows and now - self._last_warn >= _QUEUE_WARN_INTERVAL_S:
            self._last_warn = now
            logger.warning("writer queue backlog: %d rows waiting", queued)
