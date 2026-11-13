"""Fixed-point units for stored prices and sizes.

STATED DIRECTION (the user's own words): "we want to use units of half ticks
everywhere". That is where storage is headed; it is NOT done yet. Prices and
sizes are stored interim as integers at a fixed scale of 10**8, converted
from the wire strings with ``Decimal`` (exact, never via float).

Why the interim scale is 10**8: it is exact for every perp (prices have at
most 6 decimals, sizes at most szDecimals <= 5 decimals) and fits BigInteger.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, Inexact, localcontext

import numpy as np

# "we want to use units of half ticks everywhere" -- the user's direction.
# Converting storage to half-tick units is future work, not done here.
#
# Caveat for that future work: Hyperliquid's tick is NOT constant per coin.
# Prices are limited to 5 significant figures and at most (6 - szDecimals)
# decimals, so the tick -- and therefore a half-tick unit -- depends on the
# coin AND on the price level. Converting needs both.
#
# Also not yet aligned: the C++ side (market_making_hyperliquid/src/Types.hpp)
# uses `price_multiplier = 100000` (10**5), not 10**8.
PX_SCALE = 10**8
SZ_SCALE = 10**8

# Every fixed-point column of the bbo and trades tables and the scale it is stored at.
SCALES: dict[str, int] = {
    **dict.fromkeys(("bid_px", "ask_px", "px", "mid_at_recv", "best_bid_at_recv", "best_ask_at_recv"), PX_SCALE),
    **dict.fromkeys(("bid_sz", "ask_sz", "sz"), SZ_SCALE),
}


# Relative tolerance for float noise in exchange-printed numbers: float64 carries ~16 significant
# digits, so a sum printed as "1289066.8999999999" is off its true value (1289066.9) by ~1e-16
# relative. 1e-14 accepts that noise and nothing a real price or size could need.
FLOAT_NOISE_REL = Decimal("1e-14")


def to_fixed(value: str | int, scale: int = PX_SCALE, *, float_noise_ok: bool = False) -> int:
    """Convert a wire value (decimal string or int) to an exact integer at
    ``scale``. Raises ValueError if it is not exactly representable.

    With ``float_noise_ok`` a value off the grid by only float noise (at most FLOAT_NOISE_REL
    relative, e.g. "1289066.8999999999") snaps to the nearest grid point, which is its true value;
    anything further off still raises."""
    if float_noise_ok:
        try:
            return to_fixed(value, scale)
        except ValueError:
            exact = Decimal(value) * scale
            snapped = exact.to_integral_value()
            if abs(snapped - exact) <= abs(exact) * FLOAT_NOISE_REL:
                return int(snapped)
            raise
    with localcontext() as ctx:
        # Trap Inexact: with the default 28-digit precision a long input would
        # otherwise be silently rounded by the multiplication below.
        ctx.traps[Inexact] = True
        try:
            scaled = Decimal(value) * scale
        except Inexact:
            raise ValueError(f"{value!r} is not exactly representable at scale {scale}") from None
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{value!r} is not exactly representable at scale {scale}")
    return int(scaled)


def from_fixed(value: int | None, scale: int = PX_SCALE) -> float | None:
    """Convert a stored fixed-point integer back to float (None passes through)."""
    if value is None:
        return None
    return value / scale


def to_float(values: Sequence[int | None] | np.ndarray, scale: int) -> np.ndarray:
    """Fixed-point ints -> float64 in normal units, vectorised (None becomes NaN).

    Split into whole and fractional parts first: a large size (e.g. 97,248,586 units =
    9.7e15 at 1e-8, above 2**53) does not convert to float exactly, but both parts do, so the
    result is the float nearest the true value."""
    import pyarrow as pa
    import pyarrow.compute as pc
    ints = pa.array(values, pa.int64())
    whole = pc.divide(ints, scale)                      # integer division, truncating toward zero
    frac = pc.subtract(ints, pc.multiply(whole, scale))
    out = pc.add(whole.cast(pa.float64()), pc.divide(frac.cast(pa.float64()), float(scale)))
    return out.to_numpy(zero_copy_only=False)
