"""Pure: per-weekend lag-safe gap P&L, placebo windows, sensitivity surface.

A "gap path" is {bar CLOSE time (ms): gap_bps} (research.basis.gap_series).
Everything here is a function of that dict and the calendar, so the
no-look-ahead property is testable: the trade direction is decided from the
DECISION bar only and the position is entered at the NEXT bar, so nothing
observed at or after the entry bar can influence the direction.
"""

from __future__ import annotations

from dataclasses import dataclass

from research.basis.calendar import HOUR_MS, Weekend, placebo_anchor_ms
from research.basis.stats import median


def round_trip_cost_bps(fee_bps: float, slippage_bps: float) -> float:
    """Four fills (open + close on each of two legs), each costing the fee plus
    slippage, expressed in bps of ONE leg's notional (equal notional both legs)."""
    return 4.0 * (fee_bps + slippage_bps)


@dataclass(frozen=True)
class WindowResult:
    anchor_ms: int
    kind: str                # "weekend" or "placebo"
    valid: bool              # False when a needed bar is missing
    reason: str | None       # why it is invalid
    traded: bool             # False when the entry filter (theta) rejected it
    direction: int           # +1 = short A / long B; -1 = long A / short B; 0 = not traded
    g_decision: float | None
    g_in: float | None
    g_out: float | None
    gross_bps: float | None
    net_bps: float | None


def _invalid(anchor_ms: int, kind: str, reason: str) -> WindowResult:
    return WindowResult(anchor_ms, kind, False, reason, False, 0, None, None, None, None, None)


def evaluate_window(path: dict[int, float], anchor_ms: int, exit_ms: int, entry_hour: int,
                    theta_bps: float, cost_bps: float, kind: str = "weekend",
                    lag: bool = True) -> WindowResult:
    """Decide from the bar closing `entry_hour` hours after the anchor; enter at
    the next bar (lag=True) and exit at the bar closing at `exit_ms`.
    gross_bps = direction * (g_in - g_out), in bps of one leg's notional, first
    order (ignores common-mode drift). lag=False is a diagnostic that shows the
    size of the look-ahead bias; it must never be used for ranking."""
    decision_ms = anchor_ms + entry_hour * HOUR_MS
    entry_ms = decision_ms + HOUR_MS if lag else decision_ms
    g_dec = path.get(decision_ms)
    g_in = path.get(entry_ms)
    g_out = path.get(exit_ms)
    if g_dec is None:
        return _invalid(anchor_ms, kind, "no_decision_bar")
    if g_in is None:
        return _invalid(anchor_ms, kind, "no_entry_bar")
    if g_out is None:
        return _invalid(anchor_ms, kind, "no_exit_bar")
    if exit_ms <= entry_ms:
        return _invalid(anchor_ms, kind, "exit_not_after_entry")
    if g_dec == 0.0 or abs(g_dec) < theta_bps:
        return WindowResult(anchor_ms, kind, True, None, False, 0, g_dec, g_in, g_out, None, None)
    direction = 1 if g_dec > 0 else -1
    gross = direction * (g_in - g_out)
    return WindowResult(anchor_ms, kind, True, None, True, direction, g_dec, g_in, g_out,
                        gross, gross - cost_bps)


def weekend_window(path: dict[int, float], wk: Weekend, entry_hour: int, exit_after_reopen_h: int,
                   theta_bps: float, cost_bps: float, lag: bool = True) -> WindowResult:
    exit_ms = wk.reopen_ms + exit_after_reopen_h * HOUR_MS
    return evaluate_window(path, wk.anchor_ms, exit_ms, entry_hour, theta_bps, cost_bps,
                           kind="weekend", lag=lag)


def placebo_window(path: dict[int, float], wk: Weekend, entry_hour: int, exit_after_reopen_h: int,
                   theta_bps: float, cost_bps: float, lag: bool = True) -> WindowResult:
    """The identical procedure started Tuesday 17:00 ET, with the SAME elapsed
    offsets as the paired weekend (so daylight-saving shifts cannot differ
    between the weekend and its placebo). Keyed by the weekend's anchor so the
    two can be paired by week."""
    p_anchor = placebo_anchor_ms(wk)
    exit_offset = (wk.reopen_ms + exit_after_reopen_h * HOUR_MS) - wk.anchor_ms
    res = evaluate_window(path, p_anchor, p_anchor + exit_offset, entry_hour, theta_bps, cost_bps,
                          kind="placebo", lag=lag)
    return WindowResult(wk.anchor_ms, res.kind, res.valid, res.reason, res.traded, res.direction,
                        res.g_decision, res.g_in, res.g_out, res.gross_bps, res.net_bps)


def sensitivity_surface(path: dict[int, float], weekends_: list[Weekend], entry_hours: list[int],
                        exit_after_reopen_hours: list[int], thetas: list[float], cost_bps: float,
                        lag: bool = True) -> list[dict]:
    """Median net bps over weekends for every (entry hour, exit hour, theta)
    cell. Reported in full: the surface maximum is not a result."""
    rows = []
    for e in entry_hours:
        for k in exit_after_reopen_hours:
            for th in thetas:
                res = [weekend_window(path, wk, e, k, th, cost_bps, lag) for wk in weekends_]
                nets = [r.net_bps for r in res if r.valid and r.traded]
                rows.append({
                    "entry_hour": e, "exit_after_reopen_h": k, "theta_bps": th,
                    "n_valid": sum(1 for r in res if r.valid), "n_traded": len(nets),
                    "median_net_bps": median(nets) if nets else None,
                })
    return rows
