"""Live terminal dashboard for a running collector: plain ANSI, no extra dependencies.

``render`` is a pure function from a ``CollectorSnapshot`` to screen lines (tested without a
terminal). ``TerminalDashboard`` draws it on the terminal's alternate screen about once a second
from the collector's main loop: it only reads counters the collector already keeps in memory
(no database queries). Press ``d`` (Windows console) to hide or show it; while hidden nothing is
drawn and the normal console log comes back. While shown, console log lines are muted (the log
file keeps everything) and the latest warnings/errors appear in the events box instead.
"""

from __future__ import annotations

import collections
import logging
import os
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, TextIO

from research.marketdata.collector import CollectorSnapshot

if False:  # pragma: no cover - typing only
    from research.marketdata.inventory import InventoryView
    from research.marketdata.stablecoins import QuoteInfo
    from research.marketdata.status_file import RemoteExtras
from research.marketdata.stablecoins import is_spot
from research.marketdata.units import PX_SCALE, from_fixed

GREEN, YELLOW, RED, CYAN, BOLD, DIM, RESET = "32", "33", "31", "36", "1", "2", "0"
STALE_S = 300           # a coin with no message for this long is shown as quiet (yellow)
EVENT_LINES = 5
RATE_WINDOW_S = 10.0    # bbo/s is averaged over this window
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


# -- formatting ---------------------------------------------------------------------------------

def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def fmt_price(fixed: int | None) -> str:
    return "-" if fixed is None else f"{from_fixed(fixed, PX_SCALE):.8g}"


def _line(segments: Iterable[Segment], width: int, color: bool) -> str:
    """Join segments, cut to ``width`` visible characters, style each segment if ``color``."""
    out, left = [], width
    for text, style in segments:
        if left <= 0:
            break
        text = text[:left]
        left -= len(text)
        out.append(f"\x1b[{style}m{text}\x1b[0m" if color and style and text else text)
    return "".join(out)


def _rule(title: str, width: int, style: str) -> list[Segment]:
    """pytest-style ``===== title =====`` bar."""
    title = f" {title} "
    side = max(0, width - len(title))
    return [("=" * (side // 2), style), (title, f"{style};{BOLD}"), ("=" * (side - side // 2), style)]


@dataclass(frozen=True)
class Extras:
    """Numbers the dashboard measures itself (not part of the collector snapshot)."""
    bbo_rates: dict[str, float]
    cpu_pct: float | None = None
    rss_mb: float | None = None
    events: tuple[tuple[str, int, str], ...] = ()   # (HH:MM:SS, levelno, message)
    errors: int = 0


@dataclass(frozen=True)
class RemoteFrame:
    """What ``watch`` hands the dashboard instead of a live snapshot: a snapshot rebuilt from the
    collector's status file, with the COLLECTOR's cpu/memory/events (not this process's) and, when
    the file is too old, its age."""
    snap: CollectorSnapshot
    quotes: "QuoteInfo | None"
    extras: "RemoteExtras"
    stale_age_s: float | None = None


def render_message(message: str, *, width: int, height: int, color: bool,
                   glyphs: dict[str, str]) -> list[str]:
    """A frame that is only a message (e.g. ``watch`` before the status file exists)."""
    lines = [_line(_rule(f"hl collector {glyphs['sep']} watch", width, YELLOW), width, color), "",
             _line([(f" {message}", YELLOW)], width, color), ""]
    lines.append(_line([(f" [q] quit", DIM)], width, color))
    return lines[:max(1, height)]


def _usdc_mid(coin: str, mid: float, quotes, by_coin) -> str:
    """``mid`` in USDC: unchanged for USDC-priced coins, times the stablecoin/USDC pair's live mid
    otherwise ("-" until that pair has a book). Display only; stored prices stay raw."""
    pair = quotes.pair_for(coin) if quotes is not None else None
    if pair is None:
        return f"{mid:.8g}"
    p = by_coin.get(pair)
    b = p.bbo if p is not None else None
    if b is None or b.bid_px is None or b.ask_px is None:
        return "-"
    return f"{mid * (b.bid_px + b.ask_px) / 2 / PX_SCALE:.8g}"


def render(snap: CollectorSnapshot, extras: Extras, *, width: int = 100, height: int = 40,
           color: bool = True, glyphs: dict[str, str] = UNICODE_GLYPHS, offset: int = 0,
           quotes: "QuoteInfo | None" = None, stale_age_s: float | None = None,
           remote: bool = False) -> list[str]:
    """Screen lines for one frame. ``remote``: drawn by ``watch`` from a status file (key hints differ);
    ``stale_age_s``: the status file's age when it is too old, shown as a red ``STALE`` title."""
    dot, sep = glyphs["dot"], glyphs["sep"]
    now_s = snap.now_ms / 1000
    elapsed = snap.elapsed_s
    if snap.connected:
        state, state_style = "RUNNING", GREEN
    elif snap.down_since_ms is not None:
        state, state_style = "RECONNECTING", RED
    else:
        state, state_style = "STARTING", YELLOW
    lines: list[list[Segment]] = []
    run = f"run {snap.run_id}" if snap.run_id is not None else "run -"
    if stale_age_s is not None:
        state, state_style = f"STALE {fmt_duration(stale_age_s)}", RED
    lines.append(_rule(f"hl collector {sep} {run} {sep} {state}", width, state_style))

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
    if not w.get("alive", True):
        db = (f"{dot} WRITER DEAD", RED)
    elif w.get("quarantined", 0):
        db = (f"{dot} {w['quarantined']} rows quarantined", RED)
    elif w.get("failed_attempts", 0):
        db = (f"{dot} {w['failed_attempts']} failed writes (retried)", YELLOW)
    else:
        db = (f"{dot} ok", GREEN)
    queued = w.get("queued", 0)
    lines.append([(" database   ", ""), db,
                  (f"   written {written.get('bbo', 0):,} bbo {sep} {written.get('trades', 0):,} trades"
                   f"   queue ", ""), (f"{queued:,}", YELLOW if queued > 10_000 else "")])
    proc = [f"cpu {extras.cpu_pct:.1f}%" if extras.cpu_pct is not None else "cpu -",
            f"mem {extras.rss_mb:.0f} MB" if extras.rss_mb is not None else "mem -"]
    if snap.dropped_unattributed:
        proc.append(f"dropped {snap.dropped_unattributed:,}")
    if snap.malformed:
        proc.append(f"unparseable messages {snap.malformed:,}")
    proc_line = [(" " + "   ".join(proc), DIM)]   # always present: the layout stays fixed
    if snap.disk_free_gb is not None:
        disk_style = RED if snap.disk_free_gb < 5 else YELLOW if snap.disk_free_gb < 20 else DIM
        proc_line.append((f"   disk {snap.disk_free_gb:.0f} GB free", disk_style))
    lines.append(proc_line)
    lines.append([])

    # coin table
    labels = quotes.labels if quotes is not None else {}
    by_coin = {c.coin: c for c in snap.coins}
    name_w = max([len(labels.get(c.coin, c.coin)) for c in snap.coins] + [4])
    convert = bool(quotes is not None and quotes.pair_of)   # some coin is not priced in USDC
    head = (f"   {'coin':<{name_w}}  " + (f"{'stable':<6} " if convert else "")
            + f"{'bid':>12} {'ask':>12} {'spread':>9} {'mid':>13}"
            + (f" {'mid USDC':>13}" if convert else "")
            + f" {'bbo/s':>7} {'bbo':>10} {'trades':>9} {'last':>6}")
    lines.append([(head, BOLD)])
    page = table_rows(height)
    offset = clamp_offset(offset, len(snap.coins), page)
    ordered = ([c for c in snap.coins if not is_spot(c.coin)]       # stablecoin pairs always last
               + [c for c in snap.coins if is_spot(c.coin)])
    shown = ordered[offset: offset + page]
    for c in shown:
        age = None if c.last_msg_ms is None else (snap.now_ms - c.last_msg_ms) / 1000
        if not snap.connected:
            health = RED
        elif age is None or age > STALE_S:
            health = YELLOW
        else:
            health = GREEN
        b = c.bbo
        bid, ask = (b.bid_px, b.ask_px) if b else (None, None)
        if bid is not None and ask is not None and bid + ask > 0:
            mid_fixed = (bid + ask) // 2
            spread = f"{(ask - bid) / ((bid + ask) / 2) * 1e4:.1f}bp"
            mid = fmt_price(mid_fixed)
            usdc = _usdc_mid(c.coin, (bid + ask) / 2 / PX_SCALE, quotes, by_coin)
        else:
            spread, mid, usdc = "-", "-", "-"
        stable = (quotes.stable_of.get(c.coin) if quotes is not None else None) or (
            "USDC" if c.coin in labels else "-")
        rate = extras.bbo_rates.get(c.coin, 0.0)
        last = "-" if age is None else fmt_duration(age)
        lines.append([(f" {dot} ", health), (f"{labels.get(c.coin, c.coin):<{name_w}}  ", ""),
                      (f"{stable:<6} " if convert else "", "" if stable in ("USDC", "-") else CYAN),
                      (f"{fmt_price(bid):>12} {fmt_price(ask):>12} {spread:>9} {mid:>13}"
                       + (f" {usdc:>13}" if convert else ""), ""),
                      (f" {rate:>7.1f} {c.bbo_count:>10,} {c.trade_count:>9,} ", ""),
                      (f"{last:>6}", YELLOW if health == YELLOW else "")])
    if len(shown) < len(snap.coins):
        lines.append([(f"   coins {offset + 1}-{offset + len(shown)} of {len(snap.coins)}", BOLD),
                      (f"   {glyphs['updown']} PgUp PgDn Home End (or j/k) to scroll", DIM)])
    lines.append([])

    # events
    lines.append(_rule("recent warnings and errors", width, CYAN))
    if extras.events:
        for stamp, level, msg in extras.events[-EVENT_LINES:]:
            style = RED if level >= logging.ERROR else YELLOW
            lines.append([(f" {stamp} ", DIM), (logging.getLevelName(level)[:5].ljust(5), style),
                          (f" {msg}", "")])
    else:
        lines.append([(" none", DIM)])

    # summary bar, coloured like pytest's
    if extras.errors or not w.get("alive", True) or w.get("quarantined", 0):
        bar = RED
    elif snap.outages or snap.down_since_ms is not None:
        bar = YELLOW
    else:
        bar = GREEN
    outages = snap.outages + (1 if snap.down_since_ms is not None else 0)
    lines.append(_rule(f"{extras.errors} errors {sep} {outages} outages {sep} {fmt_duration(elapsed)}",
                       width, bar))
    hints = (f" [i] data in the database   [{glyphs['updown']}/PgUp/PgDn] scroll   [q] quit" if remote else
             f" [d] hide dashboard   [i] data in the database   [{glyphs['updown']}/PgUp/PgDn] scroll"
             f"   [Ctrl+C] stop")
    lines.append([(hints, DIM)])
    return [_line(segs, width, color) for segs in lines]


# -- process stats (no psutil) ------------------------------------------------------------------

_rss_reader: Callable[[], float | None] | None = None


def _make_rss_reader() -> Callable[[], float | None]:
    """Build the platform memory reader once (ctypes setup is too costly to repeat per redraw)."""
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
    global _rss_reader
    try:
        if _rss_reader is None:
            _rss_reader = _make_rss_reader()
        return _rss_reader()
    except Exception:  # noqa: BLE001 - a missing number is fine
        return None


def enable_ansi(stream: TextIO) -> bool:
    """Turn on ANSI escape handling for a Windows console (no-op elsewhere); False if impossible."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32")
        handle = kernel32.GetStdHandle(-11 if stream is sys.stdout else -12)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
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
                 quick_edit_guard: bool = True, redraw_interval_s: float = 1.0,
                 inventory: "InventoryView | None" = None, quotes: "QuoteInfo | None" = None) -> None:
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
        self._quick_edit_guard = quick_edit_guard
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
        self._history: collections.deque[tuple[float, dict[str, int]]] = collections.deque()
        self._cpu_last = (time.monotonic(), time.process_time())
        self._cpu_pct: float | None = None

    # ui protocol
    def tick(self, source: "CollectorSnapshot | RemoteFrame | str | Callable[[], CollectorSnapshot | RemoteFrame | str]") -> None:
        """Poll keys; redraw at once after a key, else at most every ``redraw_interval_s``.
        ``source`` may be a zero-argument callable, so the snapshot is only built when drawn. It may
        also give a ``RemoteFrame`` (``watch``: collector-side numbers) or a plain message string."""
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
        frame = source() if callable(source) else source
        if isinstance(frame, str):
            lines = render_message(frame, width=max(40, width - 1), height=height, color=self._color,
                                   glyphs=self._glyphs)
        else:
            lines = self._frame_lines(frame, width, height, page)
        if self._inventory_open:
            self._seen_version = self._inventory.version
            lines = self._inventory.render(width=max(40, width - 1), height=height,
                                           glyphs=self._glyphs, color=self._color, status=lines[:4])
        self._write("\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b[J")

    def _frame_lines(self, frame: "CollectorSnapshot | RemoteFrame", width: int, height: int,
                     page: int) -> list[str]:
        remote = isinstance(frame, RemoteFrame)
        snap = frame.snap if remote else frame
        self._offset = clamp_offset(self._offset, len(snap.coins), page)
        if remote:   # the collector's numbers; rates on the collector's clock (the file ticks slowly)
            extras = Extras(self._rates(snap, snap.now_ms / 1000), frame.extras.cpu_pct,
                            frame.extras.rss_mb, frame.extras.events, frame.extras.errors)
            quotes, stale = frame.quotes, frame.stale_age_s
        else:
            with self._events.lock:   # other threads append under the handler lock
                events = tuple(self._events.events)
            extras = Extras(self._rates(snap), self._cpu(), rss_mb(), events, self._events.errors)
            quotes, stale = self._quotes, None
        return render(snap, extras, width=max(40, width - 1), height=height, color=self._color,
                      glyphs=self._glyphs, offset=self._offset, quotes=quotes, stale_age_s=stale,
                      remote=remote)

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
        self._write("\x1b[?1049h\x1b[?25l\x1b[H\x1b[2J")      # alternate screen, hide cursor

    def _hide(self, announce: bool = True) -> None:
        self._shown = False
        if self._console is not None:   # first: a Ctrl+C during the write below must not leave it muted
            self._console.setLevel(self._console_level)
        self._write("\x1b[?25h\x1b[?1049l")                     # restore screen and cursor
        if announce:
            self._write("dashboard hidden -- press d to show it again\n")

    def _disable_quick_edit(self) -> None:
        """Classic cmd/conhost pauses all console output while text is selected (QuickEdit), which
        would block the collector's main loop on a write; turn it off until close(). Windows
        Terminal does not pause on selection; this is a no-op where it doesn't apply."""
        if os.name != "nt" or not self._quick_edit_guard:
            return
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32")
            handle = kernel32.GetStdHandle(-10)               # stdin: QuickEdit is an input mode
            mode = ctypes.c_uint32()
            if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                return
            quick_edit, extended = 0x0040, 0x0080
            if mode.value & quick_edit and kernel32.SetConsoleMode(
                    handle, (mode.value & ~quick_edit) | extended):
                self._saved_input_mode = (handle, mode.value)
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

    def _rates(self, snap: CollectorSnapshot, now: float | None = None) -> dict[str, float]:
        now = time.monotonic() if now is None else now
        counts = {c.coin: c.bbo_count for c in snap.coins}
        if self._history and now < self._history[-1][0]:
            self._history.clear()                                # clock went back (collector restarted)
        if self._history and now <= self._history[-1][0]:
            self._history[-1] = (self._history[-1][0], counts)   # clock not advancing (a stale status
        else:                                                    # file): replace, never grow unbounded
            self._history.append((now, counts))
        while len(self._history) > 1 and now - self._history[0][0] > RATE_WINDOW_S:
            self._history.popleft()
        then, old = self._history[0]
        span = now - then
        if span <= 0:
            return {}
        return {coin: max(0.0, (n - old.get(coin, 0)) / span) for coin, n in counts.items()}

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


__all__ = ["Extras", "RemoteFrame", "TerminalDashboard", "render_message", "dashboard_supported", "render", "fmt_duration",
           "fmt_price", "rss_mb"]
