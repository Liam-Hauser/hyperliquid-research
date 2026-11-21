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
WARN_GB = 20.0   # warn below this much free space ...
STOP_GB = 5.0    # ... stop the run cleanly below this


def default_free_gb(path: Path) -> float | None:
    """Free space in GB on the volume holding ``path``; None if it can't be read."""
    try:
        return shutil.disk_usage(path).free / _GB
    except OSError:
        return None


class DiskGuard:
    """``check()`` returns "ok", "warn" (below ``WARN_GB``) or "stop" (below ``STOP_GB``)."""

    def __init__(self, paths: list[Path]) -> None:
        self._paths = list(paths)
        self._warned = False
        self.lowest_gb: float | None = None   # minimum over the readable paths at the last check

    def check(self) -> str:
        readings = [(free, path) for path in self._paths if (free := default_free_gb(path)) is not None]
        if not readings:
            self.lowest_gb = None
            return "ok"
        free, path = min(readings)
        self.lowest_gb = free
        if free < STOP_GB:
            logger.error("low disk space: %.1f GB free on %s (stop threshold %g GB); stopping the run "
                         "cleanly before the disk fills", free, path, STOP_GB)
            self._warned = True
            return "stop"
        if free < WARN_GB:
            if not self._warned:
                logger.warning("low disk space: %.1f GB free on %s (warn threshold %g GB, the run stops "
                               "below %g GB)", free, path, WARN_GB, STOP_GB)
                self._warned = True
            return "warn"
        if self._warned:
            logger.info("disk space recovered: %.1f GB free on %s", free, path)
            self._warned = False
        return "ok"
