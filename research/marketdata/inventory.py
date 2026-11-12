"""What is already in the market-data database: per coin, how much and when.

``load_inventory`` reads coverage from the bookkeeping tables (fast: one row per subscription),
the stablecoin each coin is priced in (Hyperliquid API, once), and exact bbo/trade row counts
(a GROUP BY over the big tables: seconds on a large database). ``render_inventory`` is a pure
function to screen lines: a table plus an hourly timeline per coin that scrolls sideways.
``InventoryView`` holds the scroll position and loads on a background thread only when asked,
so it costs nothing while closed. The dashboard opens it with ``i``; ``python -m research.cli
inventory`` runs it on its own.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import func, select, text

from research.marketdata.schema import Asset, Bbo, Connection, ConnectionSubscription, Trade

logger = logging.getLogger(__name__)

HOUR_MS = 3_600_000
GREEN, YELLOW, RED, CYAN, BOLD, DIM = "32", "33", "31", "36", "1", "2"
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


def merge_intervals(intervals: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    """Union of [start, end) intervals, sorted; touching intervals merge."""
    merged: list[list[int]] = []
    for start, end in sorted(i for i in intervals if i[1] > i[0]):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return tuple((s, e) for s, e in merged)


# -- loading --------------------------------------------------------------------------------------

def load_coverage(session, now_ms: int) -> dict[str, tuple[str, tuple[tuple[int, int], ...]]]:
    """coin -> (asset_type, merged intervals) from connection_subscriptions. An open subscription
    runs to its connection's end, or to ``now_ms`` while the connection is still open."""
    rows = session.execute(
        select(Asset.name, Asset.asset_type, ConnectionSubscription.subscribed_at,
               ConnectionSubscription.unsubscribed_at, Connection.ended_time)
        .join(Connection, Connection.id == ConnectionSubscription.connection_id)
        .join(Asset, Asset.id == ConnectionSubscription.coin_id)
    ).all()
    raw: dict[str, list[tuple[int, int]]] = {}
    types: dict[str, str] = {}
    for name, kind, start, unsub, conn_end in rows:
        end = unsub if unsub is not None else (conn_end if conn_end is not None else now_ms)
        raw.setdefault(name, []).append((start, end))
        types[name] = kind
    return {name: (types[name], merge_intervals(iv)) for name, iv in raw.items()}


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


def load_stablecoins(client) -> dict[str, str]:
    """dex prefix -> collateral stablecoin name ("" is the native perp dex), plus each
    non-USDC stablecoin's USDC spot pair wire name -> "USDH/USDC" (spot names start with "@")."""
    spot = client.spot_meta()
    tokens = {t["index"]: t["name"] for t in spot["tokens"]}
    out = {"": tokens.get(client.meta().get("collateralToken"), "?")}
    collateral = set()
    for entry in client.perp_dexs():
        if entry is not None:
            token = client.meta(entry["name"]).get("collateralToken")
            out[entry["name"]] = tokens.get(token, "?")
            collateral.add(token)
    usdc = next((i for i, name in tokens.items() if name == "USDC"), None)
    for pair in spot["universe"]:
        base, quote = pair["tokens"]
        if quote == usdc and base in collateral and base != usdc:
            out[pair["name"]] = f"{tokens[base]}/USDC"
    return out


def stablecoin_of(coin: str, stablecoins: dict[str, str]) -> str | None:
    return stablecoins.get(coin.split(":", 1)[0] if ":" in coin else "")


def build_inventory(coverage, counts, stablecoins, now_ms: int) -> Inventory:
    coins = []
    names = set(coverage) | set(counts.get("bbo", {})) | set(counts.get("trades", {}))
    for name in sorted(names, key=lambda n: (n.startswith("@") or "/" in n, n.lower())):  # pairs last
        kind, intervals = coverage.get(name, ("?", ()))
        bbo = counts.get("bbo", {}).get(name) if counts else None
        trades = counts.get("trades", {}).get(name) if counts else None
        lows = [x[1] for x in (bbo, trades) if x] or [i[0] for i in intervals[:1]]
        highs = [x[2] for x in (bbo, trades) if x] or [i[1] for i in intervals[-1:]]
        spot = name.startswith("@") or "/" in name
        coins.append(CoinInventory(
            coin=name, asset_type=kind, label=stablecoins.get(name) if spot else None,
            stablecoin="USDC" if spot else stablecoin_of(name, stablecoins),
            intervals=intervals,
            bbo_rows=(bbo[0] if bbo else 0) if counts else None,
            trade_rows=(trades[0] if trades else 0) if counts else None,
            first_ms=min(lows) if lows else None, last_ms=max(highs) if highs else None))
    return Inventory(tuple(coins), now_ms, counted=bool(counts))


def load_inventory(session_factory, client, *, now_ms: Callable[[], int] | None = None,
                   on_partial: Callable[[Inventory], None] | None = None,
                   stablecoins: dict[str, str] | None = None,
                   register_cancel: Callable[[Callable[[], None]], None] | None = None,
                   ) -> tuple[Inventory, dict[str, str] | None]:
    """Coverage first (reported through ``on_partial``), then stablecoins and exact counts.
    The returned stablecoins are None if the API lookup failed (so the caller retries later)."""
    clock = now_ms or (lambda: int(time.time() * 1000))
    with session_factory() as session:
        coverage = load_coverage(session, clock())
    if on_partial is not None:
        on_partial(build_inventory(coverage, {}, stablecoins or {}, clock()))
    fetched: dict[str, str] | None = stablecoins
    if fetched is None:
        try:
            fetched = load_stablecoins(client) if client is not None else {}
        except Exception:  # noqa: BLE001 - the overview still works without it
            logger.warning("could not load stablecoins from the API", exc_info=True)
    with session_factory() as session:
        counts = load_counts(session, register_cancel)
    return build_inventory(coverage, counts, fetched or {}, clock()), fetched


# -- rendering ------------------------------------------------------------------------------------

def _fmt_rows(n: int | None) -> str:
    if n is None:
        return "…"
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


def hour_cells(intervals, first_hour: int, n_hours: int) -> list[float]:
    return bucket_cells(intervals, first_hour, n_hours, HOUR_MS)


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
    from research.marketdata.dashboard import _line, _rule   # shared helpers; avoid an import cycle

    lines: list[list[tuple[str, str]]] = []
    title = "data in the database"
    if loading:
        title += " · loading…" if glyphs.get("sep") == "·" else " | loading..."
    lines.append(_rule(title, width, CYAN))
    if inv is None:
        lines.append([(" loading coverage…" if glyphs.get("sep") == "·" else " loading coverage...", DIM)])
        return [*status, *[_line(s, width, color) for s in lines]], 0, 0, 0
    if inv.error:
        lines.append([(f" could not load: {inv.error}", RED)])
    coins = inv.coins
    total_bbo = sum(c.bbo_rows or 0 for c in coins)
    total_trades = sum(c.trade_rows or 0 for c in coins)
    counts = f"{total_bbo:,} bbo rows · {total_trades:,} trades" if inv.counted else "counting rows…"
    if glyphs.get("sep") != "·":
        counts = counts.replace("·", "|").replace("…", "...")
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
        row = (f" {(c.label or c.coin):<{name_w}} {kind:<6} {(c.stablecoin or '-'):<6} {_fmt_rows(c.bbo_rows):>7} "
               f"{_fmt_rows(c.trade_rows):>7} {_fmt_time(c.first_ms):<11} {_fmt_time(c.last_ms):<11} "
               f"{_fmt_hours(c.covered_ms):>7} {c.gaps:>4} ")
        segs = [(row, "")]
        cells = bucket_cells(c.intervals, first + x, shown, bucket_ms)
        lo = c.intervals[0][0] // bucket_ms if c.intervals else None
        hi = (c.intervals[-1][1] - 1) // bucket_ms if c.intervals else None   # end is exclusive
        run_style, run = None, []
        for k, frac in enumerate(cells):
            hour = first + x + k
            if frac >= FULL_COVER:
                ch, style = glyphs["full"], GREEN
            elif frac > 0:
                ch, style = glyphs["half"], YELLOW
            elif lo is not None and lo <= hour <= hi:
                ch, style = glyphs["gap"], RED
            else:
                ch, style = " ", ""
            if style != run_style and run:
                segs.append(("".join(run), run_style or ""))
                run = []
            run_style = style
            run.append(ch)
        if run:
            segs.append(("".join(run), run_style or ""))
        lines.append(segs)
    pos = f" coins {y + 1}-{min(len(coins), y + page)} of {len(coins)}" if len(coins) > page else ""
    zoom = dict(ZOOMS).get(bucket_ms, f"{bucket_ms // 1000}s")
    span = (f"   cells {x + 1}-{x + shown} of {n_cells}" if n_cells > shown else "")
    lines.append([(pos + span + f"   1 cell = {zoom}", DIM)])
    keys = (f" [i] back   [r] refresh   [{glyphs['updown']}] coins   [{glyphs['leftright']}] time   [+/-] zoom"
            f"   {glyphs['full']} collected  {glyphs['half']} partial  {glyphs['gap']} gap")
    lines.append([(keys, DIM)])
    return [*status, *[_line(s, width, color) for s in lines]], x, y, max_x


# -- the view ---------------------------------------------------------------------------------------

@dataclass
class InventoryView:
    """Scroll state plus an on-demand background loader. Nothing runs until ``open()``."""
    loader: Callable[..., tuple[Inventory, dict[str, str]]]
    inventory: Inventory | None = None
    loading: bool = False
    x_offset: int | None = None       # None: follow the latest hours
    y_offset: int = 0
    version: int = 0                  # bumped whenever new data arrives (triggers a redraw)
    max_age_s: float = 300.0          # reopening within this reuses the last result ("r" reloads)
    zoom: int | None = None           # index into ZOOMS; None = fit all data on screen
    _shown_zoom: int = 3              # the level last drawn (what +/- step from)
    _stablecoins: dict[str, str] | None = field(default=None, repr=False)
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
    stream.write("\x1b[?1049h\x1b[?25l")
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
                stream.write("\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b[J")
                stream.flush()
            sleep(poll_s)
    finally:
        view.close()
        stream.write("\x1b[?25h\x1b[?1049l")
        stream.flush()


def print_plain(session_factory, client, stream, width: int = 160) -> None:
    """Non-interactive output (e.g. redirected to a file): load once, print the table, no colour."""
    from research.marketdata.dashboard import ASCII_GLYPHS
    inv, _ = load_inventory(session_factory, client)
    lines, *_ = render_inventory(inv, width=width, height=10_000, x_offset=None, y_offset=0,
                                 glyphs=ASCII_GLYPHS, color=False,
                                 bucket_ms=ZOOMS[auto_zoom(inv, width)][0])
    stream.write("\n".join(lines) + "\n")
