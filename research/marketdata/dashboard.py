"""Live terminal dashboard for a running collector: plain ANSI, no extra dependencies.

``render`` is a pure function from a ``CollectorSnapshot`` to screen lines; the numbers and colour
levels come from ``view.py`` (shared with the status page). ``TerminalDashboard`` draws it on the
terminal's alternate screen about once a second from the collector's main loop, from counters the
collector already keeps in memory. ``d`` hides or shows it (the console log comes back while hidden;
while shown, warnings and errors appear in the events box instead).
"""

from __future__ import annotations

import collections
import functools
import logging
import os
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Iterable, TextIO

from research.marketdata.collector import CollectorSnapshot
from research.marketdata.stablecoins import NO_QUOTES, QuoteInfo
from research.marketdata.status_file import Extras
from research.marketdata.view import (
    EVENT_LINES, RateTracker, coin_rows, collector_state, db_state, disk_level, fmt_duration,
    outage_count, queue_level, recent_events,
)

if TYPE_CHECKING:
    from research.marketdata.inventory import InventoryView

GREEN, YELLOW, RED, CYAN, BOLD, DIM = "32", "33", "31", "36", "1", "2"
STYLE = {"g": GREEN, "y": YELLOW, "r": RED, "c": CYAN, "": ""}   # view.py level -> ANSI codes
CPU_WINDOW_S = 5.0      # Windows' process clock ticks in 15.6 ms steps: average over seconds

Segment = tuple[str, str]   # (text, ANSI style codes; "" = plain)

# Box/status characters, with a plain-ASCII set for terminals whose encoding lacks them.
UNICODE_GLYPHS = {"dot": "●", "full": "█", "empty": "░", "sep": "·", "more": "…", "updown": "↑↓",
                  "leftright": "←→", "half": "▒", "gap": "░"}
ASCII_GLYPHS = {"dot": "*", "full": "#", "empty": "-", "sep": "|", "more": "...", "updown": "up/down",
                "leftright": "left/right", "half": "+", "gap": "."}

HEADER_ROWS = 7        # title, progress, websocket, database, process, blank, table head
FOOTER_ROWS = 5 + 5    # position line, blank, events rule, EVENT_LINES events, summary, key hints


def table_rows(height: int) -> int:
    """How many coin rows fit on a terminal ``height`` rows tall (at least 1)."""
    return max(1, height - HEADER_ROWS - FOOTER_ROWS)


def clamp_offset(offset: int, n_coins: int, page: int) -> int:
    return max(0, min(offset, n_coins - page)) if n_coins > page else 0


def glyphs_for(stream: TextIO) -> dict[str, str]:
    """Unicode glyphs if the stream's encoding can write them, else ASCII."""
    try:
        "".join(UNICODE_GLYPHS.values()).encode(getattr(stream, "encoding", None) or "ascii")
        return UNICODE_GLYPHS
    except (UnicodeEncodeError, LookupError):
        return ASCII_GLYPHS


# -- the screen ---------------------------------------------------------------------------------

ENTER_SCREEN = "\x1b[?1049h\x1b[?25l\x1b[H\x1b[2J"   # alternate screen, hide cursor, clear
LEAVE_SCREEN = "\x1b[?25h\x1b[?1049l"                 # restore cursor and screen


def paint(lines: list[str]) -> str:
    """Home the cursor, draw ``lines`` over the old frame, clear what is left of it."""
    return "\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b[J"


def fit_line(segments: Iterable[Segment], width: int, color: bool) -> str:
    """Join segments, cut to ``width`` visible characters, style each segment if ``color``."""
    out, left = [], width
    for text, style in segments:
        if left <= 0:
            break
        text = text[:left]
        left -= len(text)
        out.append(f"\x1b[{style}m{text}\x1b[0m" if color and style and text else text)
    return "".join(out)


def rule(title: str, width: int, style: str) -> list[Segment]:
    """pytest-style ``===== title =====`` bar."""
    title = f" {title} "
    side = max(0, width - len(title))
    return [("=" * (side // 2), style), (title, f"{style};{BOLD}"), ("=" * (side - side // 2), style)]


@dataclass(frozen=True)
class RemoteFrame:
    """What ``watch`` hands the dashboard instead of a live snapshot: a snapshot rebuilt from the
    collector's status file, with the COLLECTOR's cpu/memory/events (not this process's) and the
    file's age (None: its write time is unknown)."""
    snap: CollectorSnapshot
    quotes: QuoteInfo
    extras: Extras
    age_s: float | None


def render_message(message: str, *, width: int, height: int, color: bool,
                   glyphs: dict[str, str]) -> list[str]:
    """A frame that is only a message (e.g. ``watch`` before the status file exists)."""
    lines = [fit_line(rule(f"hl collector {glyphs['sep']} watch", width, YELLOW), width, color), "",
             fit_line([(f" {message}", YELLOW)], width, color), ""]
    lines.append(fit_line([(f" [q] quit", DIM)], width, color))
    return lines[:max(1, height)]


def render(snap: CollectorSnapshot, extras: Extras, *, width: int = 100, height: int = 40,
           color: bool = True, glyphs: dict[str, str] = UNICODE_GLYPHS, offset: int = 0,
           quotes: QuoteInfo = NO_QUOTES, rates: dict[str, float] | None = None,
           remote: bool = False, age_s: float | None = None) -> list[str]:
    """Screen lines for one frame. ``rates``: bbo/s per coin. ``remote``: drawn by ``watch`` from a
    status file (key hints differ), whose age is ``age_s`` (None: unknown); when that is over
    ``STALE_AFTER_S`` the title is a red ``STALE``."""
    dot, sep = glyphs["dot"], glyphs["sep"]
    now_s = snap.now_ms / 1000
    elapsed = snap.elapsed_s
    state, state_level = collector_state(snap, age_s if remote else 0.0)
    lines: list[list[Segment]] = []
    run = f"run {snap.run_id}" if snap.run_id is not None else "run -"
    lines.append(rule(f"hl collector {sep} {run} {sep} {state}", width, STYLE[state_level]))

    # progress
    frac = min(1.0, elapsed / snap.duration_s) if snap.duration_s > 0 else 0.0
    bar_w = 24
    filled = int(round(frac * bar_w))
    started = (datetime.fromtimestamp(snap.started_ms / 1000, timezone.utc).strftime("%H:%M UTC")
               if snap.started_ms else "-")
    lines.append([(f" started {started}   elapsed {fmt_duration(elapsed)} / "
                   f"{fmt_duration(snap.duration_s)}  ", ""),
                  (glyphs["full"] * filled, GREEN), (glyphs["empty"] * (bar_w - filled), DIM), (f" {frac * 100:3.0f}%", BOLD)])

    # websocket
    if snap.connected:
        up = fmt_duration(now_s - snap.connected_since_ms / 1000) if snap.connected_since_ms else "-"
        ws = [(" websocket  ", ""), (f"{dot} connected", GREEN), (f" {up}", "")]
    elif snap.down_since_ms is not None:
        ws = [(" websocket  ", ""), (f"{dot} DOWN", RED),
              (f" for {fmt_duration(now_s - snap.down_since_ms / 1000)}", RED)]
    else:
        ws = [(" websocket  ", ""), (f"{dot} connecting", YELLOW)]
    ws.append((f"   reconnects {snap.reconnects}   ", ""))
    outage_style = YELLOW if snap.outages else ""
    ws.append((f"outages {snap.outages} (total {fmt_duration(snap.outage_ms / 1000)})", outage_style))
    lines.append(ws)

    # database
    w = snap.writer
    written = w.get("written", {})
    db_text, db_level = db_state(w)
    queued = w.get("queued", 0)
    lines.append([(" database   ", ""), (f"{dot} {db_text}", STYLE[db_level]),
                  (f"   written {written.get('bbo', 0):,} bbo {sep} {written.get('trades', 0):,} trades"
                   f"   queue ", ""), (f"{queued:,}", STYLE[queue_level(queued)])])
    proc = [f"cpu {extras.cpu_pct:.1f}%" if extras.cpu_pct is not None else "cpu -",
            f"mem {extras.rss_mb:.0f} MB" if extras.rss_mb is not None else "mem -"]
    if snap.dropped_unattributed:
        proc.append(f"dropped {snap.dropped_unattributed:,}")
    if snap.malformed:
        proc.append(f"unparseable messages {snap.malformed:,}")
    proc_line = [(" " + "   ".join(proc), DIM)]   # always present: the layout stays fixed
    if snap.disk_free_gb is not None:
        disk_style = {"r": RED, "y": YELLOW}.get(disk_level(snap.disk_free_gb, snap.disk_stop_gb), DIM)
        proc_line.append((f"   disk {snap.disk_free_gb:.0f} GB free", disk_style))
    lines.append(proc_line)
    lines.append([])

    # coin table
    convert = bool(quotes.pair_of)   # some coin is not priced in USDC
    name_w = max([len(quotes.label(c.coin)) for c in snap.coins] + [4])
    head = (f"   {'coin':<{name_w}}  " + (f"{'stable':<6} " if convert else "")
            + f"{'bid':>12} {'ask':>12} {'spread bp':>9} {'mid':>13}"
            + (f" {'mid USDC':>13}" if convert else "")
            + f" {'bbo/s':>7} {'bbo':>10} {'trades':>9} {'last':>6}")
    lines.append([(head, BOLD)])
    page = table_rows(height)
    offset = clamp_offset(offset, len(snap.coins), page)
    shown = coin_rows(snap, quotes, rates or {}, offset, offset + page)
    for r in shown:
        lines.append([(f" {dot} ", STYLE[r.level]), (f"{r.label:<{name_w}}  ", ""),
                      (f"{r.stable:<6} " if convert else "", STYLE[r.stable_level]),
                      (f"{r.bid:>12} {r.ask:>12} {r.spread_bp:>9} {r.mid:>13}"
                       + (f" {r.usdc:>13}" if convert else ""), ""),
                      (f" {r.rate:>7} {r.bbo:>10} {r.trades:>9} ", ""),
                      (f"{r.last:>6}", YELLOW if r.level == "y" else "")])
    if len(shown) < len(snap.coins):
        lines.append([(f"   coins {offset + 1}-{offset + len(shown)} of {len(snap.coins)}", BOLD),
                      (f"   {glyphs['updown']} PgUp PgDn Home End (or j/k) to scroll", DIM)])
    lines.append([])

    # events
    lines.append(rule("recent warnings and errors", width, CYAN))
    if extras.events:
        for stamp, name, level, msg in recent_events(extras):
            lines.append([(f" {stamp} ", DIM), (name.ljust(5), STYLE[level]), (f" {msg}", "")])
    else:
        lines.append([(" none", DIM)])

    # summary bar, coloured like pytest's
    bar = "r" if extras.errors or db_level == "r" else "y" if outage_count(snap) else "g"
    lines.append(rule(f"{extras.errors} errors {sep} {outage_count(snap)} outages {sep} {fmt_duration(elapsed)}",
                       width, STYLE[bar]))
    hints = (f" [i] data in the database   [{glyphs['updown']}/PgUp/PgDn] scroll   [q] quit" if remote else
             f" [d] hide dashboard   [i] data in the database   [{glyphs['updown']}/PgUp/PgDn] scroll"
             f"   [Ctrl+C] stop")
    lines.append([(hints, DIM)])
    return [fit_line(segs, width, color) for segs in lines]


# -- process stats (no psutil) ------------------------------------------------------------------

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


def _console_mode(kernel32, std_handle: int) -> tuple[int, int] | None:
    """(handle, mode) of a standard console handle (-10 stdin, -11 stdout, -12 stderr); None if it
    is not a console."""
    import ctypes
    handle = kernel32.GetStdHandle(std_handle)
    mode = ctypes.c_uint32()
    return (handle, mode.value) if kernel32.GetConsoleMode(handle, ctypes.byref(mode)) else None


def enable_ansi(stream: TextIO) -> bool:
    """Turn on ANSI escape handling for a Windows console (no-op elsewhere); False if impossible."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32")
        console = _console_mode(kernel32, -11 if stream is sys.stdout else -12)
        return console is not None and bool(kernel32.SetConsoleMode(console[0], console[1] | 0x0004))
    except Exception:  # noqa: BLE001
        return False


_SPECIAL_KEYS = {"H": "up", "P": "down", "I": "pgup", "Q": "pgdn", "G": "home", "O": "end",
                 "K": "left", "M": "right"}
_SCROLL_KEYS = {"up": -1, "k": -1, "down": 1, "j": 1}


def windows_key() -> str | None:
    """A pending key press from the Windows console, if any (never blocks)."""
    try:
        import msvcrt
    except ImportError:
        return None
    if not msvcrt.kbhit():
        return None
    key = msvcrt.getwch()
    if key in ("\x00", "\xe0"):   # function/arrow keys arrive as a prefix + code (F10 = "\x00" "D")
        return _SPECIAL_KEYS.get(msvcrt.getwch())
    return key


# -- events from the log ------------------------------------------------------------------------

_CONTROL_TO_SPACE = {i: " " for i in [*range(32), 127]}


class EventBuffer(logging.Handler):
    """Keeps the last few WARNING+ records for the events box and counts ERROR+ records.
    Routine staleness lines (stale:/resumed:) are left out: the coin table shows those."""

    SKIP_PREFIXES = ("stale:", "resumed:")

    def __init__(self, maxlen: int = EVENT_LINES) -> None:
        super().__init__(level=logging.WARNING)
        self.events: collections.deque[tuple[str, int, str]] = collections.deque(maxlen=maxlen)
        self.errors = 0

    def snapshot(self) -> tuple[tuple[tuple[str, int, str], ...], int]:
        with self.lock:   # other threads append under the handler lock
            return tuple(self.events), self.errors

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            msg = str(record.msg)
        if record.levelno >= logging.ERROR:
            self.errors += 1
        if msg.startswith(self.SKIP_PREFIXES):
            return
        stamp = time.strftime("%H:%M:%S", time.gmtime(record.created))
        first = msg.split("\n", 1)[0]
        # No raw control characters (exchange-supplied text could carry ESC or CR) on the screen.
        self.events.append((stamp, record.levelno, first.translate(_CONTROL_TO_SPACE)))


# -- the terminal driver ------------------------------------------------------------------------

class TerminalDashboard:
    """``ui`` for MarketDataCollector: ``tick(snapshot)`` once a second, ``close()`` at the end.

    ``console`` is the console log handler; it is muted while the dashboard is shown and
    restored when hidden or closed. ``key_source`` returns a pending key or None."""

    def __init__(self, console: logging.Handler | None = None, *, stream: TextIO | None = None,
                 key_source: Callable[[], str | None] = windows_key, color: bool = True,
                 visible: bool = True, size: Callable[[], tuple[int, int]] | None = None,
                 redraw_interval_s: float = 1.0,
                 inventory: InventoryView | None = None, quotes: QuoteInfo = NO_QUOTES) -> None:
        self._console = console
        self._console_level = console.level if console is not None else logging.NOTSET
        self._stream = stream or sys.stdout
        self._keys = key_source
        self._color = color
        self._want_visible = visible
        self._shown = False
        self._started = False
        self._closed = False
        self._glyphs = glyphs_for(self._stream)
        self._redraw_interval_s = redraw_interval_s
        self._last_draw = float("-inf")
        self._offset = 0
        self._inventory = inventory      # opened with "i"; loads only while open
        self._quotes = quotes
        self._inventory_open = False
        self._seen_version = -1
        self._saved_input_mode: tuple[int, int] | None = None
        self._size = size or (lambda: tuple(shutil.get_terminal_size((110, 40))))
        self._events = EventBuffer()
        self._rates = RateTracker()
        self._cpu_last = (time.monotonic(), time.process_time())
        self._cpu_pct: float | None = None

    # ui protocol
    def tick(self, source: Callable[[], CollectorSnapshot | RemoteFrame | str]) -> None:
        """Poll keys; redraw at once after a key, else at most every ``redraw_interval_s``.
        ``source`` is only called when drawing. It gives a snapshot, a ``RemoteFrame`` (``watch``:
        the collector's own numbers) or a plain message string."""
        if self._closed:
            return
        if not self._started:
            self._started = True
            logging.getLogger().addHandler(self._events)
            self._disable_quick_edit()
            if self._want_visible:
                self._show()
        width, height = self._size()
        page = table_rows(height)
        changed = False
        while (key := self._keys()) is not None:
            if key.lower() == "d":
                if self._shown and self._inventory_open:   # hiding also stops the overview
                    self._inventory_open = False
                    self._inventory.close()
                self._hide() if self._shown else self._show()
            elif key.lower() == "i" and self._inventory is not None and self._shown:
                self._inventory_open = not self._inventory_open
                self._inventory.open() if self._inventory_open else self._inventory.close()
            elif self._inventory_open and self._inventory.key(key, max(1, height - 10)):
                pass
            elif key in _SCROLL_KEYS:
                self._offset += _SCROLL_KEYS[key]
            elif key in ("pgup", "pgdn"):
                self._offset += page if key == "pgdn" else -page
            elif key == "home":
                self._offset = 0
            elif key == "end":
                self._offset = 1 << 30
            else:
                continue
            changed = True
        now = time.monotonic()
        if self._inventory_open and self._inventory.version != self._seen_version:
            changed = True                      # new data arrived from the loader
        if not self._shown or (not changed and now - self._last_draw < self._redraw_interval_s):
            return
        self._last_draw = now
        frame = source()
        if isinstance(frame, str):
            lines = render_message(frame, width=max(40, width - 1), height=height, color=self._color,
                                   glyphs=self._glyphs)
        else:
            lines = self._frame_lines(frame, width, height, page)
        if self._inventory_open:
            self._seen_version = self._inventory.version
            lines = self._inventory.render(width=max(40, width - 1), height=height,
                                           glyphs=self._glyphs, color=self._color, status=lines[:4])
        self._write(paint(lines))

    def _frame_lines(self, frame: CollectorSnapshot | RemoteFrame, width: int, height: int,
                     page: int) -> list[str]:
        remote = isinstance(frame, RemoteFrame)
        snap = frame.snap if remote else frame
        self._offset = clamp_offset(self._offset, len(snap.coins), page)
        if remote:   # the collector's numbers
            extras, quotes, age_s = frame.extras, frame.quotes, frame.age_s
        else:
            extras, quotes, age_s = Extras(self._cpu(), rss_mb(), *self._events.snapshot()), self._quotes, None
        return render(snap, extras, width=max(40, width - 1), height=height, color=self._color,
                      glyphs=self._glyphs, offset=self._offset, quotes=quotes, rates=self._rates.update(snap),
                      remote=remote, age_s=age_s)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._inventory_open:
            self._inventory.close()
        try:
            if self._shown:
                self._hide(announce=False)
        finally:
            logging.getLogger().removeHandler(self._events)
            self._restore_quick_edit()

    # internals
    def _show(self) -> None:
        self._shown = True
        if self._console is not None:
            self._console.setLevel(logging.CRITICAL + 1)
        self._write(ENTER_SCREEN)

    def _hide(self, announce: bool = True) -> None:
        self._shown = False
        if self._console is not None:   # first: a Ctrl+C during the write below must not leave it muted
            self._console.setLevel(self._console_level)
        self._write(LEAVE_SCREEN)
        if announce:
            self._write("dashboard hidden -- press d to show it again\n")

    def _disable_quick_edit(self) -> None:
        """Classic cmd/conhost pauses all console output while text is selected (QuickEdit), which
        would block the collector's main loop on a write; turn it off until close(). Windows
        Terminal does not pause on selection; this is a no-op where it does not apply (and for a
        stream that is not the real console)."""
        if os.name != "nt" or self._stream is not sys.stdout:
            return
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32")
            console = _console_mode(kernel32, -10)            # stdin: QuickEdit is an input mode
            quick_edit, extended = 0x0040, 0x0080
            if console and console[1] & quick_edit and kernel32.SetConsoleMode(
                    console[0], (console[1] & ~quick_edit) | extended):
                self._saved_input_mode = console
        except Exception:  # noqa: BLE001
            pass

    def _restore_quick_edit(self) -> None:
        saved, self._saved_input_mode = self._saved_input_mode, None
        if saved is None:
            return
        try:
            import ctypes
            ctypes.WinDLL("kernel32").SetConsoleMode(saved[0], saved[1])
        except Exception:  # noqa: BLE001
            pass

    def _write(self, text: str) -> None:
        try:
            self._stream.write(text)
            self._stream.flush()
        except Exception:  # noqa: BLE001 - a broken terminal must not stop collection
            pass

    def _cpu(self) -> float | None:
        wall, cpu = time.monotonic(), time.process_time()
        last_wall, last_cpu = self._cpu_last
        if wall - last_wall >= CPU_WINDOW_S:
            self._cpu_pct = 100 * (cpu - last_cpu) / (wall - last_wall)
            self._cpu_last = (wall, cpu)
        return self._cpu_pct


def dashboard_supported(stream: TextIO) -> bool:
    """Only draw on an interactive terminal that understands ANSI codes."""
    try:
        return stream.isatty() and enable_ansi(stream)
    except Exception:  # noqa: BLE001
        return False
