"""Open/close state machine on the deviation delta = p - x*(r) (premium units, 8h), one asset at a time.

Open when |delta| exceeds the entry threshold, close when delta first returns to the target. Timing rule
(spec "Timing rule"): the decision at row h uses delta_h only; with `lag`, held[h+1] is that decision, so the
entry mark is the next hour's average premium and funding accrues from settlement h+1.
"""
from dataclasses import dataclass

import numpy as np


class ExitTargetAboveThreshold(ValueError):
    """The exit target exceeds the entry threshold: the cell has no well-defined position (possible when the
    round-trip cost k <= 0, at rebate tiers)."""


@dataclass(frozen=True)
class StrategyParams:
    exit_target: float = 0.0   # short closes at delta <= target, long at delta >= -target
    directions: str = "both"   # "both" | "long_spot" (only perp_side -1)
    max_hold_hours: int | None = None
    lag: bool = True           # False = look-ahead diagnostic, never ranked

    def __post_init__(self):
        if self.directions not in ("both", "long_spot"):
            raise ValueError(f"directions must be 'both' or 'long_spot', got {self.directions!r}")
        if self.max_hold_hours is not None and self.max_hold_hours < 1:
            raise ValueError(f"max_hold_hours must be >= 1 or None, got {self.max_hold_hours}")


def held_positions(delta: np.ndarray, tradable: np.ndarray, entry_threshold: np.ndarray | float,
                   params: StrategyParams) -> np.ndarray:
    """int8 perp_side held AT each settlement: -1 short perp / long spot, +1 long perp / short spot, 0 flat.

    A non-tradable row forces flat: it is held as 0 and the open position (if any) is gone, so a trade open
    before the gap ends at the last tradable mark (the caller records it as closed_at_gap).
    """
    n = len(delta)
    tradable = np.asarray(tradable, dtype=bool)  # a 0/1 int array would index by position
    threshold = np.broadcast_to(np.asarray(entry_threshold, dtype=float), (n,))
    if np.isnan(delta[tradable]).any():
        raise ValueError("delta has NaN on a tradable row")
    if np.isnan(threshold[tradable]).any():
        raise ValueError("entry threshold has NaN on a tradable row (it would never enter)")
    if tradable.any() and params.exit_target > threshold[tradable].min():
        # theta < delta <= target would satisfy the exit and the entry condition in the same hour (mirrored for a
        # long): held stays -1 and hides the trade boundary. target == theta is fine (entry is strict).
        raise ExitTargetAboveThreshold(f"exit_target {params.exit_target} is above the entry threshold "
                                       f"{threshold[tradable].min()}")
    max_hold = params.max_hold_hours
    held = np.zeros(n, dtype=np.int8)
    pos, age = 0, 0
    for h in range(n):
        if params.lag:
            held[h] = pos if tradable[h] else 0
        if not tradable[h]:
            pos, age = 0, 0
            continue
        age = age + 1 if pos else 0
        expired = max_hold is not None and age >= max_hold
        if (pos == -1 and (delta[h] <= params.exit_target or expired)) or \
                (pos == 1 and (delta[h] >= -params.exit_target or expired)):
            pos, age = 0, 0
        if pos == 0 and not expired:  # no re-entry in the hour a max-hold exit happened
            if delta[h] > threshold[h]:
                pos = -1
            elif delta[h] < -threshold[h] and params.directions == "both":
                pos = 1
        if not params.lag:
            held[h] = pos
    return held
