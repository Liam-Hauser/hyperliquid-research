"""Free-disk-space guard for unattended runs: warn early, ask for a clean stop before the disk fills.

A full disk can corrupt Postgres, so the collector checks this on its status tick. Checking is one
`shutil.disk_usage` per guarded path; any failure to measure a path just ignores that path (a broken
guard must never stop collection by itself)."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

_GB = 1024 ** 3
WARN_GB = 20.0   # warn below this much free space ...
STOP_GB = 5.0    # ... stop the run cleanly below this


def default_free_gb(path: Path) -> float | None:
    """Free space in GB on the volume holding ``path``; None if it can't be read."""
    try:
        return shutil.disk_usage(path).free / _GB
    except OSError:
        return None


class DiskGuard:
    """``check()`` returns "ok", "warn" (below ``warn_gb``) or "stop" (below ``stop_gb``)."""

    def __init__(self, paths: list[Path], warn_gb: float = WARN_GB, stop_gb: float = STOP_GB,
                 free_gb: Callable[[Path], float | None] = default_free_gb) -> None:
        self._paths = list(paths)
        self._warn_gb = warn_gb
        self._stop_gb = stop_gb
        self._free_gb = free_gb
        self._warned = False
        self.lowest_gb: float | None = None   # minimum over the readable paths at the last check

    def check(self) -> str:
        lowest: tuple[float, Path] | None = None
        for path in self._paths:
            try:
                free = self._free_gb(path)
            except Exception:  # noqa: BLE001 - an unreadable path is ignored, never fatal
                free = None
            if free is not None and (lowest is None or free < lowest[0]):
                lowest = (free, path)
        if lowest is None:
            self.lowest_gb = None
            return "ok"
        free, path = lowest
        self.lowest_gb = free
        if free < self._stop_gb:
            logger.error("low disk space: %.1f GB free on %s (stop threshold %g GB); stopping the run "
                         "cleanly before the disk fills", free, path, self._stop_gb)
            self._warned = True
            return "stop"
        if free < self._warn_gb:
            if not self._warned:
                logger.warning("low disk space: %.1f GB free on %s (warn threshold %g GB, the run stops "
                               "below %g GB)", free, path, self._warn_gb, self._stop_gb)
                self._warned = True
            return "warn"
        if self._warned:
            logger.info("disk space recovered: %.1f GB free on %s", free, path)
            self._warned = False
        return "ok"
