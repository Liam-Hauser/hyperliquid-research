"""The terminal the viewers run in: ANSI support, single key presses, and the input mode they need.

One home for what differs between a Windows console (``msvcrt``, console modes) and a Unix terminal
(``termios``). ``read_key`` does not wait for a key and gives the same names on both: ``up``, ``down``, ``pgup``, ``pgdn``,
``home``, ``end``, ``left``, ``right``, or the character itself."""

from __future__ import annotations

import os
import re
import shutil
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TextIO

_WINDOWS_KEYS = {"H": "up", "P": "down", "I": "pgup", "Q": "pgdn", "G": "home", "O": "end",
                 "K": "left", "M": "right"}
_ESCAPE_KEYS = {"[A": "up", "[B": "down", "[C": "right", "[D": "left", "OA": "up", "OB": "down", "OC": "right",
                "OD": "left", "[5~": "pgup", "[6~": "pgdn", "[H": "home", "[F": "end", "OH": "home", "OF": "end",
                "[1~": "home", "[4~": "end", "[7~": "home", "[8~": "end"}
_ENABLE_VT_OUTPUT = 0x0004
_QUICK_EDIT, _EXTENDED_FLAGS = 0x0040, 0x0080
_STDIN, _STDOUT, _STDERR = -10, -11, -12

# The start of an escape sequence: over a slow link its rest can arrive in a later read. Esc itself looks the same, so
# wait this long before taking it for the key.
_UNFINISHED_ESCAPE = re.compile(r"\x1b(\[[0-9;]*|O)?")
_ESCAPE_WAIT_S = 0.05

_pending = ""   # characters read from a Unix terminal but not yet returned as keys


def _console_mode(kernel32, std_handle: int) -> tuple[int, int] | None:
    """(handle, mode) of a standard console handle; None if it is not a console."""
    import ctypes
    handle = kernel32.GetStdHandle(std_handle)
    mode = ctypes.c_uint32()
    return (handle, mode.value) if kernel32.GetConsoleMode(handle, ctypes.byref(mode)) else None


def terminal_size(fallback: tuple[int, int] = (110, 40)) -> tuple[int, int]:
    columns, lines = shutil.get_terminal_size(fallback)
    return columns, lines


def enable_ansi(stream: TextIO) -> bool:
    """Turn on ANSI escape handling for a Windows console (no-op elsewhere); False if impossible."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32")
        console = _console_mode(kernel32, _STDOUT if stream is sys.stdout else _STDERR)
        return console is not None and bool(kernel32.SetConsoleMode(console[0], console[1] | _ENABLE_VT_OUTPUT))
    except Exception:  # noqa: BLE001
        return False


# -- keys ---------------------------------------------------------------------------------------

def read_key() -> str | None:
    """A pending key press, if any (never waits, but for ``_ESCAPE_WAIT_S`` after an Esc on Unix); None for a key
    without a name here. On Unix the keys arrive one by one only inside ``key_input()``."""
    try:
        import msvcrt
    except ImportError:
        return _unix_key()
    if not msvcrt.kbhit():  # type: ignore[attr-defined, unused-ignore]
        return None
    key = msvcrt.getwch()  # type: ignore[attr-defined, unused-ignore]
    if key in ("\x00", "\xe0"):   # function/arrow keys arrive as a prefix + code (F10 = "\x00" "D")
        return _WINDOWS_KEYS.get(msvcrt.getwch())  # type: ignore[attr-defined, unused-ignore]
    return key


def _unix_key() -> str | None:
    global _pending
    _pending += _read_available()
    if _UNFINISHED_ESCAPE.fullmatch(_pending):
        _pending += _read_available(_ESCAPE_WAIT_S)
    if not _pending:
        return None
    key, _pending = _split_key(_pending)
    return key


def _read_available(wait_s: float = 0) -> str:
    """What arrives on a terminal stdin within ``wait_s``; "" when there is nothing, or stdin is no terminal of ours to read."""
    import select
    try:
        fd = sys.stdin.fileno()
        if not _is_foreground_terminal(fd) or not select.select([fd], [], [], wait_s)[0]:
            return ""
        return os.read(fd, 1024).decode("utf-8", "ignore")
    except (OSError, ValueError, AttributeError):   # closed, replaced or missing stdin
        return ""


def _split_key(text: str) -> tuple[str | None, str]:
    """(the first key in ``text``, the rest). A whole escape sequence is one key, None if it has no name here, so
    that e.g. Delete is not read as Esc plus stray characters; a lone Esc is Esc."""
    if text[0] != "\x1b" or len(text) == 1 or text[1] not in "[O":
        return text[0], text[1:]
    end = 2
    if text[1] == "[":
        while end < len(text) and not "@" <= text[end] <= "~":   # parameters, up to the final byte
            end += 1
    return _ESCAPE_KEYS.get(text[1:end + 1]), text[end + 1:]


# -- input mode ---------------------------------------------------------------------------------

def _is_foreground_terminal(fd: int) -> bool:
    """A background job that reads or reconfigures its terminal is stopped by the kernel: leave it alone."""
    if sys.platform == "win32":
        return False
    return os.isatty(fd) and os.tcgetpgrp(fd) == os.getpgrp()


def _unix_key_mode() -> Callable[[], None] | None:
    if sys.platform == "win32":
        return None
    import termios
    import tty
    fd = sys.stdin.fileno()
    if not _is_foreground_terminal(fd):
        return None
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)   # keys at once and without echo; Ctrl+C still interrupts

    def restore() -> None:
        if _is_foreground_terminal(fd):
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return restore


def _windows_key_mode() -> Callable[[], None] | None:
    """Classic cmd/conhost pauses all console output while text is selected (QuickEdit), which would block the
    collector's main loop on a write: turn it off. Windows Terminal does not pause on selection."""
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined, unused-ignore]
    console = _console_mode(kernel32, _STDIN)   # QuickEdit is an input mode
    if not console or not console[1] & _QUICK_EDIT or not kernel32.SetConsoleMode(
            console[0], (console[1] & ~_QUICK_EDIT) | _EXTENDED_FLAGS):
        return None
    return lambda: kernel32.SetConsoleMode(*console)


@contextmanager
def key_input(stream: TextIO) -> Iterator[None]:
    """Put the terminal's input in the mode a full-screen viewer needs while the block runs, then put it back.
    Does nothing when ``stream`` is not the real terminal output, and never raises: worst case, keys do not work."""
    restore = None
    if stream is sys.stdout:
        try:
            restore = _windows_key_mode() if os.name == "nt" else _unix_key_mode()
        except Exception:  # noqa: BLE001 - a broken terminal must not stop collection
            pass
    try:
        yield
    finally:
        if restore is not None:
            try:
                restore()
            except Exception:  # noqa: BLE001
                pass
