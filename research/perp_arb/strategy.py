"""Open/close state machine on the deviation delta = p - x*(r) (premium units, 8h), one asset at a time.

Open when |delta| exceeds the entry threshold, close when delta first returns to the target. Timing rule
(spec "Timing rule"): the decision at row h uses delta_h only; with `lag`, held[h+1] is that decision, so the
entry mark is the next hour's average premium and funding accrues from settlement h+1.
"""
from dataclasses import dataclass

from bisect import bisect_left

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
    pos_after = np.zeros(n, dtype=np.int8)        # the position after row h's decision
    for first, end, side in _holding_spans(delta, tradable, threshold, params):
        pos_after[first:end] = side
    if not params.lag:
        return pos_after
    held = np.concatenate([[0], pos_after[:-1]]).astype(np.int8)
    held[~tradable] = 0
    return held


def _holding_spans(delta: np.ndarray, tradable: np.ndarray, threshold: np.ndarray,
                   params: StrategyParams) -> list[tuple[int, int, int]]:
    """(first row, end row exclusive, side) of every holding, decided row by row: jumps from event to event (entry,
    exit, gap, expiry) instead of visiting every row; the position changes only a few hundred times in 31k hours.

    Flat from row h: the next entry is the first tradable row >= h with delta > theta (short; checked first) or
    delta < -theta (long, "both" only). Held from entry row e: the exit check starts at e + 1 and the holding ends at
    the first exit row (short delta <= target, long delta >= -target), the first non-tradable row (forced flat) or
    row e + max_hold (expired). An exit by the target may re-enter in the same row (a flip); after a gap or an
    expiry the search starts at the next row. A short cannot re-enter at its own exit row: delta <= target <= theta.
    """
    with np.errstate(invalid="ignore"):
        rows = {
            "short_entry": tradable & (delta > threshold),
            "long_entry": tradable & (delta < -threshold) & (params.directions == "both"),
            -1: tradable & (delta <= params.exit_target),
            1: tradable & (delta >= -params.exit_target),
            "gap": ~tradable,
        }
    index = {name: np.flatnonzero(mask).tolist() for name, mask in rows.items()}
    never = len(delta)

    def next_row(name, h: int) -> int:
        found = index[name]
        k = bisect_left(found, h)
        return found[k] if k < len(found) else never

    spans, h = [], 0
    while h < never:
        short_at, long_at = next_row("short_entry", h), next_row("long_entry", h)
        entry = min(short_at, long_at)
        if entry == never:
            break
        side = -1 if short_at <= long_at else 1
        exit_at, gap_at = next_row(side, entry + 1), next_row("gap", entry + 1)
        expiry_at = never if params.max_hold_hours is None else entry + params.max_hold_hours
        end = min(exit_at, gap_at, expiry_at)
        spans.append((entry, end, side))
        h = end + 1 if end != gap_at and end == expiry_at else end
    return spans
