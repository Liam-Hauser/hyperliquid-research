"""This process's own numbers for the collector's status line, dashboard and status file (no psutil)."""

from __future__ import annotations

import functools
import os
import time
from collections.abc import Callable


@functools.cache   # the ctypes setup is too costly to repeat per redraw
def _memory_reader() -> Callable[[], tuple[float, float] | None]:
    """A reader of (resident MB, peak resident MB): the working set and its peak on Windows."""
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

        def read() -> tuple[float, float] | None:
            if not psapi.GetProcessMemoryInfo(handle, ref, counters.cb):
                return None
            return counters.WorkingSetSize / 2**20, counters.PeakWorkingSetSize / 2**20
        return read
    import resource
    import sys
    unit = 2**20 if sys.platform == "darwin" else 1024   # ru_maxrss: bytes on macOS, KB on Linux

    def read_unix() -> tuple[float, float]:
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit   # peak only
        return peak, peak
    return read_unix


def _read_memory(position: int) -> float | None:
    try:
        reading = _memory_reader()()
    except Exception:  # noqa: BLE001 - a missing number is fine
        return None
    return None if reading is None else reading[position]


def rss_mb() -> float | None:
    """Resident memory of this process in MB, or None if it can't be read cheaply."""
    return _read_memory(0)


def peak_rss_mb() -> float | None:
    """The peak resident memory of this process so far in MB (peak working set on Windows), or None."""
    return _read_memory(1)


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
