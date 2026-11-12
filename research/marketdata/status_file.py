"""Status file: a headless collector's live state, written for ``research.cli watch`` to draw.

The collector (a scheduled task with no console, reached over SSH) writes one small JSON file
every couple of seconds; ``watch`` reads it and shows the same dashboard as an interactive run.

* ``snapshot_to_json`` / ``snapshot_from_json``: exact round trip of a ``CollectorSnapshot`` (ints stay
  ints: prices are 1e8 fixed point) together with the ``QuoteInfo`` used for USDC conversion.
* ``StatusFileWriter``: throttled, atomic (temp file + ``os.replace``), never raises into the collector.
* ``read_status_file``: tolerant reader (a missing or unreadable file is just ``None``: poll again).

No database access, no network.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from research.marketdata.collector import CoinSnapshot, CollectorSnapshot
from research.marketdata.parsers import BboRecord
from research.marketdata.stablecoins import QuoteInfo

logger = logging.getLogger(__name__)

VERSION = 1
DEFAULT_PATH = "logs/status.json"
STALE_AFTER_S = 10.0       # watch calls the collector stale when the file is older than this
REPLACE_ATTEMPTS = 5       # os.replace fails with PermissionError while a Windows reader has the file open
REPLACE_WAIT_S = 0.01
CPU_BUDGET = 0.001         # at most 0.1 % of one core: writes are spaced >= cost / budget apart
MAX_STRETCH_S = 5.0        # ... but never so far apart that `watch` calls the collector stale (10 s)
_BBO_FIELDS = ("coin", "server_time", "bid_px", "bid_sz", "bid_n", "ask_px", "ask_sz", "ask_n")


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


# -- snapshot <-> JSON --------------------------------------------------------------------------

def _bbo_to_json(coin: str, b: BboRecord | None) -> list | None:
    # A list in field order (not a dict), and the coin name only where it differs from the
    # enclosing coin entry: 300 coins stay small and cheap to serialise and write.
    if b is None:
        return None
    return [None if b.coin == coin else b.coin, *[getattr(b, f) for f in _BBO_FIELDS[1:]]]


def _bbo_from_json(coin: str, row: list | None) -> BboRecord | None:
    return None if row is None else BboRecord(coin if row[0] is None else row[0], *row[1:])


def snapshot_to_json(snap: CollectorSnapshot, quotes: QuoteInfo | None) -> dict[str, Any]:
    """Every snapshot field, JSON-serialisable (ints stay ints); ``quotes`` may be None."""
    return {
        "version": VERSION,
        "run_id": snap.run_id, "now_ms": snap.now_ms, "started_ms": snap.started_ms,
        "elapsed_s": snap.elapsed_s, "duration_s": snap.duration_s,
        "channels": list(snap.channels),
        # null: the same coins, in the same order, as "coins" (the usual case; saves 300 names)
        "coins_requested": (None if list(snap.coins_requested) == [c.coin for c in snap.coins]
                            else list(snap.coins_requested)),
        "connected": snap.connected, "connected_since_ms": snap.connected_since_ms,
        "down_since_ms": snap.down_since_ms, "reconnects": snap.reconnects,
        "outages": snap.outages, "outage_ms": snap.outage_ms, "writer": snap.writer,
        "dropped_unattributed": snap.dropped_unattributed, "malformed": snap.malformed,
        "disk_free_gb": snap.disk_free_gb,
        "coins": [[c.coin, _bbo_to_json(c.coin, c.bbo), c.bbo_count, c.trade_count, c.last_msg_ms]
                  for c in snap.coins],
        "quotes": None if quotes is None else {
            "stable_of": quotes.stable_of, "pair_of": quotes.pair_of, "labels": quotes.labels},
    }


def snapshot_from_json(d: dict[str, Any]) -> tuple[CollectorSnapshot, QuoteInfo | None]:
    """Inverse of ``snapshot_to_json``. Raises ValueError/KeyError/TypeError on a malformed document."""
    if d.get("version") != VERSION:
        raise ValueError(f"unsupported status file version {d.get('version')!r}")
    coins = [CoinSnapshot(coin, _bbo_from_json(coin, bbo), bbo_count, trade_count, last)
             for coin, bbo, bbo_count, trade_count, last in d["coins"]]
    snap = CollectorSnapshot(
        run_id=d["run_id"], now_ms=d["now_ms"], started_ms=d["started_ms"],
        elapsed_s=d["elapsed_s"], duration_s=d["duration_s"], channels=list(d["channels"]),
        coins_requested=([c.coin for c in coins] if d["coins_requested"] is None
                         else list(d["coins_requested"])), connected=d["connected"],
        connected_since_ms=d["connected_since_ms"], down_since_ms=d["down_since_ms"],
        reconnects=d["reconnects"], outages=d["outages"], outage_ms=d["outage_ms"],
        writer=d["writer"], dropped_unattributed=d["dropped_unattributed"], coins=coins,
        malformed=d["malformed"], disk_free_gb=d["disk_free_gb"])
    q = d.get("quotes")
    quotes = None if q is None else QuoteInfo(dict(q["stable_of"]), dict(q["pair_of"]), dict(q["labels"]))
    return snap, quotes


# -- the collector's own process numbers and recent warnings (the watcher's would be wrong) ------

@dataclass(frozen=True)
class RemoteExtras:
    cpu_pct: float | None = None
    rss_mb: float | None = None
    events: tuple[tuple[str, int, str], ...] = ()   # (HH:MM:SS, levelno, message)
    errors: int = 0


def extras_from_json(d: dict[str, Any]) -> RemoteExtras:
    proc = d.get("process") or {}
    events = tuple((str(s), int(level), str(msg)) for s, level, msg in d.get("events") or ())
    return RemoteExtras(proc.get("cpu_pct"), proc.get("rss_mb"), events, int(d.get("errors") or 0))


# -- writer -------------------------------------------------------------------------------------

class StatusFileWriter:
    """Writes the status file at most every ``every_s`` seconds of the caller's clock.

    ``maybe_write(snapshot_fn, quotes, now)`` is cheap to call every loop tick: the snapshot is only
    built (``snapshot_fn()``) when a write is due, and only the in-memory document is built on the
    caller's thread (~0.4 ms for 300 coins). Serialising, the temp file and ``os.replace`` (~2 ms on
    Windows, longer if a reader holds the file or the disk stalls) run on a daemon thread, so the
    collector's loop never waits on the disk; if a write is still pending the newest document wins.
    The measured cost of a write (build + serialise + disk, wall clock) keeps it within ``CPU_BUDGET``
    of one core: when that cost exceeds ``every_s * CPU_BUDGET`` (about 300 coins on Windows) the
    period stretches to cost / budget, at most ``MAX_STRETCH_S``. Not applied with ``every_s=0``.
    A failure is logged once per failure streak and never raised: a status file must not stop a
    collection. ``flush()`` waits for pending writes, ``close()`` flushes and stops the thread.
    ``events`` is an optional ``dashboard.EventBuffer`` whose WARNING+ lines and error count go
    into the file."""

    def __init__(self, path: str | os.PathLike, every_s: float = 2.0, *, events: Any = None,
                 wall_ms: Callable[[], int] = _wall_ms,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.path = Path(path)
        self._tmp = self.path.with_name(self.path.name + ".tmp")
        self.every_s = every_s
        self._events = events
        self._wall_ms = wall_ms
        self._sleep = sleep
        self._next = float("-inf")
        self._cost_s = 0.0                        # last write: main-thread part + writer-thread part
        self._main_s = 0.0
        self._failing = False
        self._cpu_pct: float | None = None
        self._rss_mb: float | None = None
        self.writes = 0                           # files written (not documents offered)
        self._cv = threading.Condition()
        self._pending: tuple | None = None
        self._busy = False
        self._closed = False
        self._thread: threading.Thread | None = None

    def set_process(self, cpu_pct: float | None, rss_mb: float | None) -> None:
        """The collector process's cpu % and memory, as last measured by its status tick."""
        self._cpu_pct, self._rss_mb = cpu_pct, rss_mb

    def maybe_write(self, snapshot_fn: Callable[[], CollectorSnapshot], quotes: QuoteInfo | None,
                    now: float) -> bool:
        """Hand the file writer a fresh document if one is due (``now`` in seconds, monotonic).
        True if a document was handed over."""
        if now < self._next or self._closed:
            return False
        period = self.every_s
        if period > 0:
            period = max(period, min(MAX_STRETCH_S, self._cost_s / CPU_BUDGET))
        self._next = now + period           # also after a failure: no retry storm
        t0 = time.perf_counter()
        try:
            # Only what must be captured now: the snapshot (immutable once built), the clock, the
            # mutable event list. The JSON document itself is built on the writer thread.
            job = (snapshot_fn(), quotes, self._wall_ms(), (self._cpu_pct, self._rss_mb))
            if self._events is not None:
                with self._events.lock:     # other threads append under the handler lock
                    job += (list(self._events.events), self._events.errors)
        except Exception as exc:  # noqa: BLE001 - never raise into the collector loop
            self._failed(exc)
            return False
        self._main_s = time.perf_counter() - t0
        with self._cv:
            self._pending = job
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="status-file", daemon=True)
                self._thread.start()
            self._cv.notify_all()
        return True

    def flush(self, timeout: float = 10.0) -> bool:
        """Wait until every handed-over document has been written (or failed). False on timeout."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while self._pending is not None or self._busy:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(left)
        return True

    def close(self, timeout: float = 10.0) -> None:
        """Write what is pending, then stop the thread (later ``maybe_write`` calls do nothing)."""
        self.flush(timeout)
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    # -- file writer thread ---------------------------------------------------------------------

    def _run(self) -> None:
        while True:
            with self._cv:
                while self._pending is None and not self._closed:
                    self._cv.wait()
                if self._pending is None:
                    return
                job, self._pending, self._busy = self._pending, None, True
            t0 = time.perf_counter()
            try:
                self._atomic_write(self._serialise(*job))
                self._cost_s = self._main_s + (time.perf_counter() - t0)
                self._failing = False
                self.writes += 1
            except Exception as exc:  # noqa: BLE001 - never kill the thread; a status file is optional
                self._failed(exc)
            finally:
                with self._cv:
                    self._busy = False
                    self._cv.notify_all()

    @staticmethod
    def _serialise(snap: CollectorSnapshot, quotes: QuoteInfo | None, written_at: int,
                   process: tuple, events: list | None = None, errors: int = 0) -> bytes:
        doc = snapshot_to_json(snap, quotes)
        doc["written_at"] = written_at
        doc["process"] = {"cpu_pct": process[0], "rss_mb": process[1]}
        if events is not None:
            doc["events"] = [list(e) for e in events]
            doc["errors"] = errors
        return json.dumps(doc, separators=(",", ":"), check_circular=False).encode("utf-8")

    def _failed(self, exc: BaseException) -> None:
        if not self._failing:
            self._failing = True
            logger.warning("status file %s not written (%s: %s); will keep trying quietly",
                           self.path, type(exc).__name__, exc)

    def _write_tmp(self, payload: bytes) -> None:
        fd = os.open(self._tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o666)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)

    def _atomic_write(self, payload: bytes) -> None:
        try:
            self._write_tmp(payload)
        except FileNotFoundError:               # first write: the directory does not exist yet
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._write_tmp(payload)
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(self._tmp, self.path)
                return
            except PermissionError:
                if attempt == REPLACE_ATTEMPTS - 1:
                    raise
                self._sleep(REPLACE_WAIT_S)     # a reader has the target open for a moment


# -- reader -------------------------------------------------------------------------------------

def read_status_file(path: str | os.PathLike) -> dict[str, Any] | None:
    """The parsed document, or None if the file is missing, mid-replace or not valid JSON yet."""
    try:
        data = json.loads(Path(path).read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


__all__ = ["DEFAULT_PATH", "RemoteExtras", "STALE_AFTER_S", "StatusFileWriter", "extras_from_json",
           "read_status_file", "snapshot_from_json", "snapshot_to_json"]
