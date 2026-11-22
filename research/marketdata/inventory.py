"""What is already in the market-data database: per coin, how much and when.

``load_inventory`` reads coverage from the bookkeeping tables by the rule of ``coverage.py`` (one row per
subscription, plus a last-stored-row lookup for each run that never closed),
the stablecoin each coin is priced in (Hyperliquid API, once), and exact bbo/trade row counts
(a GROUP BY over the big tables: seconds on a large database). ``render_inventory`` draws a table
plus a timeline per coin that scrolls sideways. ``InventoryView`` loads on a background thread only
when opened, so it costs nothing while closed. The dashboard opens it with ``i``;
``python -m research.cli inventory`` runs it on its own.
"""

from __future__ import annotations

import functools
import itertools
import logging
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import func, select, text

from research import db
from research.data.hl_market_client import default_client
from research.marketdata.coins import is_spot
from research.marketdata.coverage import merge_intervals, scope_range, subscription_intervals
from research.marketdata.dashboard import (
    ASCII_GLYPHS, BOLD, CYAN, DIM, ENTER_SCREEN, GREEN, LEAVE_SCREEN, RED, YELLOW, fit_line, paint, rule,
)
from research.marketdata.schema import Asset, Bbo, Trade
from research.marketdata.stablecoins import StableMap, load_stablecoins

logger = logging.getLogger(__name__)

HOUR_MS = 3_600_000
FULL_COVER = 0.9       # an hour at least this covered is drawn as collected


@dataclass(frozen=True)
class CoinInventory:
    coin: str
    asset_type: str
    stablecoin: str | None
    intervals: tuple[tuple[int, int], ...]   # merged collection intervals (any channel), ms
    bbo_rows: int | None = None              # None until counted
    trade_rows: int | None = None
    first_ms: int | None = None              # earliest stored row (or coverage start before counting)
    last_ms: int | None = None
    label: str | None = None                 # display name, e.g. "USDH/USDC" for spot "@230"

    @property
    def covered_ms(self) -> int:
        return sum(end - start for start, end in self.intervals)

    @property
    def gaps(self) -> int:
        return max(0, len(self.intervals) - 1)


@dataclass(frozen=True)
class Inventory:
    coins: tuple[CoinInventory, ...]
    loaded_ms: int
    counted: bool = False
    error: str | None = None


# -- loading --------------------------------------------------------------------------------------

def _coverage_by_coin(session, now_ms: int) -> dict[str, tuple[str, tuple[tuple[int, int], ...]]]:
    """coin -> (asset_type, merged intervals over both channels), by the one coverage rule of
    ``coverage.py`` (a run that crashed ends at its last stored row, a live one at ``now_ms``)."""
    spans = subscription_intervals(session, scope_range(session, 0, now_ms, now_ms), None, now_ms, None)
    raw: dict[int, list[tuple[int, int]]] = {}
    for (coin_id, _channel), intervals in spans.items():
        raw.setdefault(coin_id, []).extend(intervals)
    assets = {i: (name, kind) for i, name, kind in session.execute(
        select(Asset.id, Asset.name, Asset.asset_type).where(Asset.id.in_(list(raw) or [-1])))}
    merged: dict[str, list[tuple[int, int]]] = {}
    types: dict[str, str] = {}
    for coin_id, intervals in raw.items():
        name, kind = assets[coin_id]
        merged.setdefault(name, []).extend(intervals)
        types[name] = kind
    return {name: (types[name], tuple(merge_intervals(iv))) for name, iv in merged.items()}


COUNT_TIMEOUT_S = 120


def load_counts(session, register_cancel: Callable[[Callable[[], None]], None] | None = None
                ) -> dict[str, dict[str, tuple[int, int, int]]]:
    """table -> coin -> (rows, min server_time, max server_time). Scans bbo and trades, gently:
    one Postgres worker (no parallel scan competing with the collector's inserts), a timeout, and
    ``register_cancel`` receives a function that cancels the running query (used on close)."""
    session.execute(text(f"SET LOCAL statement_timeout = '{COUNT_TIMEOUT_S}s'"))
    session.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
    if register_cancel is not None:
        try:
            register_cancel(session.connection().connection.dbapi_connection.cancel)
        except AttributeError:
            pass
    out: dict[str, dict[str, tuple[int, int, int]]] = {}
    for table in (Bbo, Trade):
        rows = session.execute(
            select(Asset.name, func.count(), func.min(table.server_time), func.max(table.server_time))
            .join(Asset, Asset.id == table.coin_id)
            .group_by(Asset.name)
        ).all()
        out[table.__tablename__] = {name: (n, lo, hi) for name, n, lo, hi in rows}
    return out


def build_inventory(coverage, counts, stables: StableMap | None, now_ms: int) -> Inventory:
    """``stables`` None: the stablecoin lookup has not succeeded (perps show no stablecoin)."""
    coins = []
    bbo_counts, trade_counts = counts.get("bbo", {}), counts.get("trades", {})
    for name in sorted(set(coverage) | set(bbo_counts) | set(trade_counts), key=lambda n: (is_spot(n), n.lower())):
        kind, intervals = coverage.get(name, ("?", ()))      # pairs sort last
        bbo, trades = bbo_counts.get(name), trade_counts.get(name)
        lows = [x[1] for x in (bbo, trades) if x] or [i[0] for i in intervals[:1]]
        highs = [x[2] for x in (bbo, trades) if x] or [i[1] for i in intervals[-1:]]
        spot = is_spot(name)
        coins.append(CoinInventory(
            coin=name, asset_type=kind, label=stables.label(name) if spot and stables else None,
            stablecoin=stables.stable_of(name) if stables else "USDC" if spot else None,
            intervals=intervals,
            bbo_rows=(bbo[0] if bbo else 0) if counts else None,
            trade_rows=(trades[0] if trades else 0) if counts else None,
            first_ms=min(lows) if lows else None, last_ms=max(highs) if highs else None))
    return Inventory(tuple(coins), now_ms, counted=bool(counts))


def load_inventory(session_factory, client, *, now_ms: Callable[[], int] | None = None,
                   on_partial: Callable[[Inventory], None] | None = None,
                   stablecoins: StableMap | None = None,
                   register_cancel: Callable[[Callable[[], None]], None] | None = None,
                   ) -> tuple[Inventory, StableMap | None]:
    """Coverage first (reported through ``on_partial``), then stablecoins and exact counts.
    The returned stablecoins are None if there is no client or the API lookup failed (so the caller
    retries later)."""
    clock = now_ms or (lambda: int(time.time() * 1000))
    with session_factory() as session:
        coverage = _coverage_by_coin(session, clock())
    if on_partial is not None:
        on_partial(build_inventory(coverage, {}, stablecoins, clock()))
    fetched = stablecoins
    if fetched is None and client is not None:
        try:
            fetched = load_stablecoins(client)
        except Exception:  # noqa: BLE001 - the overview still works without it
            logger.warning("could not load stablecoins from the API", exc_info=True)
    with session_factory() as session:
        counts = load_counts(session, register_cancel)
    return build_inventory(coverage, counts, fetched, clock()), fetched


def make_loader(url: str | None, connect_args: dict | None = None
                ) -> Callable[..., tuple[Inventory, StableMap | None]]:
    """``load_inventory`` for the database at ``url`` (``connect_args`` go to the engine), with its
    engine and API client built on the first call (nothing connects while the overview is closed).
    ``url`` None or empty (variable unset): every call raises, and the overview shows the message."""
    @functools.cache
    def connections():
        return db.session_factory(url, connect_args=connect_args or {}), default_client()

    def load(**kw) -> tuple[Inventory, StableMap | None]:
        if not url:
            raise RuntimeError(f"{db.MARKET_DB_ENV} is not set: no database overview here")
        return load_inventory(*connections(), **kw)
    return load


# -- rendering ------------------------------------------------------------------------------------

def _fmt_rows(n: int | None, more: str) -> str:
    if n is None:
        return more
    if n >= 10_000_000:
        return f"{n / 1e6:.0f}M"
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 10_000:
        return f"{n / 1e3:.0f}k"
    return f"{n:,}"


def _fmt_time(ms: int | None) -> str:
    return "-" if ms is None else datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%m-%d %H:%M")


def _fmt_hours(ms: int) -> str:
    hours = ms / HOUR_MS
    return f"{hours:.1f}h" if hours < 100 else f"{hours:.0f}h"


# Timeline zoom levels: one character covers this many ms ("+" zooms in, "-" out).
ZOOMS = ((60_000, "1m"), (300_000, "5m"), (900_000, "15m"), (HOUR_MS, "1h"), (24 * HOUR_MS, "1d"))
_LABEL_EVERY_MS = (HOUR_MS, 3 * HOUR_MS, 6 * HOUR_MS, 12 * HOUR_MS, 24 * HOUR_MS, 7 * 24 * HOUR_MS,
                   30 * 24 * HOUR_MS)


def bucket_cells(intervals, first: int, n: int, bucket_ms: int) -> list[float]:
    """Covered fraction of each bucket [first + k, +1) (bucket units since the epoch)."""
    cells = [0.0] * n
    for start, end in intervals:
        b = max(start // bucket_ms, first)
        while b * bucket_ms < end and b < first + n:
            lo, hi = max(start, b * bucket_ms), min(end, (b + 1) * bucket_ms)
            if hi > lo:
                cells[b - first] += (hi - lo) / bucket_ms
            b += 1
    return cells


def _left_header(coins) -> str:
    name_w = max([len(c.label or c.coin) for c in coins] + [4])
    return (f" {'coin':<{name_w}} {'type':<6} {'stable':<6} {'bbo':>7} {'trades':>7} "
            f"{'first (UTC)':<11} {'last (UTC)':<11} {'covered':>7} {'gaps':>4} ")


def auto_zoom(inv: Inventory, width: int) -> int:
    """Index into ZOOMS of the finest level at which all the data fits on screen (else the coarsest)."""
    tl_width = max(10, width - len(_left_header(inv.coins)) - 1)
    starts = [c.intervals[0][0] for c in inv.coins if c.intervals]
    span = inv.loaded_ms - min(starts) if starts else 0
    for i, (bucket, _) in enumerate(ZOOMS):
        if span // bucket + 2 <= tl_width:
            return i
    return len(ZOOMS) - 1


def _timeline_header(first: int, x: int, shown: int, bucket_ms: int) -> str:
    """Time labels ("|14:00", or "|11-12" at midnight / when zoomed out), at least 7 cells apart."""
    every = next((e for e in _LABEL_EVERY_MS if e >= bucket_ms and e // bucket_ms >= 7),
                 _LABEL_EVERY_MS[-1])
    header = [" "] * shown
    k = 0
    while k < shown:
        t = (first + x + k) * bucket_ms
        if t % every == 0 or k == 0:
            stamp = datetime.fromtimestamp(t / 1000, timezone.utc)
            daily = every >= 24 * HOUR_MS or (stamp.hour == 0 and stamp.minute == 0) or k == 0
            label = "|" + stamp.strftime("%m-%d" if daily else "%H:%M")
            for j, ch in enumerate(label):
                if k + j < shown:
                    header[k + j] = ch
            k += len(label)
        else:
            k += 1
    return "".join(header)


def render_inventory(inv: Inventory | None, *, width: int, height: int, x_offset: int | None,
                     y_offset: int, glyphs: dict[str, str], color: bool, status: list[str] = (),
                     loading: bool = False, bucket_ms: int = HOUR_MS) -> tuple[list[str], int, int, int]:
    """Screen lines, the clamped (x_offset, y_offset) and the largest x_offset (in timeline cells
    of ``bucket_ms`` each). ``x_offset`` None = show the latest cells."""
    sep, more = glyphs["sep"], glyphs["more"]
    lines: list[list[tuple[str, str]]] = []
    title = "data in the database"
    if loading:
        title += f" {sep} loading{more}"
    lines.append(rule(title, width, CYAN))
    if inv is None:
        lines.append([(f" loading coverage{more}", DIM)])
        return [*status, *[fit_line(s, width, color) for s in lines]], 0, 0, 0
    if inv.error:
        lines.append([(f" could not load: {inv.error}", RED)])
    coins = inv.coins
    total_bbo = sum(c.bbo_rows or 0 for c in coins)
    total_trades = sum(c.trade_rows or 0 for c in coins)
    counts = f"{total_bbo:,} bbo rows {sep} {total_trades:,} trades" if inv.counted else f"counting rows{more}"
    lines.append([(f" {len(coins)} coins   {counts}   as of {_fmt_time(inv.loaded_ms)} UTC", "")])

    name_w = max([len(c.label or c.coin) for c in coins] + [4])
    left = _left_header(coins)
    tl_width = max(10, width - len(left) - 1)
    starts = [c.intervals[0][0] for c in coins if c.intervals]
    first = (min(starts) // bucket_ms) if starts else inv.loaded_ms // bucket_ms
    n_cells = max(1, inv.loaded_ms // bucket_ms - first + 1)
    max_x = max(0, n_cells - tl_width)
    x = max_x if x_offset is None else max(0, min(x_offset, max_x))
    shown = min(tl_width, n_cells - x)
    lines.append([(left, BOLD), (_timeline_header(first, x, shown, bucket_ms), DIM)])

    page = max(1, height - len(status) - len(lines) - 3)
    y = max(0, min(y_offset, max(0, len(coins) - page)))
    for c in coins[y: y + page]:
        kind = {"perpetual": "native", "hip3": "hip3"}.get(c.asset_type, c.asset_type)[:6]
        row = (f" {(c.label or c.coin):<{name_w}} {kind:<6} {(c.stablecoin or '-'):<6} {_fmt_rows(c.bbo_rows, more):>7} "
               f"{_fmt_rows(c.trade_rows, more):>7} {_fmt_time(c.first_ms):<11} {_fmt_time(c.last_ms):<11} "
               f"{_fmt_hours(c.covered_ms):>7} {c.gaps:>4} ")
        segs = [(row, "")]
        cells = bucket_cells(c.intervals, first + x, shown, bucket_ms)
        lo = c.intervals[0][0] // bucket_ms if c.intervals else None
        hi = (c.intervals[-1][1] - 1) // bucket_ms if c.intervals else None   # end is exclusive
        drawn = []
        for k, frac in enumerate(cells):
            hour = first + x + k
            if frac >= FULL_COVER:
                drawn.append((glyphs["full"], GREEN))
            elif frac > 0:
                drawn.append((glyphs["half"], YELLOW))
            elif lo is not None and lo <= hour <= hi:
                drawn.append((glyphs["gap"], RED))
            else:
                drawn.append((" ", ""))
        segs.extend(("".join(ch for ch, _ in run), style)
                    for style, run in itertools.groupby(drawn, key=lambda cell: cell[1]))
        lines.append(segs)
    pos = f" coins {y + 1}-{min(len(coins), y + page)} of {len(coins)}" if len(coins) > page else ""
    zoom = dict(ZOOMS).get(bucket_ms, f"{bucket_ms // 1000}s")
    span = (f"   cells {x + 1}-{x + shown} of {n_cells}" if n_cells > shown else "")
    lines.append([(pos + span + f"   1 cell = {zoom}", DIM)])
    keys = (f" [i] back   [r] refresh   [{glyphs['updown']}] coins   [{glyphs['leftright']}] time   [+/-] zoom"
            f"   {glyphs['full']} collected  {glyphs['half']} partial  {glyphs['gap']} gap")
    lines.append([(keys, DIM)])
    return [*status, *[fit_line(s, width, color) for s in lines]], x, y, max_x


# -- the view ---------------------------------------------------------------------------------------

@dataclass
class InventoryView:
    """Scroll state plus an on-demand background loader. Nothing runs until ``open()``."""
    loader: Callable[..., tuple[Inventory, StableMap | None]]   # see make_loader
    inventory: Inventory | None = None
    loading: bool = False
    x_offset: int | None = None       # None: follow the latest hours
    y_offset: int = 0
    version: int = 0                  # bumped whenever new data arrives (triggers a redraw)
    max_age_s: float = 300.0          # reopening within this reuses the last result ("r" reloads)
    zoom: int | None = None           # index into ZOOMS; None = fit all data on screen
    _shown_zoom: int = 3              # the level last drawn (what +/- step from)
    _stablecoins: StableMap | None = field(default=None, repr=False)
    _cache: Inventory | None = field(default=None, repr=False)
    _cache_at: float = field(default=float("-inf"), repr=False)
    _generation: int = field(default=0, repr=False)
    _cancel: Callable[[], None] | None = field(default=None, repr=False)
    _max_x: int = field(default=0, repr=False)
    _thread: threading.Thread | None = field(default=None, repr=False)

    def open(self) -> None:
        """Show the last result if it is recent, otherwise load (in the background)."""
        if self._cache is not None and time.monotonic() - self._cache_at < self.max_age_s:
            self.inventory = self._cache
            self.version += 1
        else:
            self.refresh()

    def close(self) -> None:
        """Stop showing: cancel a running count query; a load that still completes is not shown."""
        self._generation += 1
        cancel, self._cancel = self._cancel, None
        if self.loading and cancel is not None:
            try:
                cancel()
            except Exception:  # noqa: BLE001
                pass
        self.inventory = None
        self.version += 1

    def refresh(self) -> None:
        if self.loading:
            return
        self.loading = True
        self._thread = threading.Thread(target=self._load, args=(self._generation,),
                                        name="inventory-load", daemon=True)
        self._thread.start()

    def _load(self, generation: int) -> None:
        def current() -> bool:
            return generation == self._generation

        def partial(inv: Inventory) -> None:
            if current() and (self.inventory is None or not self.inventory.counted):
                self.inventory = inv
                self.version += 1

        def register(cancel: Callable[[], None]) -> None:
            self._cancel = cancel
        try:
            inv, stablecoins = self.loader(on_partial=partial, stablecoins=self._stablecoins,
                                           register_cancel=register)
            if stablecoins is not None:
                self._stablecoins = stablecoins
            self._cache, self._cache_at = inv, time.monotonic()
            if current():
                self.inventory = inv
        except Exception as exc:  # noqa: BLE001 - shown on screen, never raised into the collector
            if current():
                logger.warning("inventory load failed", exc_info=True)
                base = self.inventory or Inventory((), int(time.time() * 1000))
                self.inventory = replace(base, error=str(exc).splitlines()[0][:120])
        finally:
            self._cancel = None
            self.loading = False
            self.version += 1

    def key(self, key: str, page: int) -> bool:
        """Handle a key; True if it was a scroll/refresh key for this view."""
        current = self.zoom if self.zoom is not None else self._shown_zoom
        if key in ("+", "="):              # zoom in: finer cells, keep following the latest
            self.zoom, self.x_offset = max(0, current - 1), None
        elif key in ("-", "_"):            # zoom out
            self.zoom, self.x_offset = min(len(ZOOMS) - 1, current + 1), None
        elif key in ("left", "h"):         # 6 cells back in time
            start = self._max_x if self.x_offset is None else self.x_offset
            self.x_offset = max(0, start - 6)
        elif key in ("right", "l"):        # forward; reaching the end follows the latest hours again
            if self.x_offset is not None:
                self.x_offset += 6
                if self.x_offset >= self._max_x:
                    self.x_offset = None
        elif key in ("up", "k"):
            self.y_offset = max(0, self.y_offset - 1)
        elif key in ("down", "j"):
            self.y_offset += 1
        elif key == "pgup":
            self.y_offset = max(0, self.y_offset - page)
        elif key == "pgdn":
            self.y_offset += page
        elif key == "home":
            self.y_offset, self.x_offset = 0, 0
        elif key == "end":
            self.x_offset = None
        elif key.lower() == "r":
            self.refresh()
        else:
            return False
        return True

    def render(self, *, width: int, height: int, glyphs: dict[str, str], color: bool,
               status: list[str] = ()) -> list[str]:
        inv = self.inventory
        zoom = self.zoom if self.zoom is not None else (auto_zoom(inv, width) if inv is not None else 3)
        self._shown_zoom = zoom
        lines, x, y, self._max_x = render_inventory(inv, width=width, height=height,
                                       x_offset=self.x_offset, y_offset=self.y_offset, glyphs=glyphs,
                                       color=color, status=list(status), loading=self.loading,
                                       bucket_ms=ZOOMS[zoom][0])
        if self.x_offset is not None:
            self.x_offset = x
        self.y_offset = y
        return lines


def run_viewer(view: InventoryView, *, stream, key_source: Callable[[], str | None],
               size: Callable[[], tuple[int, int]], glyphs: dict[str, str], color: bool,
               poll_s: float = 0.1, sleep: Callable[[float], Any] = time.sleep) -> None:
    """Full-screen overview on its own (no collector): q, Esc or i quits."""
    view.open()
    stream.write(ENTER_SCREEN)
    seen, last_size = -1, None
    try:
        while True:
            dirty = False
            while (key := key_source()) is not None:
                if key in ("q", "Q", "\x1b", "i", "I", "\x03"):
                    return
                width, height = size()
                dirty |= view.key(key, max(1, height - 7))
            current = size()
            if dirty or view.version != seen or current != last_size:
                seen, last_size = view.version, current
                width, height = current
                lines = view.render(width=max(40, width - 1), height=height, glyphs=glyphs, color=color)
                stream.write(paint(lines))
                stream.flush()
            sleep(poll_s)
    finally:
        view.close()
        stream.write(LEAVE_SCREEN)
        stream.flush()


def print_plain(loader: Callable[..., tuple[Inventory, StableMap | None]], stream, width: int = 160) -> None:
    """Non-interactive output (e.g. redirected to a file): load once, print the table, no colour."""
    inv, _ = loader()
    lines, *_ = render_inventory(inv, width=width, height=10_000, x_offset=None, y_offset=0,
                                 glyphs=ASCII_GLYPHS, color=False,
                                 bucket_ms=ZOOMS[auto_zoom(inv, width)][0])
    stream.write("\n".join(lines) + "\n")
