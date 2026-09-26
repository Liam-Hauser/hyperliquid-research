"""Turn one pair's candles into a PairResult: lag-safe weekend P&L, placebo,
confidence intervals, sensitivity surface, gap paths. Pure (no I/O)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from research.basis.calendar import HOUR_MS, Weekend, weekend_touches_holiday
from research.basis.estimator import (WindowResult, placebo_window, round_trip_cost_bps,
                                       sensitivity_surface, weekend_window)
from research.basis.gap_series import INTERVAL_MS, align_bars, build_gap_path
from research.basis.stats import (bootstrap_ci_median, hit_rate, median, paired_differences,
                                   percentile, sign_persistence, unranked_reason)


@dataclass(frozen=True)
class ScreenConfig:
    start_ms: int
    end_ms: int
    fee_bps: float = 1.0                  # per fill; conservative vs the owner's realised 0.78-0.86 taker
    slippage_bps: float = 0.0             # per fill; 0 is optimistic and documented as such
    theta_bps: float = 0.0
    entry_hour: int = 1                   # decision bar closes 1h after the Friday 17:00 ET close
    exit_after_reopen_h: int = 1          # exit bar closes 1h after the Sunday 18:00 ET reopen
    min_bar_notional_usd: float = 1_000.0
    min_window_notional_usd: float = 200_000.0
    min_windows: int = 12
    lag: bool = True
    bootstrap_b: int = 2000
    seed: int = 12345
    entry_hours: tuple[int, ...] = (1, 2, 4, 8, 16)
    exit_hours: tuple[int, ...] = (0, 1, 2, 4, 8, 15)
    thetas: tuple[float, ...] = (0.0, 5.0, 10.0)
    max_gap_path_hour: int = 64


@dataclass
class PairResult:
    name_a: str
    name_b: str
    scale_a: float
    scale_b: float
    n_weekends: int
    n_valid: int
    n_traded: int
    median_net_bps: float | None
    mean_net_bps: float | None
    ci_low: float | None
    ci_high: float | None
    hit_rate: float | None
    sign_persistence: float | None
    placebo_median_bps: float | None
    excess_median_bps: float | None
    excess_ci_low: float | None
    excess_ci_high: float | None
    p90_abs_gap_closure: float | None
    p90_abs_gap_other: float | None
    min_leg_notional_usd: float
    unranked_reason: str | None
    n_paired: int
    edge_supported: bool
    slippage_sensitivity: dict
    monthly: dict
    surface: list
    windows: list
    gap_paths: list
    rank: int | None = None
    live_now: bool | None = None


def gap_path_by_hour(path: dict[int, float], weekends_: list[Weekend], max_hour: int) -> list[dict]:
    """Distribution of the gap at each elapsed hour since the Friday close."""
    rows = []
    for h in range(0, max_hour + 1):
        vals = [path[wk.anchor_ms + h * HOUR_MS] for wk in weekends_ if wk.anchor_ms + h * HOUR_MS in path]
        rows.append({
            "hour_since_close": h, "n": len(vals),
            "p25": percentile(vals, 25) if vals else None,
            "median": median(vals) if vals else None,
            "p75": percentile(vals, 75) if vals else None,
        })
    return rows


def split_closure_gaps(path: dict[int, float], weekends_: list[Weekend]) -> tuple[list[float], list[float]]:
    """|gap| for bars closing inside a closure (anchor, reopen] versus every other bar."""
    closure_keys: set[int] = set()
    for wk in weekends_:
        closure_keys.update(t for t in path if wk.anchor_ms < t <= wk.reopen_ms)
    inside = [abs(g) for t, g in path.items() if t in closure_keys]
    outside = [abs(g) for t, g in path.items() if t not in closure_keys]
    return inside, outside


def _month(anchor_ms: int) -> str:
    return datetime.fromtimestamp(anchor_ms / 1000, tz=timezone.utc).strftime("%Y-%m")


def _window_row(wk: Weekend, w: WindowResult, p: WindowResult) -> dict:
    return {
        "anchor_ms": wk.anchor_ms, "touches_holiday": weekend_touches_holiday(wk),
        "anchor_utc": datetime.fromtimestamp(wk.anchor_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "valid": w.valid, "reason": w.reason, "traded": w.traded, "direction": w.direction,
        "g_decision_bps": w.g_decision, "g_in_bps": w.g_in, "g_out_bps": w.g_out,
        "gross_bps": w.gross_bps, "net_bps": w.net_bps,
        "placebo_valid": p.valid, "placebo_traded": p.traded, "placebo_net_bps": p.net_bps,
    }


def screen_pair(name_a: str, name_b: str, scale_a: float, scale_b: float, rows_a: list[dict],
                rows_b: list[dict], cfg: ScreenConfig, weekends_: list[Weekend]) -> PairResult:
    bars = align_bars(rows_a, rows_b)
    path = build_gap_path(bars, scale_a, scale_b, cfg.min_bar_notional_usd)
    cost = round_trip_cost_bps(cfg.fee_bps, cfg.slippage_bps)

    wk_res = [weekend_window(path, wk, cfg.entry_hour, cfg.exit_after_reopen_h, cfg.theta_bps, cost, cfg.lag)
              for wk in weekends_]
    pl_res = [placebo_window(path, wk, cfg.entry_hour, cfg.exit_after_reopen_h, cfg.theta_bps, cost, cfg.lag)
              for wk in weekends_]

    traded = [r for r in wk_res if r.valid and r.traded]
    nets = [r.net_bps for r in traded]
    weekend_net = {r.anchor_ms: r.net_bps for r in traded}
    placebo_net = {r.anchor_ms: r.net_bps for r in pl_res if r.valid and r.traded}
    diffs = paired_differences(weekend_net, placebo_net)

    ci = bootstrap_ci_median(nets, cfg.bootstrap_b, cfg.seed) if nets else (None, None)
    ex_ci = bootstrap_ci_median(diffs, cfg.bootstrap_b, cfg.seed) if diffs else (None, None)

    in_closure, other = split_closure_gaps(path, weekends_)

    notional_a = notional_b = 0.0
    for b in bars:
        close_t = b.open_time_ms + INTERVAL_MS
        if any(wk.anchor_ms <= close_t <= wk.cash_open_ms for wk in weekends_):
            notional_a += b.close_a * b.vol_a
            notional_b += b.close_b * b.vol_b
    min_leg_notional = min(notional_a, notional_b)

    by_month: dict[str, list[float]] = {}
    for r in traded:
        by_month.setdefault(_month(r.anchor_ms), []).append(r.net_bps)
    monthly = {m: {"n": len(v), "median_net_bps": median(v)} for m, v in sorted(by_month.items())}

    reason = unranked_reason(len(traded), min_leg_notional, cfg.min_windows, cfg.min_window_notional_usd)
    if reason is None and len(diffs) < cfg.min_windows:
        reason = f"n_paired {len(diffs)} < {cfg.min_windows}"     # the placebo comparison needs enough paired weeks too
    if not cfg.lag:
        reason = "no_lag diagnostic (never ranked)"      # a look-ahead diagnostic is never a result
    edge_supported = (reason is None and ci[0] is not None and ci[0] > 0
                      and ex_ci[0] is not None and ex_ci[0] > 0)
    grosses = [r.gross_bps for r in traded]
    slippage = {s: (median(grosses) - round_trip_cost_bps(cfg.fee_bps, float(s))) if grosses else None
                for s in (0, 1, 2, 3)}

    return PairResult(
        name_a=name_a, name_b=name_b, scale_a=scale_a, scale_b=scale_b,
        n_weekends=len(weekends_), n_valid=sum(1 for r in wk_res if r.valid), n_traded=len(traded),
        median_net_bps=median(nets) if nets else None,
        mean_net_bps=(sum(nets) / len(nets)) if nets else None,
        ci_low=ci[0], ci_high=ci[1],
        hit_rate=hit_rate(nets) if nets else None,
        sign_persistence=sign_persistence([r.direction for r in traded]) if traded else None,
        placebo_median_bps=median(list(placebo_net.values())) if placebo_net else None,
        excess_median_bps=median(diffs) if diffs else None,
        excess_ci_low=ex_ci[0], excess_ci_high=ex_ci[1],
        p90_abs_gap_closure=percentile(in_closure, 90) if in_closure else None,
        p90_abs_gap_other=percentile(other, 90) if other else None,
        min_leg_notional_usd=min_leg_notional,
        unranked_reason=reason, n_paired=len(diffs), edge_supported=edge_supported,
        slippage_sensitivity=slippage, monthly=monthly,
        surface=sensitivity_surface(path, weekends_, list(cfg.entry_hours), list(cfg.exit_hours),
                                     list(cfg.thetas), cost, cfg.lag),
        windows=[_window_row(wk, w, p) for wk, w, p in zip(weekends_, wk_res, pl_res)],
        gap_paths=gap_path_by_hour(path, weekends_, cfg.max_gap_path_hour),
    )


def rank_results(results: list[PairResult]) -> list[PairResult]:
    """Eligible pairs sorted by median net bps (descending) get rank 1..n; ineligible pairs
    keep rank None and their unranked_reason. Returns the eligible ones in rank order."""
    eligible = [r for r in results if r.unranked_reason is None and r.median_net_bps is not None]
    eligible.sort(key=lambda r: r.median_net_bps, reverse=True)
    for i, r in enumerate(eligible, start=1):
        r.rank = i
    return eligible
