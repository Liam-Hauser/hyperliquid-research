"""This process's own numbers for the collector's status line, dashboard and status file (no psutil)."""

from __future__ import annotations

import functools
import os
import time
from collections.abc import Callable


@functools.cache   # the ctypes setup is too costly to repeat per redraw
def _rss_reader() -> Callable[[], float | None]:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                    "PagefileUsage", "PeakPagefileUsage")]

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi")
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters),
                                               wintypes.DWORD]
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        handle = kernel32.GetCurrentProcess()
        ref = ctypes.byref(counters)

        def read() -> float | None:
            return counters.WorkingSetSize / 2**20 if psapi.GetProcessMemoryInfo(handle, ref, counters.cb) else None
        return read
    import resource

    def read_unix() -> float | None:
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024   # Linux reports KB (peak)
    return read_unix


def rss_mb() -> float | None:
    """Resident memory of this process in MB, or None if it can't be read cheaply."""
    try:
        return _rss_reader()()
    except Exception:  # noqa: BLE001 - a missing number is fine
        return None


class CpuMeter:
    """This process's CPU % since the previous reading, refreshed once ``min_window_s`` has passed (the
    Windows process clock ticks in 15.6 ms steps, so a display averages over seconds); ``None`` until then."""

    def __init__(self, min_window_s: float = 0.0) -> None:
        self._min_window_s = min_window_s
        self._last = (time.monotonic(), time.process_time())
        self._pct: float | None = None

    def percent(self) -> float | None:
        wall, cpu = time.monotonic(), time.process_time()
        last_wall, last_cpu = self._last
        if wall - last_wall >= self._min_window_s:
            self._pct = 100.0 * (cpu - last_cpu) / max(wall - last_wall, 1e-9)
            self._last = (wall, cpu)
        return self._pct
