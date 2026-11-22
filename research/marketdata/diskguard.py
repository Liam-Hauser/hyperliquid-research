"""Free-disk-space guard for unattended runs: warn early, ask for a clean stop before the disk fills.

A full disk can corrupt Postgres, so the collector checks this on its status tick. Checking is one
`shutil.disk_usage` per guarded path; a path that cannot be measured is ignored (the collector also
wraps the whole check, so a broken guard never stops collection by itself)."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

_GB = 1024 ** 3
WARN_GB = 20.0   # warn below this much free space (never below four times the stop level) ...
STOP_GB = 5.0    # ... stop the run cleanly below this (default; `collect --min-free-gb` sets it)


def warn_level_gb(stop_gb: float) -> float:
    """Free GB below which to warn: ``WARN_GB``, but never under four times the stop level."""
    return max(WARN_GB, 4 * stop_gb)


def default_free_gb(path: Path) -> float | None:
    """Free space in GB on the volume holding ``path``; None if it can't be read."""
    try:
        return shutil.disk_usage(path).free / _GB
    except OSError:
        return None


class DiskGuard:
    """``check()`` returns "ok", "warn" (below ``warn_gb``) or "stop" (below ``stop_gb``)."""

    def __init__(self, paths: list[Path], stop_gb: float = STOP_GB) -> None:
        self._paths = list(paths)
        self.stop_gb = stop_gb
        self.warn_gb = warn_level_gb(stop_gb)
        self._warned = False
        self.lowest_gb: float | None = None   # minimum over the readable paths at the last check

    def check(self) -> str:
        readings = [(free, path) for path in self._paths if (free := default_free_gb(path)) is not None]
        if not readings:
            self.lowest_gb = None
            return "ok"
        free, path = min(readings)
        self.lowest_gb = free
        if free < self.stop_gb:
            logger.error("low disk space: %.1f GB free on %s (stop threshold %g GB); stopping the run "
                         "cleanly before the disk fills", free, path, self.stop_gb)
            self._warned = True
            return "stop"
        if free < self.warn_gb:
            if not self._warned:
                logger.warning("low disk space: %.1f GB free on %s (warn threshold %g GB, the run stops "
                               "below %g GB)", free, path, self.warn_gb, self.stop_gb)
                self._warned = True
            return "warn"
        if self._warned:
            logger.info("disk space recovered: %.1f GB free on %s", free, path)
            self._warned = False
        return "ok"
