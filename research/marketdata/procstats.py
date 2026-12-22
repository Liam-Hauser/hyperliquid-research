"""This process's own numbers for the collector's status line, dashboard and status file (no psutil)."""

from __future__ import annotations

import functools
import os
import sys
import time
from collections.abc import Callable


@functools.cache   # the ctypes setup is too costly to repeat per redraw
def _memory_reader() -> Callable[[], tuple[float, float] | None]:
    """A reader of (resident MB, peak resident MB): the working set and its peak on Windows."""
    if sys.platform == "win32":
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
    unit = 2**20 if sys.platform == "darwin" else 1024   # ru_maxrss: bytes on macOS, KB on Linux
    resident = _macos_resident_mb() if sys.platform == "darwin" else _linux_resident_mb

    def read_unix() -> tuple[float, float]:
        return resident(), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit
    return read_unix


def _linux_resident_mb() -> float:
    if sys.platform == "win32":
        raise OSError("no /proc on Windows")
    with open("/proc/self/statm", encoding="ascii") as fh:
        return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20


def _macos_resident_mb() -> Callable[[], float]:
    """A reader of the resident size from ``proc_pidinfo`` (``getrusage`` only knows the peak)."""
    import ctypes

    class TaskInfo(ctypes.Structure):   # struct proc_taskinfo, <sys/proc_info.h>
        _fields_ = [("virtual_size", ctypes.c_uint64), ("resident_size", ctypes.c_uint64),
                    ("times", ctypes.c_uint64 * 4), ("counters", ctypes.c_int32 * 12)]

    proc_pidinfo = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
    proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    task_info_flavor = 4   # PROC_PIDTASKINFO
    info = TaskInfo()
    size = ctypes.sizeof(info)

    def read() -> float:
        if proc_pidinfo(os.getpid(), task_info_flavor, 0, ctypes.byref(info), size) != size:
            raise OSError(ctypes.get_errno(), "proc_pidinfo failed")
        return info.resident_size / 2**20
    return read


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
