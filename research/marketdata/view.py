"""One view model behind the terminal dashboard and the HTML status page.

Both renderers show the same numbers: this module decides the text and a colour *level*
(``"g"`` ok, ``"y"`` warning, ``"r"`` bad, ``"c"`` highlight, ``""`` plain) and the two renderers only
map a level to ANSI codes or CSS classes.
"""

from __future__ import annotations

import collections
import logging
import threading
from dataclasses import dataclass

from research.marketdata.coins import is_spot
from research.marketdata.diskguard import STOP_GB, warn_level_gb
from research.marketdata.stablecoins import USDC, StableMap
from research.marketdata.status_file import STALE_AFTER_S, CoinSnapshot, CollectorSnapshot, Extras
from research.marketdata.units import PX_SCALE, from_fixed
from research.marketdata.writer import WriterStats

RATE_WINDOW_S = 10.0        # bbo/s is averaged over this window
STALE_S = 300               # a coin with no message for this long is shown as quiet (yellow)
QUEUE_WARN_ROWS = 10_000
EVENT_LINES = 5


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


# -- bbo/s (the snapshot holds counters, not rates) -----------------------------------------------

class RateTracker:
    """bbo/s per coin over at least the last ``RATE_WINDOW_S`` seconds of the COLLECTOR's clock
    (``snap.now_ms``), built from the snapshots seen so far. The baseline is the newest point at or
    beyond the window, so a page that refreshes every ``RATE_WINDOW_S`` still has one; the first snapshot
    has none and gets ``{}``. Bounded: a stale file that is read again and again replaces its own
    newest point instead of adding one."""

    def __init__(self) -> None:
        self._history: collections.deque[tuple[float, dict[str, int]]] = collections.deque()
        self._run_id: int | None = None
        self._lock = threading.Lock()   # the page serves from several threads

    def update(self, snap: CollectorSnapshot) -> dict[str, float]:
        now = snap.now_ms / 1000
        counts = {c.coin: c.bbo_count for c in snap.coins}
        with self._lock:
            h = self._history
            if h and (now < h[-1][0] or snap.run_id != self._run_id
                      or any(n < h[-1][1].get(coin, 0) for coin, n in counts.items())):
                h.clear()          # the collector restarted: its counters start again, so show "-" not 0
            self._run_id = snap.run_id
            if h and now <= h[-1][0]:
                h[-1] = (h[-1][0], counts)
            else:
                h.append((now, counts))
            # Keep the newest point that is at least RATE_WINDOW_S old (the baseline), drop older ones.
            while len(h) > 1 and now - h[1][0] >= RATE_WINDOW_S:
                h.popleft()
            then, old = h[0]
        span = now - then
        if span <= 0:
            return {}
        # a coin that was not in the baseline has no rate yet ("-"), not a spike from zero
        return {coin: max(0.0, (n - old[coin]) / span) for coin, n in counts.items() if coin in old}


# -- states ----------------------------------------------------------------------------------------

def collector_state(snap: CollectorSnapshot, stale_age_s: float | None) -> tuple[str, str]:
    """(label, level) of the collector. ``stale_age_s``: seconds since its status was written, None if
    unknown (shown as STALE too)."""
    if stale_age_s is None:
        return "STALE", "r"
    if stale_age_s > STALE_AFTER_S:
        return f"STALE {fmt_duration(stale_age_s)}", "r"
    if snap.connected:
        return "RUNNING", "g"
    if snap.down_since_ms is not None:
        return "RECONNECTING", "r"
    return "STARTING", "y"


def db_state(writer: WriterStats) -> tuple[str, str]:
    """(text, level) of the batch writer from its stats."""
    if not writer.alive:
        return "WRITER DEAD", "r"
    if writer.quarantined:
        return f"{writer.quarantined:,} rows quarantined", "r"
    if writer.failed_attempts:
        return f"{writer.failed_attempts:,} failed writes (retried)", "y"
    return "ok", "g"


def disk_level(gb: float | None, stop_gb: float = STOP_GB) -> str:
    if gb is None:
        return ""
    return "r" if gb < stop_gb else "y" if gb < warn_level_gb(stop_gb) else "g"


def queue_level(queued: int) -> str:
    return "y" if queued > QUEUE_WARN_ROWS else ""


def outage_count(snap: CollectorSnapshot) -> int:
    """Finished outages plus the one in progress."""
    return snap.outages + (snap.down_since_ms is not None)


def recent_events(extras: Extras) -> list[tuple[str, str, str, str]]:
    """The last ``EVENT_LINES`` as (time, 5-letter level name, level, message)."""
    return [(stamp, logging.getLevelName(levelno)[:5], "r" if levelno >= logging.ERROR else "y", msg)
            for stamp, levelno, msg in extras.events[-EVENT_LINES:]]


# -- the coin table --------------------------------------------------------------------------------

@dataclass(slots=True)
class CoinRow:
    """One table row, every cell preformatted. ``level`` is the coin's health, ``stable_level`` is
    ``"c"`` for a coin priced in a stablecoin other than USDC. ``usdc`` is "" unless a coin is."""
    label: str
    level: str
    stable: str
    stable_level: str
    bid: str
    ask: str
    spread_bp: str
    mid: str
    usdc: str
    rate: str
    bbo: str
    trades: str
    last: str


def _usdc_mid(coin: str, mid: float, quotes: StableMap, books: dict[str, CoinSnapshot]) -> str:
    """``mid`` in USDC: unchanged for USDC-priced coins, times the stablecoin/USDC pair's live mid
    otherwise ("-" until that pair has a book, or when the coin's stablecoin is unknown). Display only; stored
    prices stay raw."""
    if quotes.stable_of(coin) == USDC:
        return f"{mid:.8g}"
    p = books.get(quotes.pair_for(coin) or "")
    if p is None or p.bid_px is None or p.ask_px is None:
        return "-"
    return f"{mid * (p.bid_px + p.ask_px) / 2 / PX_SCALE:.8g}"


def coin_rows(snap: CollectorSnapshot, quotes: StableMap, rates: dict[str, float],
              start: int = 0, stop: int | None = None) -> list[CoinRow]:
    """Rows ``start:stop`` of the table, stablecoin pairs last; only those rows are built."""
    perps: list[CoinSnapshot] = []
    spots: list[CoinSnapshot] = []
    for c in snap.coins:
        (spots if is_spot(c.coin) else perps).append(c)
    convert = bool(quotes.pair_of)   # some coin is not priced in USDC: the table has a mid-USDC column
    pairs = set(quotes.pair_of.values())
    books = {c.coin: c for c in spots if c.coin in pairs} if convert else {}
    rows = []
    for c in (perps + spots)[start:stop]:
        age = None if c.last_msg_ms is None else (snap.now_ms - c.last_msg_ms) / 1000
        level = "r" if not snap.connected else "y" if age is None or age > STALE_S else "g"
        bid, ask = c.bid_px, c.ask_px
        if bid is not None and ask is not None and bid + ask > 0:
            spread = f"{(ask - bid) / ((bid + ask) / 2) * 1e4:.1f}"
            mid = fmt_price((bid + ask) // 2)
            usdc = _usdc_mid(c.coin, (bid + ask) / 2 / PX_SCALE, quotes, books) if convert else ""
        else:
            spread = mid = "-"
            usdc = "-" if convert else ""
        stable = quotes.stable_of(c.coin)
        rows.append(CoinRow(
            quotes.label(c.coin), level, stable, "" if stable in ("USDC", "?") else "c",
            fmt_price(bid), fmt_price(ask), spread, mid, usdc,
            f"{rates[c.coin]:.1f}" if c.coin in rates else "-", f"{c.bbo_count:,}", f"{c.trade_count:,}",
            "-" if age is None else fmt_duration(age)))
    return rows
