"""Metrics of one coin's hourly P&L as returns on capital: annualised return and volatility (iid and long-run), HAC
Sharpe with a block-bootstrap interval, drawdown, trade statistics, liquidation risk, dollar columns, and the period
masks (full, in/out of sample, per year, per Phi regime, overlap).

Capital per unit perp notional is 1 + 1/L (the spot leg's notional plus the perp margin 1/L). Dollar P&L is
additive in the returns: a fixed capital, no reinvestment.
"""
import math

import numpy as np
import pandas as pd

from research.perp_arb.accounting import COMPONENTS
from research.stats import block_bootstrap_sharpe_ci, default_block_length, default_hac_lags, hac_sharpe, percentile

HOURS_PER_YEAR = 8760
SPLIT_DATE = "2025-06-01"
CAPITALS_USD = (1_000, 10_000)
BOOTSTRAP_RESAMPLES = 500


def margin_cost(held: np.ndarray, r_8h: np.ndarray, leverage: float) -> np.ndarray:
    """Per row, the financing cost of the perp margin per unit notional: |held| r_8h / 8 / L."""
    return np.abs(held).astype(float) * r_8h / 8 / leverage


def capital_returns(hourly: pd.DataFrame, leverage: float) -> pd.Series:
    """Excess return on capital per hour, indexed by time.

    The perp margin earns nothing on Hyperliquid, so it also costs r: (total - |held| r_8h / 8 / L) / (1 + 1/L).
    Applied to every row: an exit row has held 0 but carries the exit convergence and fee, and rows flat before
    and after are exactly 0.
    """
    margin = margin_cost(hourly["held"].to_numpy(), hourly["r_8h"].to_numpy(dtype=float), leverage)
    values = (hourly["total"].to_numpy() - margin) / (1 + 1 / leverage)
    return pd.Series(values, index=pd.DatetimeIndex(hourly["time"]))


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


def worst_adverse_moves(trades: pd.DataFrame, extremes: pd.DataFrame) -> pd.Series:
    """Per trade (same index), the worst move against the perp leg: short max(high)/low_first - 1, long
    1 - min(low)/high_first, over the bars overlapping [entry_time, exit_time or the last bar].

    extremes: time (bar open, sorted), high, low, and coin when it holds several coins. A bar lasts until the
    next bar's open. NaN (unknown, counted by summarise) for a trade that starts before the first bar or whose
    coin has no bars.
    # shortcut: the reference is the first bar's adverse extreme (its low for a short, its high for a long), not the
    entry price: conservative, overstates the move by up to the first bar's range; upgrade at L3 (collected BBO)
    """
    moves = pd.Series(np.nan, index=trades.index, name="adverse_move")
    for coin, coin_trades in trades.groupby("coin", sort=False):
        bars = extremes[extremes["coin"] == coin] if "coin" in extremes else extremes
        if bars.empty:
            continue
        times = pd.DatetimeIndex(bars["time"])
        first = times.searchsorted(pd.DatetimeIndex(coin_trades["entry_time"]), side="right") - 1
        exit_time = coin_trades["exit_time"]
        last = times.searchsorted(pd.DatetimeIndex(exit_time.fillna(coin_trades["entry_time"])), side="right") - 1
        last = np.where(exit_time.isna().to_numpy(), len(times) - 1, last)
        covered = (first >= 0) & (last >= first)
        first, last = first[covered], last[covered]
        # reduceat over [first, last + 1) pairs; the dummy trailing element keeps last + 1 a valid index
        edges = np.column_stack([first, last + 1]).ravel()
        high = np.append(bars["high"].to_numpy(dtype=float), -np.inf)
        low = np.append(bars["low"].to_numpy(dtype=float), np.inf)
        highest = np.maximum.reduceat(high, edges)[::2]
        lowest = np.minimum.reduceat(low, edges)[::2]
        low_first = bars["low"].to_numpy(dtype=float)[first]
        high_first = bars["high"].to_numpy(dtype=float)[first]
        short = coin_trades["perp_side"].to_numpy()[covered] == -1
        moves[coin_trades.index[covered]] = np.where(short, highest / low_first - 1, 1 - lowest / high_first)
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


def trade_rows(times: pd.DatetimeIndex, trades: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Each trade's rows [first, last) in times: entry row .. exit row inclusive (an open trade runs to the end)."""
    if trades.empty:
        return np.zeros(0, dtype=int), np.zeros(0, dtype=int)
    first = times.searchsorted(pd.DatetimeIndex(trades["entry_time"]), side="left")
    still_open = trades["exit_time"].isna().to_numpy()
    last = times.searchsorted(pd.DatetimeIndex(trades["exit_time"].fillna(trades["entry_time"])), side="right")
    return first, np.where(still_open, len(times), last)


def summarise(returns: pd.Series, hourly: pd.DataFrame, trades: pd.DataFrame, *, leverage: float,
              maintenance_margin: float, adverse: pd.Series, bootstrap: bool) -> dict:
    """One period's metrics. returns/hourly are the period's rows, trades the trades to count (the caller picks
    them), adverse their worst adverse moves (index-aligned with trades). See summarise_arrays."""
    first, last = trade_rows(returns.index, trades)
    return summarise_arrays(returns.to_numpy(dtype=float),
                            {name: hourly[name].to_numpy(dtype=float) for name in COMPONENTS},
                            hourly["held"].to_numpy(),
                            margin_cost(hourly["held"].to_numpy(), hourly["r_8h"].to_numpy(dtype=float), leverage),
                            trades["hours"].to_numpy(dtype=float), trades["perp_side"].to_numpy(), first, last,
                            adverse.to_numpy(dtype=float), leverage=leverage, maintenance_margin=maintenance_margin,
                            bootstrap=bootstrap)


def summarise_arrays(values: np.ndarray, components: dict[str, np.ndarray], held: np.ndarray, margin: np.ndarray,
                     hold_hours: np.ndarray, perp_side: np.ndarray, trade_first: np.ndarray, trade_last: np.ndarray,
                     adverse_moves: np.ndarray, *, leverage: float, maintenance_margin: float, bootstrap: bool) -> dict:
    """summarise on numpy arrays (the ladder's hot path): values the period's capital returns, components and held
    and margin (margin_cost) its hourly rows, the trades as arrays with their rows [trade_first, trade_last) in
    the period.

    The six component sums and margin_pnl (the perp margin's financing cost) are on capital and add up to the
    period's total return. Two volatilities and Sharpe ratios, both annualised by HOURS_PER_YEAR: ann_vol and sharpe
    use the hourly variance as if hours were iid (sharpe_se is the HAC error of that ratio); ann_vol_lr and
    sharpe_lr use the Bartlett long-run variance at hac_lags (stats.long_run_variance, via hac_sharpe), n x the
    variance of the mean under autocorrelation, so a persistent P&L shows a larger ann_vol_lr and a smaller
    sharpe_lr. A period of fewer
    than 2 rows, or a flat one, has NaN Sharpe/SE/CI.
    bootstrap_dropped_fraction: share of bootstrap resamples without a Sharpe ratio (zero
    variance), left out of the interval; NaN unless bootstrap ran. n_adverse_unknown: trades without a known
    adverse move; worst_adverse_move is NaN if any is unknown and n_liquidated counts only the known ones.
    returns_conditional_on_survival is True when n_liquidated > 0: the period's returns assume those trades
    survived, so they are not the returns of a strategy that would have been liquidated."""
    n = len(values)
    n_trades = len(hold_hours)
    mean_hold = float(hold_hours.mean()) if n_trades else math.nan
    typical_hold = mean_hold if n_trades else 0.0
    hac_lags = max(0, min(n - 1, max(default_hac_lags(n), math.ceil(typical_hold))))
    block_length = min(n, max(default_block_length(n), math.ceil(2 * typical_hold)))
    sharpe = se = ci_low = ci_high = dropped_fraction = sharpe_lr = long_run = math.nan
    if n:
        # one pass over the lags gives the HAC error and the long-run variance (the hot path's dominant cost)
        estimate = hac_sharpe(values, hac_lags, HOURS_PER_YEAR)
        sharpe, se, long_run = estimate.sharpe, estimate.se, estimate.long_run_variance
        if long_run > 0:
            sharpe_lr = float(values.mean()) / math.sqrt(long_run) * math.sqrt(HOURS_PER_YEAR)
        if bootstrap and n >= 2:
            ci_low, ci_high, n_dropped = block_bootstrap_sharpe_ci(values, block_length, BOOTSTRAP_RESAMPLES,
                                                                       periods_per_year=HOURS_PER_YEAR)
            dropped_fraction = n_dropped / BOOTSTRAP_RESAMPLES
    cumulative = np.concatenate([[0.0], np.cumsum(values)])
    mean_return = float(values.mean()) if n else math.nan
    short_distance = liquidation_distance(leverage, maintenance_margin, -1)
    distance = np.where(perp_side == -1, short_distance, liquidation_distance(leverage, maintenance_margin, 1))
    n_liquidated = int((adverse_moves > distance).sum())
    adverse_unknown = np.isnan(adverse_moves)
    capital_per_notional = 1 + 1 / leverage
    out = {
        "ann_return": mean_return * HOURS_PER_YEAR,
        "ann_vol": float(values.std()) * math.sqrt(HOURS_PER_YEAR) if n else math.nan,
        "ann_vol_lr": math.sqrt(long_run * HOURS_PER_YEAR),
        "sharpe": sharpe, "sharpe_lr": sharpe_lr, "sharpe_se": se, "sharpe_ci_low": ci_low, "sharpe_ci_high": ci_high,
        "bootstrap_dropped_fraction": dropped_fraction, "hac_lags": hac_lags, "block_length": block_length,
        "max_drawdown": float((np.maximum.accumulate(cumulative) - cumulative).max()),
        "n_trades": n_trades, "mean_hold_hours": mean_hold,
        "p90_hold_hours": percentile(list(hold_hours), 90) if n_trades else math.nan,
        "longest_hold_hours": float(hold_hours.max()) if n_trades else math.nan,
        "worst_trade": float((cumulative[trade_last] - cumulative[trade_first]).min()) if n_trades else 0.0,
        "time_in_trade": float((held != 0).mean()) if n else math.nan,
        **{name: float(components[name].sum()) / capital_per_notional for name in COMPONENTS},
        "margin_pnl": -float(margin.sum()) / capital_per_notional,
        "liquidation_distance": short_distance,
        "worst_adverse_move": (math.nan if adverse_unknown.any() else float(adverse_moves.max())) if n_trades else 0.0,
        "n_liquidated": n_liquidated,
        "returns_conditional_on_survival": n_liquidated > 0,
        "n_adverse_unknown": int(adverse_unknown.sum()),
    }
    for capital in CAPITALS_USD:
        label = f"{capital // 1000}k"
        out[f"pnl_usd_{label}"] = float(values.sum()) * capital
        out[f"ann_pnl_usd_{label}"] = mean_return * HOURS_PER_YEAR * capital
    out["leg_notional_usd_1k"] = leg_notional_usd(CAPITALS_USD[0], leverage)
    return out
