"""Fixed-point units for stored prices and sizes.

STATED DIRECTION (the user's own words): "we want to use units of half ticks
everywhere". That is where storage is headed; it is NOT done yet. Prices and
sizes are stored interim as integers at a fixed scale of 10**8, converted
from the wire strings with ``Decimal`` (exact, never via float).

Why the interim scale is 10**8: it is exact for every perp (prices have at
most 6 decimals, sizes at most szDecimals <= 5 decimals) and fits BigInteger.
"""

from __future__ import annotations

from decimal import Decimal, Inexact, localcontext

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


def to_fixed(value: str | int, scale: int = PX_SCALE) -> int:
    """Convert a wire value (decimal string or int) to an exact integer at
    ``scale``. Raises ValueError if it is not exactly representable."""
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
