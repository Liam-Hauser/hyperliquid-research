"""Fixed-point units for stored prices and sizes: integers at a scale of 10**8, converted from the wire
strings with ``Decimal`` (exact, never via float). 10**8 is exact for every perp (prices have at most 6
decimals, sizes at most szDecimals <= 5) and fits BigInteger.

Direction (the user's own words): "we want to use units of half ticks everywhere". Not done yet, and note
that Hyperliquid's tick is not constant per coin: prices are limited to 5 significant figures and at most
(6 - szDecimals) decimals, so a half-tick unit depends on the coin AND the price level. Also unaligned:
the C++ side (market_making_hyperliquid/src/Types.hpp) uses `price_multiplier = 100000` (10**5).
"""

# shortcut: prices and sizes are 1e-8 integers, not half ticks, upgrade when a strategy needs tick arithmetic

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow

import numpy as np

PX_SCALE = 10**8
SZ_SCALE = 10**8
RATE_SCALE = 10**12         # funding rates and premiums: the exchange prints up to 12 decimals
INT64_MAX = 2**63 - 1       # the BigInteger columns' limit: a larger value could only be quarantined by the writer

# Every fixed-point column of the bbo, trades, asset_ctx and funding_rate tables and the scale it is stored at.
SCALES: dict[str, int] = {
    **dict.fromkeys(("bid_px", "ask_px", "px", "mid_at_recv", "best_bid_at_recv", "best_ask_at_recv"), PX_SCALE),
    **dict.fromkeys(("oracle_px", "mark_px", "mid_px", "impact_bid_px", "impact_ask_px"), PX_SCALE),
    **dict.fromkeys(("bid_sz", "ask_sz", "sz", "open_interest"), SZ_SCALE),
    **dict.fromkeys(("premium", "funding", "funding_rate"), RATE_SCALE),
}


# Tolerance for float noise in exchange-printed numbers, relative to max(|value|, 1): float64 carries ~16
# significant digits, so a sum printed as "1289066.8999999999" is off its true value (1289066.9) by ~1e-16
# relative, and a residue around zero ("-0.000000000000000003469446951953614") is ~1e-18 absolute.
# 1e-14 accepts that noise and nothing a real price, size or rate could need.
FLOAT_NOISE_REL = Decimal("1e-14")


# One shared context (a per-call localcontext() costs ~1 us). Inexact is trapped so a long input is
# never silently rounded; Emax 18 stops absurd exponents (e.g. "1e400") early, the int64 check below the rest.
_CTX = Context(prec=28, Emax=18, traps=[Inexact, InvalidOperation, DivisionByZero, Overflow])


def to_fixed(value: str | int, scale: int = PX_SCALE) -> int:
    """Convert a decimal string or int to an exact integer at ``scale``, strictly: raises ValueError if it is not
    exactly representable (NaN, infinity and overflow included). For CLI and other user-supplied values.
    Numbers the exchange prints go through ``on_grid`` instead, which also accepts their float noise."""
    if scale == 10**8 and type(value) is str:   # plain "123.45" (the wire form): no Decimal needed
        whole, _, frac = value.partition(".")
        # under 11 whole digits the result is under 1e18, inside int64; a larger value takes the checked path below
        if whole.isdecimal() and len(whole) < 11 and len(frac) <= 8 and (frac.isdecimal() or not frac):
            return int(whole + frac.ljust(8, "0"))
    try:
        scaled = _CTX.multiply(Decimal(value), scale)
        if not scaled % 1 and abs(scaled) <= INT64_MAX:     # (NaN is truthy; infinity raises)
            return int(scaled)
    except ArithmeticError:
        pass
    raise ValueError(f"{value!r} is not exactly representable at scale {scale} within 64 bits")


@dataclass(frozen=True)
class Grid:
    """One coin's price/size grid, from its assets row: ``sz_decimals`` and whether it is a spot pair."""
    sz_decimals: int
    spot: bool


def _step(fixed: int, scale: int, grid: Grid, kind: str) -> int:
    """The grid spacing, in units of 1/scale, that ``fixed`` (a value at that scale) must be a multiple of."""
    if kind == "sz":
        decimals = grid.sz_decimals
    elif fixed % scale == 0:
        return scale
    else:
        # 5 significant figures and at most (6 perp / 8 spot) - szDecimals decimals; an integer is always valid.
        magnitude = len(str(fixed)) - len(str(scale))          # floor(log10(value))
        decimals = max(0, min(4 - magnitude, (8 if grid.spot else 6) - grid.sz_decimals))
    return scale // 10**decimals or 1


def _snap(exact: Decimal, step: int, scale: int) -> int | None:
    """The multiple of ``step`` nearest ``exact`` (a value times ``scale``) if it is within float noise of it,
    else None. The noise is relative to the value but never below that of 1.0 (``scale`` units)."""
    point = int((exact / step).to_integral_value()) * step
    return point if abs(exact - point) <= max(abs(exact), Decimal(scale)) * FLOAT_NOISE_REL else None


def on_grid(value: str, scale: int, grid: Grid | None, kind: str) -> tuple[int, str]:
    """``(fixed, verdict)`` for any exchange-printed decimal against the coin's grid: a price (``kind`` "px"),
    a size ("sz"), or, with ``grid=None``, any other number (oracle price, rate) against the
    storage grid of ``scale`` alone (``kind`` is then unused).

    "exact": on the grid. "snapped": within float noise of a grid point (the exchange prints sums such as
    "1289066.8999999999" for 1289066.9), stored as that point. "off_grid": not on the grid but exact at
    the storage scale, stored unchanged (a wrong grid assumption must never lose data). Raises ValueError
    for anything else. ``grid=None`` (coin unknown) checks only the storage grid."""
    try:
        fixed = to_fixed(value, scale)
    except ValueError:
        fixed = None
    if fixed is not None and (grid is None or fixed % _step(fixed, scale, grid, kind) == 0):
        return fixed, "exact"
    exact = Decimal(value) * scale      # off the grid or finer than the storage scale: the slow path
    if not exact.is_finite() or abs(exact) > INT64_MAX:
        raise ValueError(f"{value!r} is not a finite number that fits 64 bits at scale {scale}")
    steps = (1,) if grid is None else (_step(int(exact.to_integral_value()), scale, grid, kind), 1)
    for verdict, step in zip(("snapped", "off_grid"), steps, strict=False):
        if (snapped := _snap(exact, step, scale)) is not None:
            return snapped, verdict
    raise ValueError(f"{value!r} is neither on the grid nor within float noise of it at scale {scale}")


def from_fixed(value: int | None, scale: int = PX_SCALE) -> float | None:
    """Convert a stored fixed-point integer back to float (None passes through)."""
    if value is None:
        return None
    return value / scale


def to_float_array(values: Sequence[int | None] | np.ndarray, scale: int):
    """Fixed-point ints -> float64 arrow array in normal units, vectorised (None stays null).

    Split into whole and fractional parts first: a large size (e.g. 97,248,586 units =
    9.7e15 at 1e-8, above 2**53) does not convert to float exactly, but both parts do, so the
    result is the float nearest the true value."""
    import pyarrow as pa
    import pyarrow.compute as pc
    ints = pa.array(values, pa.int64())
    whole = pc.divide(ints, scale)                      # integer division, truncating toward zero
    frac = pc.subtract(ints, pc.multiply(whole, scale))
    return pc.add(whole.cast(pa.float64()), pc.divide(frac.cast(pa.float64()), float(scale)))
