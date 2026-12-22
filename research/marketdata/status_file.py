"""Status file: a headless collector's live state, written for ``research.cli watch`` and the status page.

The collector (a scheduled task with no console, reached over SSH) writes one small JSON file every
couple of seconds. ``snapshot_to_json`` / ``parse_status`` are an exact round trip of a
``CollectorSnapshot`` (ints stay ints: prices are 1e8 fixed point) with the ``QuoteInfo`` used for USDC
conversion and the collector's own ``Extras``. No database access, no network.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from research.marketdata.coins import is_spot
from research.marketdata.diskguard import STOP_GB
from research.marketdata.stablecoins import NO_QUOTES, USDC, QuoteInfo
from research.timeutil import now_ms

if TYPE_CHECKING:
    from research.marketdata.dashboard import EventBuffer

logger = logging.getLogger(__name__)

VERSION = 2
DEFAULT_PATH = "logs/status.json"
STALE_AFTER_S = 10.0       # the collector is stale when the file is older than this
REPLACE_ATTEMPTS = 5       # os.replace fails with PermissionError while a Windows reader has the file open
REPLACE_WAIT_S = 0.01
CPU_BUDGET = 0.001         # at most 0.1 % of one core: writes are spaced >= cost / budget apart
MAX_STRETCH_S = 5.0        # ... but never so far apart that `watch` calls the collector stale (10 s)


# -- the collector's live state (what a display shows) ------------------------------------------

@dataclass(frozen=True)
class CoinSnapshot:
    coin: str
    bid_px: int | None           # latest BBO on the current connection (None until one arrives)
    ask_px: int | None
    bbo_count: int               # bbo rows submitted this run (incl. l2Book starting rows)
    trade_count: int             # live trades this run (the trades replayed on each subscribe are stored,
                                 # but not counted here, so they never inflate a coin's trade rate)
    last_msg_ms: int | None      # latest receipt on any channel (subscribe time until the first)


@dataclass(frozen=True)
class CollectorSnapshot:
    """Cheap, lock-free view of a running collector for a live display (values may be a tick stale)."""
    run_id: int | None
    now_ms: int
    started_ms: int | None
    elapsed_s: float             # on the same monotonic clock as the run's deadline
    duration_s: float
    connected: bool
    connected_since_ms: int | None
    down_since_ms: int | None    # set while disconnected after a drop
    reconnects: int
    outages: int                 # completed disconnect -> reconnect gaps
    outage_ms: int               # their total length
    writer: dict[str, Any]
    dropped_unattributed: int
    coins: list[CoinSnapshot]
    malformed: int = 0           # unparseable messages dropped
    ctx_rows: int = 0            # activeAssetCtx rows stored this run (change-only)
    disk_free_gb: float | None = None   # lowest free space over the guarded paths (None: no guard/reading)
    disk_stop_gb: float = STOP_GB       # the disk guard's stop level (the viewers colour disk_free_gb by it)


_SNAPSHOT_KEYS = [f.name for f in fields(CollectorSnapshot) if f.name != "coins"]


# -- the collector's own process numbers and recent warnings (the watcher's would be wrong) ------

@dataclass(frozen=True)
class Extras:
    cpu_pct: float | None = None
    rss_mb: float | None = None
    events: tuple[tuple[str, int, str], ...] = ()   # (HH:MM:SS, levelno, message)
    errors: int = 0


# -- document <-> snapshot ---------------------------------------------------------------------

def quotes_to_json(quotes: QuoteInfo) -> dict[str, Any]:
    # USDC-priced coins are the vast majority and are implied (see parse_status): leave them out.
    return {"stable_of": {c: s for c, s in quotes.stable_of.items() if s != USDC},
            "pair_of": quotes.pair_of, "labels": quotes.labels}


def snapshot_to_json(snap: CollectorSnapshot, quotes: dict[str, Any]) -> dict[str, Any]:
    """The snapshot as a JSON-serialisable document; ``quotes`` is ``quotes_to_json(...)``. A coin is a
    row ``[coin, bid_px, ask_px, bbo_count, trade_count, last_msg_ms]``."""
    return {
        "version": VERSION, **{k: getattr(snap, k) for k in _SNAPSHOT_KEYS},
        "coins": [[c.coin, c.bid_px, c.ask_px, c.bbo_count, c.trade_count, c.last_msg_ms] for c in snap.coins],
        "quotes": quotes,
    }


def parse_status(doc: dict[str, Any]) -> tuple[CollectorSnapshot, QuoteInfo, Extras]:
    """Inverse of ``snapshot_to_json`` plus the collector's process numbers and events. Raises only
    ValueError, for any document that is not a version-2 status document."""
    try:
        if doc["version"] != VERSION:
            raise ValueError(f"status file version {doc['version']!r} is from a different collector version")
        coins = [CoinSnapshot(*row) for row in doc["coins"]]
        # an older collector's file lacks the newer optional keys: their defaults apply
        snap = CollectorSnapshot(**{k: doc[k] for k in _SNAPSHOT_KEYS if k in doc}, coins=coins)
        q = doc["quotes"]
        stable_of, pair_of = dict(q["stable_of"]), dict(q["pair_of"])
        if pair_of:   # the stable column exists only then: a perp that is not listed is USDC-priced
            stable_of = {**{c.coin: USDC for c in coins if not is_spot(c.coin)}, **stable_of}
        proc = doc.get("process") or {}
        extras = Extras(proc.get("cpu_pct"), proc.get("rss_mb"),
                        tuple((str(t), int(level), str(msg)) for t, level, msg in doc.get("events") or ()),
                        int(doc.get("errors") or 0))
        return snap, QuoteInfo(stable_of, pair_of, dict(q["labels"])), extras
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        raise ValueError("not a collector status file") from exc


def status_age_s(doc: dict[str, Any], now_s: float) -> float | None:
    """Seconds since the collector wrote ``doc`` (never negative); None if the write time is missing
    or not a finite number."""
    try:
        age = now_s - float(doc["written_at"]) / 1000
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return max(0.0, age) if math.isfinite(age) else None


# -- writer -------------------------------------------------------------------------------------

class StatusFileWriter:
    """Writes the status file at most every ``every_s`` seconds of the caller's clock.

    ``maybe_write(snapshot_fn, now)`` is cheap to call every loop tick: the snapshot is only built when
    a write is due. Serialising, the temp file and ``os.replace`` run on a daemon thread, so the
    collector's loop never waits on the disk; if a write is still pending the newest document wins.
    The measured cost of a write keeps it within ``CPU_BUDGET`` of one core: when it exceeds
    ``every_s * CPU_BUDGET`` the period stretches to cost / budget, at most ``MAX_STRETCH_S`` (not
    with ``every_s=0``). A failure is logged once per failure streak and never raised: a status file
    must not stop a collection. ``flush()`` waits for pending writes, ``close()`` flushes and stops the
    thread. ``events`` supplies the WARNING+ lines and error count; ``quotes`` never change in a run."""

    def __init__(self, path: str | os.PathLike, every_s: float = 2.0, *,
                 events: EventBuffer | None = None, quotes: QuoteInfo = NO_QUOTES) -> None:
        self.path = Path(path)
        self._tmp = self.path.with_name(self.path.name + ".tmp")
        self.every_s = every_s
        self._events = events
        self._quotes = quotes_to_json(quotes)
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

    def maybe_write(self, snapshot_fn: Callable[[], CollectorSnapshot], now: float) -> bool:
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
            events, errors = self._events.snapshot() if self._events is not None else ((), 0)
            job = (snapshot_fn(), now_ms(), self._cpu_pct, self._rss_mb, events, errors)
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

    def _serialise(self, snap: CollectorSnapshot, written_at: int, cpu_pct: float | None,
                   rss_mb: float | None, events: tuple, errors: int) -> bytes:
        doc = snapshot_to_json(snap, self._quotes)
        doc.update(written_at=written_at, process={"cpu_pct": cpu_pct, "rss_mb": rss_mb},
                   events=events, errors=errors)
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
                time.sleep(REPLACE_WAIT_S)      # a reader has the target open for a moment


# -- reader -------------------------------------------------------------------------------------

def read_status_file(path: str | os.PathLike) -> dict[str, Any] | None:
    """The parsed document, or None if the file is missing, mid-replace or not valid JSON yet."""
    try:
        data = json.loads(Path(path).read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
