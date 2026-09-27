"""Pure statistics helpers: medians, bootstrap intervals, hit rate, sign
persistence, paired excess over a placebo, and the ranking eligibility rule."""

from __future__ import annotations

import math
import random
import statistics
from collections import Counter


def median(xs: list[float]) -> float:
    return statistics.median(xs)


def bootstrap_ci_median(xs: list[float], b: int = 2000, seed: int = 12345,
                        alpha: float = 0.05) -> tuple[float, float]:
    """Percentile bootstrap confidence interval for the median, resampling the
    observations (weekends) with replacement. Deterministic for a fixed seed."""
    n = len(xs)
    if n == 0:
        raise ValueError("bootstrap_ci_median needs at least one observation")
    if n == 1:
        return xs[0], xs[0]
    rng = random.Random(seed)
    meds = sorted(statistics.median([xs[rng.randrange(n)] for _ in range(n)]) for _ in range(b))
    lo = meds[int((alpha / 2) * b)]
    hi = meds[int((1 - alpha / 2) * b) - 1]
    return lo, hi


def percentile(xs: list[float], q: float) -> float:
    """Nearest-rank percentile, q in (0, 100]."""
    if not xs:
        raise ValueError("percentile needs at least one observation")
    ordered = sorted(xs)
    rank = max(1, math.ceil(q / 100.0 * len(ordered)))
    return ordered[rank - 1]


def hit_rate(xs: list[float]) -> float:
    return sum(1 for x in xs if x > 0) / len(xs)


def sign_persistence(directions: list[int]) -> float:
    """Share of traded windows whose direction equals the most common one
    (1.0 = the same venue was always the rich one; ~0.5 = no persistent side)."""
    traded = [d for d in directions if d != 0]
    if not traded:
        return 0.0
    return Counter(traded).most_common(1)[0][1] / len(traded)


def paired_differences(weekend_net: dict[int, float], placebo_net: dict[int, float]) -> list[float]:
    """weekend minus placebo for every week (keyed by weekend anchor_ms) in which
    both windows produced a result."""
    return [weekend_net[k] - placebo_net[k] for k in sorted(weekend_net) if k in placebo_net]


def unranked_reason(n_windows: int, min_leg_notional_usd: float, min_windows: int,
                    min_notional_usd: float) -> str | None:
    """None when a pair is eligible for ranking, else the reason it is listed but unranked."""
    if n_windows < min_windows:
        return f"n_windows {n_windows} < {min_windows}"
    if min_leg_notional_usd < min_notional_usd:
        return f"min leg notional {min_leg_notional_usd:,.0f} < {min_notional_usd:,.0f}"
    return None
