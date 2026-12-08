"""Metrics of one coin's hourly P&L as returns on capital: annualised return and volatility (iid and long-run), HAC
Sharpe with a block-bootstrap interval, drawdown, trade statistics, liquidation risk, dollar columns, and the period
masks (full, in/out of sample, per year, per Phi regime, overlap).

Capital per unit perp notional is 1 + 1/L (the spot leg's notional plus the perp margin 1/L). Dollar P&L is
additive in the returns: a fixed capital, no reinvestment.
"""
import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd

from research.perp_arb.accounting import COMPONENTS
from research.stats import (
    block_bootstrap_sharpe_ci_rows, default_block_length, default_hac_lags, hac_sharpe_rows, percentile,
)

HOURS_PER_YEAR = 8760
SPLIT_DATE = "2025-06-01"
CAPITALS_USD = (1_000, 10_000)
BOOTSTRAP_RESAMPLES = 500


def margin_cost(held: np.ndarray, r_8h: np.ndarray, leverage: float) -> np.ndarray:
    """Per row, the financing cost of the perp margin per unit notional: |held| r_8h / 8 / L."""
    return np.abs(held).astype(float) * r_8h / 8 / leverage


def capital_returns(total: np.ndarray, margin: np.ndarray, leverage: float) -> np.ndarray:
    """Excess return on capital per hour: (total - margin) / (1 + 1/L), margin = margin_cost.

    The perp margin earns nothing on Hyperliquid, so it also costs r. Applied to every row: an exit row has held 0
    but carries the exit convergence and fee, and rows flat before and after are exactly 0.
    """
    return (total - margin) / (1 + 1 / leverage)


def leverage_not_run_reason(leverage: float, max_leverage: float, maintenance_margin: float) -> str | None:
    """Why a leverage cannot be run for a coin, else None: above the coin's maxLeverage (meta()), or liquidated on
    entry (1/L <= m, where liquidation_distance raises). Checked before any compute, so no cell fails mid-run."""
    if leverage > max_leverage:
        return f"leverage above maxLeverage {max_leverage:g}"
    if 1 / leverage <= maintenance_margin:
        return f"leverage {leverage:g} is liquidated on entry: 1/leverage <= maintenance margin {maintenance_margin:g}"
    return None


def liquidation_distance(leverage: float, maintenance_margin: float, perp_side: int) -> float:
    """Adverse move of the perp price that liquidates an isolated perp leg with margin N/L: a short (-1) is
    liquidated at (1/L - m)/(1 + m), a long (+1) at (1/L - m)/(1 - m). ValueError when 1/L <= m (the margin is
    already below maintenance)."""
    if 1 / leverage <= maintenance_margin:
        raise ValueError(f"leverage {leverage} with maintenance margin {maintenance_margin} is liquidated on entry")
    if perp_side not in (-1, 1):
        raise ValueError(f"perp_side must be -1 or +1, got {perp_side}")
    denominator = 1 + maintenance_margin if perp_side == -1 else 1 - maintenance_margin
    return (1 / leverage - maintenance_margin) / denominator


@dataclass(frozen=True)
class PerpBars:
    """One coin's adverse-move bars as arrays: open time (epoch ms, sorted), high and low. high and low carry one
    trailing sentinel (-inf, +inf) so a reduceat edge may point one past the last bar; len(bars) is the bar count."""
    time_ms: np.ndarray
    high: np.ndarray
    low: np.ndarray

    @classmethod
    def from_frame(cls, bars: pd.DataFrame) -> "PerpBars":
        """bars: time (bar open, sorted, UTC), high, low, and optionally coin. ValueError if the bars hold several
        coins or their times are not increasing (the arrays are searched by time)."""
        if "coin" in bars and bars["coin"].nunique() > 1:
            raise ValueError("PerpBars takes one coin's bars")
        if not bars["time"].is_monotonic_increasing:
            raise ValueError("PerpBars times must be increasing")
        return cls(pd.DatetimeIndex(bars["time"]).as_unit("ms").asi8,
                   np.append(bars["high"].to_numpy(dtype=float), -np.inf),
                   np.append(bars["low"].to_numpy(dtype=float), np.inf))

    def __len__(self) -> int:
        return len(self.time_ms)


def worst_adverse_moves(bars: PerpBars, entry_ms: np.ndarray, exit_ms: np.ndarray, still_open: np.ndarray,
                        perp_side: np.ndarray) -> np.ndarray:
    """Per trade, the worst move against the perp leg: short max(high)/low_first - 1, long 1 - min(low)/high_first,
    over the bars overlapping [entry, exit or the last bar] (epoch ms; exit_ms is ignored where still_open).

    A bar lasts until the next bar's open. NaN (unknown, counted by summarise_arrays) for a trade that starts
    before the first bar or when there are no bars.
    # shortcut: the reference is the first bar's adverse extreme (its low for a short, its high for a long), not the
    entry price: conservative, overstates the move by up to the first bar's range; upgrade at L3 (collected BBO)
    """
    moves = np.full(len(entry_ms), np.nan)
    if not len(bars):
        return moves
    first = bars.time_ms.searchsorted(entry_ms, side="right") - 1
    last = np.where(still_open, len(bars) - 1, bars.time_ms.searchsorted(exit_ms, side="right") - 1)
    covered = (first >= 0) & (last >= first)
    first, last = first[covered], last[covered]
    # reduceat over [first, last + 1) pairs; the sentinel keeps last + 1 a valid index
    edges = np.column_stack([first, last + 1]).ravel()
    highest = np.maximum.reduceat(bars.high, edges)[::2]
    lowest = np.minimum.reduceat(bars.low, edges)[::2]
    low_first, high_first = bars.low[first], bars.high[first]
    moves[covered] = np.where(perp_side[covered] == -1, highest / low_first - 1, 1 - lowest / high_first)
    return moves


def period_masks(times: pd.DatetimeIndex, regime_id: np.ndarray, overlap_start=None) -> dict[str, np.ndarray]:
    """Boolean row masks: "full", "in_sample" (< SPLIT_DATE), "out_of_sample", "year_YYYY" and "regime_N" for every
    year and Phi regime present, and "overlap" (>= overlap_start) when given. times are UTC."""
    split = pd.Timestamp(SPLIT_DATE, tz="UTC")
    masks = {"full": np.ones(len(times), dtype=bool), "in_sample": np.asarray(times < split),
             "out_of_sample": np.asarray(times >= split)}
    for year in np.unique(times.year):
        masks[f"year_{year}"] = np.asarray(times.year == year)
    for regime in np.unique(regime_id):
        masks[f"regime_{regime}"] = np.asarray(regime_id) == regime
    if overlap_start is not None:
        masks["overlap"] = np.asarray(times >= overlap_start)
    return masks


def leg_notional_usd(capital_usd: float, leverage: float) -> float:
    """Notional of each leg that capital supports: spot N + perp margin N/L = C."""
    return capital_usd * leverage / (1 + leverage)


def summarise_arrays(values: np.ndarray, components: dict[str, np.ndarray], held: np.ndarray, margin: np.ndarray,
                     hold_hours: np.ndarray, perp_side: np.ndarray, trade_first: np.ndarray, trade_last: np.ndarray,
                     adverse_moves: np.ndarray, *, leverages: Sequence[float], maintenance_margin: float,
                     bootstrap: bool) -> dict:
    """One period's metrics at every leverage at once, on numpy arrays (the ladder's hot path): values the period's
    capital returns and margin (margin_cost) its financing, one row per leverage ((leverages, n) arrays),
    components and held its hourly rows, the trades as arrays with their rows [trade_first, trade_last) in the
    period. Each metric is an array with one value per leverage or, where it does not depend on the leverage (the
    trades, hac_lags, block_length, time_in_trade, worst_adverse_move), one scalar.

    The six component sums and margin_pnl (the perp margin's financing cost) are on capital and add up to the
    period's total return. Two volatilities and Sharpe ratios, both annualised by HOURS_PER_YEAR: ann_vol and sharpe
    use the hourly variance as if hours were iid (sharpe_se is the HAC error of that ratio); ann_vol_lr and
    sharpe_lr use the Bartlett long-run variance at hac_lags (stats.long_run_variance, via hac_sharpe_rows), n x the
    variance of the mean under autocorrelation, so a persistent P&L shows a larger ann_vol_lr and a smaller
    sharpe_lr. A period of fewer
    than 2 rows, or a flat one, has NaN Sharpe/SE/CI. The leverages share the HAC lags, block length and bootstrap
    draws (the trades, which set them, do not depend on the leverage).
    bootstrap_dropped_fraction: share of bootstrap resamples without a Sharpe ratio (zero
    variance), left out of the interval; NaN unless bootstrap ran. n_adverse_unknown: trades without a known
    adverse move; worst_adverse_move is NaN if any is unknown and n_liquidated counts only the known ones.
    returns_conditional_on_survival is True when n_liquidated > 0: the period's returns assume those trades
    survived, so they are not the returns of a strategy that would have been liquidated."""
    n = values.shape[1]
    leverages = np.asarray(leverages, dtype=float)
    nan = np.full(len(leverages), math.nan)
    n_trades = len(hold_hours)
    mean_hold = float(hold_hours.mean()) if n_trades else math.nan
    typical_hold = mean_hold if n_trades else 0.0
    hac_lags = max(0, min(n - 1, max(default_hac_lags(n), math.ceil(typical_hold))))
    block_length = min(n, max(default_block_length(n), math.ceil(2 * typical_hold)))
    sharpe_lr, ci_low, ci_high, dropped_fraction = nan.copy(), nan, nan, nan
    # one pass over the lags for every leverage gives the HAC errors and long-run variances
    sharpe, se, long_run = hac_sharpe_rows(values, hac_lags, HOURS_PER_YEAR)
    mean_return = values.mean(axis=1) if n else nan
    positive = long_run > 0
    sharpe_lr[positive] = mean_return[positive] / np.sqrt(long_run[positive]) * math.sqrt(HOURS_PER_YEAR)
    if bootstrap and n >= 2:
        ci_low, ci_high, n_dropped = block_bootstrap_sharpe_ci_rows(values, block_length, BOOTSTRAP_RESAMPLES,
                                                                    periods_per_year=HOURS_PER_YEAR)
        dropped_fraction = n_dropped / BOOTSTRAP_RESAMPLES
    cumulative = np.concatenate([np.zeros((len(leverages), 1)), np.cumsum(values, axis=1)], axis=1)
    short_distance = np.array([liquidation_distance(leverage, maintenance_margin, -1) for leverage in leverages])
    long_distance = np.array([liquidation_distance(leverage, maintenance_margin, 1) for leverage in leverages])
    distance = np.where(perp_side == -1, short_distance[:, np.newaxis], long_distance[:, np.newaxis])
    n_liquidated = (adverse_moves > distance).sum(axis=1)
    adverse_unknown = np.isnan(adverse_moves)
    capital_per_notional = 1 + 1 / leverages
    out = {
        "ann_return": mean_return * HOURS_PER_YEAR,
        "ann_vol": values.std(axis=1) * math.sqrt(HOURS_PER_YEAR) if n else nan,
        "ann_vol_lr": np.sqrt(long_run * HOURS_PER_YEAR),
        "sharpe": sharpe, "sharpe_lr": sharpe_lr, "sharpe_se": se, "sharpe_ci_low": ci_low, "sharpe_ci_high": ci_high,
        "bootstrap_dropped_fraction": dropped_fraction, "hac_lags": hac_lags, "block_length": block_length,
        "max_drawdown": (np.maximum.accumulate(cumulative, axis=1) - cumulative).max(axis=1),
        "n_trades": n_trades, "mean_hold_hours": mean_hold,
        "p90_hold_hours": percentile(list(hold_hours), 90) if n_trades else math.nan,
        "longest_hold_hours": float(hold_hours.max()) if n_trades else math.nan,
        "worst_trade": (cumulative[:, trade_last] - cumulative[:, trade_first]).min(axis=1) if n_trades else 0.0,
        "time_in_trade": float((held != 0).mean()) if n else math.nan,
        **{name: float(components[name].sum()) / capital_per_notional for name in COMPONENTS},
        "margin_pnl": -margin.sum(axis=1) / capital_per_notional,
        "liquidation_distance": short_distance,
        "worst_adverse_move": (math.nan if adverse_unknown.any() else float(adverse_moves.max())) if n_trades else 0.0,
        "n_liquidated": n_liquidated,
        "returns_conditional_on_survival": n_liquidated > 0,
        "n_adverse_unknown": int(adverse_unknown.sum()),
    }
    for capital in CAPITALS_USD:
        label = f"{capital // 1000}k"
        out[f"pnl_usd_{label}"] = values.sum(axis=1) * capital
        out[f"ann_pnl_usd_{label}"] = mean_return * HOURS_PER_YEAR * capital
    out["leg_notional_usd_1k"] = leg_notional_usd(CAPITALS_USD[0], leverages)
    return out
