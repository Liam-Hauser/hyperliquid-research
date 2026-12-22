"""Ask the machine not to sleep on idle while a collection runs.

``keep_awake()`` holds the request until the block ends: ``SetThreadExecutionState`` on Windows (for the calling
thread), a ``caffeinate`` child process on macOS (it also ends by itself when this process dies). It prevents *idle*
sleep only: closing the lid or pressing the sleep button still suspends the machine (the collector's sleep-gap
warning then names the missing window). A failure logs one WARNING and never stops collection; on other systems it
does nothing."""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
CAFFEINATE = "/usr/bin/caffeinate"


def _set_state(flags: int) -> None:
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined, unused-ignore]
    if not kernel32.SetThreadExecutionState(flags):   # failure is a 0 return, not a raise
        raise OSError("SetThreadExecutionState returned 0")


def _request_windows() -> Callable[[], None]:
    _set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    return lambda: _set_state(ES_CONTINUOUS)


def _request_macos() -> Callable[[], None]:
    # own session: a Ctrl+C in the terminal reaches the collector only, which then still shuts down awake
    child = subprocess.Popen([CAFFEINATE, "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    def release() -> None:
        child.terminate()
        child.wait(timeout=5)
    return release


_REQUESTS = {"win32": _request_windows, "darwin": _request_macos}


@contextmanager
def keep_awake() -> Iterator[None]:
    release = _attempt(_REQUESTS.get(sys.platform))
    try:
        yield
    finally:
        _attempt(release)


def _attempt(step: Callable | None):
    if step is None:
        return None
    try:
        return step()
    except Exception as exc:  # noqa: BLE001 - a convenience: never a reason not to collect
        logger.warning("could not change the sleep request (%r); the machine may sleep mid-run", exc)
        return None
