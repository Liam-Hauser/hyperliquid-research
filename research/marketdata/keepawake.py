"""Ask Windows not to sleep on idle while a collection runs.

``keep_awake()`` holds ``ES_SYSTEM_REQUIRED`` (via ``SetThreadExecutionState``) for the calling thread
until the block ends. It prevents *idle* sleep only: closing the lid or pressing the sleep button still
suspends the machine (the collector's sleep-gap warning then names the missing window). A failing call
logs one WARNING and never stops collection; elsewhere than Windows it does nothing."""

from __future__ import annotations

import ctypes
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_state(flags: int) -> bool:
    try:
        if not ctypes.windll.kernel32.SetThreadExecutionState(flags):   # failure is a 0 return, not a raise
            raise OSError("SetThreadExecutionState returned 0")
    except Exception as exc:  # noqa: BLE001 - a convenience: never a reason not to collect
        logger.warning("could not change the Windows sleep request (%r); the machine may sleep mid-run", exc)
        return False
    return True


@contextmanager
def keep_awake() -> Iterator[None]:
    held = sys.platform == "win32" and _set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    try:
        yield
    finally:
        if held:
            _set_state(ES_CONTINUOUS)
