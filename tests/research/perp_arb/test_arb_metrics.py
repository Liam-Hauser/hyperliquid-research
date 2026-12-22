import math

import numpy as np
import pandas as pd
import pytest
from arb_fakes import hourly_rows

from research.perp_arb.accounting import COMPONENTS, TRADE_COLUMNS
from research.perp_arb.metrics import (
    HOURS_PER_YEAR,
    PerpBars,
    capital_returns,
    leg_notional_usd,
    leverage_not_run_reason,
    liquidation_distance,
    margin_cost,
    period_masks,
    summarise_arrays,
    worst_adverse_moves,
)

NO_TRADES = pd.DataFrame(columns=TRADE_COLUMNS)


def trade_rows(*specs) -> pd.DataFrame:
    """specs: (perp_side, entry, exit, hours, total); exit None = open at the end."""
    rows = [{"coin": "BTC", "perp_side": side, "entry_time": pd.Timestamp(entry, tz="UTC"),
             "exit_time": pd.NaT if exit_ is None else pd.Timestamp(exit_, tz="UTC"), "hours": float(hours),
             "convergence_pnl": 0.0, "funding_pnl": 0.0, "rate_pnl": 0.0, "borrow_pnl": 0.0, "fee_pnl": 0.0,
             "spread_pnl": 0.0, "total": total, "open_at_end": exit_ is None, "closed_at_gap": False}
            for side, entry, exit_, hours, total in specs]
    return pd.DataFrame(rows, columns=TRADE_COLUMNS)


def epoch_ms(times) -> np.ndarray:
    return pd.DatetimeIndex(times).as_unit("ms").asi8


def returns_of(hourly: pd.DataFrame, leverage: float) -> np.ndarray:
    margin = margin_cost(hourly["held"].to_numpy(), hourly["r_8h"].to_numpy(dtype=float), leverage)
    return capital_returns(hourly["total"].to_numpy(), margin, leverage)


def adverse_of(trades: pd.DataFrame, bars: pd.DataFrame) -> np.ndarray:
    """worst_adverse_moves of a trades frame over a bars frame (time, high, low)."""
    still_open = trades["exit_time"].isna().to_numpy()
    return worst_adverse_moves(PerpBars.from_frame(bars), epoch_ms(trades["entry_time"]),
                               epoch_ms(trades["exit_time"].fillna(trades["entry_time"])), still_open,
                               trades["perp_side"].to_numpy())


def summary_of(totals, held=None, trades=NO_TRADES, *, bootstrap=False, leverage=2.0, adverse=None, **hourly_args):
    """summarise_arrays of the whole hourly frame at one leverage, as Python scalars; the trades' rows are found
    from their times."""
    hourly = hourly_rows(totals, held, **hourly_args)
    trade_rows_of = trade_row_ranges(hourly, trades)
    adverse = np.zeros(len(trades)) if adverse is None else adverse
    return one_leverage(summarise_hourly(hourly, trades, trade_rows_of, adverse, (leverage,), bootstrap))


def trade_row_ranges(hourly: pd.DataFrame, trades: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Each trade's hourly rows [first, last), found from its times."""
    hour_ms = epoch_ms(hourly["time"])
    first = hour_ms.searchsorted(epoch_ms(trades["entry_time"]), side="left")
    last = np.where(trades["exit_time"].isna().to_numpy(), len(hour_ms),
                    hour_ms.searchsorted(epoch_ms(trades["exit_time"].fillna(trades["entry_time"])), side="right"))
    return first, last


def summarise_hourly(hourly, trades, trade_rows_of, adverse, leverages, bootstrap) -> dict:
    """summarise_arrays of a whole hourly frame at several leverages (one returns and margin row each)."""
    held = hourly["held"].to_numpy()
    r_8h = hourly["r_8h"].to_numpy(dtype=float)
    leverage_column = np.array(leverages, dtype=float)[:, np.newaxis]
    margin = margin_cost(held, r_8h, leverage_column)
    returns = capital_returns(hourly["total"].to_numpy(), margin, leverage_column)
    components = {name: hourly[name].to_numpy(dtype=float) for name in COMPONENTS}
    return summarise_arrays(returns, components, held, margin, trades["hours"].to_numpy(dtype=float),
                            trades["perp_side"].to_numpy(), *trade_rows_of, adverse, leverages=np.asarray(leverages, dtype=float),
                            maintenance_margin=0.0125, bootstrap=bootstrap)


def one_leverage(metrics: dict) -> dict:
    """A summarise_arrays result of one leverage as Python scalars (a metric is per leverage or shared)."""
    return {name: np.asarray(value).reshape(-1)[0].item() for name, value in metrics.items()}


def test_summarise_arrays_of_several_leverages_equals_each_leverage_alone():
    rng = np.random.default_rng(5)
    held = np.repeat([0, -1, -1, 0, 1, 1, 1, 0] * 25, 2)
    hourly = hourly_rows(rng.normal(1e-4, 1e-3, len(held)).tolist(), held.tolist(), r_8h=0.0008)
    trades = trade_rows((-1, "2025-01-01 02:00", "2025-01-01 06:00", 4, 0.0),
                        (1, "2025-01-01 08:00", "2025-01-01 14:00", 6, 0.0), (1, "2025-01-17 08:00", None, 3, 0.0))
    rows_of, adverse = trade_row_ranges(hourly, trades), np.array([0.35, 0.2, np.nan])
    leverages = (1, 2, 3, 5)
    batched = summarise_hourly(hourly, trades, rows_of, adverse, leverages, bootstrap=True)
    assert batched.keys() == summary_of([0.0]).keys()
    for k, leverage in enumerate(leverages):
        alone = one_leverage(summarise_hourly(hourly, trades, rows_of, adverse, (leverage,), bootstrap=True))
        row = {name: np.asarray(value).reshape(-1)[k if np.ndim(value) else 0].item()
               for name, value in batched.items()}
        hac = ("sharpe_se", "ann_vol_lr", "sharpe_lr")      # Bartlett sums of 2 rows and of 8 may round differently
        assert {name: row[name] for name in row if name not in hac} == pytest.approx(
            {name: alone[name] for name in alone if name not in hac}, rel=0, abs=0, nan_ok=True), leverage
        assert [row[name] for name in hac] == pytest.approx([alone[name] for name in hac], rel=1e-12), leverage
    # liquidation distances short .98 .48 .32 .19, long 1 .49 .33 .19
    assert batched["n_liquidated"].tolist() == [0, 0, 1, 2]


def test_capital_returns():
    hourly = hourly_rows([0.003, 0.0], [-1, 0], r_8h=0.0008)
    assert returns_of(hourly, 2).tolist() == pytest.approx([(0.003 - 0.00005) / 1.5, 0.0])


def test_capital_returns_exit_row():
    hourly = hourly_rows([0.0, -0.0011], [-1, 0])
    assert returns_of(hourly, 2).tolist() == pytest.approx([0.0, -0.0011 / 1.5])


def test_liquidation_distance():
    assert liquidation_distance(5, 0.0125, -1) == pytest.approx(0.18518519)
    assert liquidation_distance(5, 0.0125, 1) == pytest.approx(0.18987342)
    assert liquidation_distance(1, 0.0125, -1) == pytest.approx(0.97530864)
    with pytest.raises(ValueError):
        liquidation_distance(5, 0.0125, 0)
    for leverage in (80, 100):  # 1/L <= m: liquidated on entry
        with pytest.raises(ValueError):
            liquidation_distance(leverage, 0.0125, -1)


def test_leverage_not_run_reason():
    assert leverage_not_run_reason(5, 40, 0.0125) is None
    assert leverage_not_run_reason(40, 40, 0.0125) is None
    assert leverage_not_run_reason(50, 40, 0.0125) == "leverage above maxLeverage 40"
    # a margin above 1/L (a higher margin tier than 1/(2 maxLeverage)) is liquidated on entry, never a crash later
    assert (leverage_not_run_reason(40, 50, 0.03)
            == "leverage 40 is liquidated on entry: 1/leverage <= maintenance margin 0.03")


def daily_bars():
    return pd.DataFrame({"time": pd.to_datetime(["2025-01-01", "2025-01-02"], utc=True), "open": [100.0, 103.0],
                         "high": [104.0, 110.0], "low": [99.0, 101.0], "close": [103.0, 105.0]})


def test_worst_adverse_moves_daily():
    trades = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0),
                        (1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0))
    moves = adverse_of(trades, daily_bars())
    # reference = the first bar's adverse extreme: short 110/99 - 1, long 1 - 99/104 (the second bar's low is 101)
    assert moves.tolist() == pytest.approx([110 / 99 - 1, 1 - 99 / 104])


def test_worst_adverse_moves_open_trade_runs_to_last_bar_and_uncovered_is_nan():
    trades = trade_rows((-1, "2025-01-01 10:00", None, 5, 0.0), (-1, "2024-12-31 10:00", "2025-01-01 05:00", 19, 0.0))
    moves = adverse_of(trades, daily_bars())
    assert moves[0] == pytest.approx(110 / 99 - 1)
    assert math.isnan(moves[1])


def test_worst_adverse_moves_no_trades_and_no_bars():
    assert adverse_of(NO_TRADES, daily_bars()).size == 0
    trades = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0))
    assert math.isnan(adverse_of(trades, daily_bars().iloc[:0])[0])


def test_perp_bars_reject_several_coins_and_unordered_times():
    bars = daily_bars().assign(coin="BTC")
    assert len(PerpBars.from_frame(bars)) == len(bars)
    with pytest.raises(ValueError, match="one coin"):
        PerpBars.from_frame(pd.concat([bars, bars.assign(coin="ETH")], ignore_index=True))
    with pytest.raises(ValueError, match="increasing"):
        PerpBars.from_frame(bars.iloc[::-1])


def test_liquidation_count_uses_each_trades_own_side():
    trades = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0),
                        (1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0))
    adverse = adverse_of(trades, daily_bars())
    totals = [0.0] * 3
    liquidated = summary_of(totals, trades=trades, adverse=adverse, leverage=10)
    assert liquidated["n_liquidated"] == 1  # short 0.111 > 0.0864
    # its returns assume the liquidated trade survived: flagged, never a clean-looking cell
    assert liquidated["returns_conditional_on_survival"] is True
    survived = summary_of(totals, trades=trades, adverse=adverse, leverage=5)
    assert survived["n_liquidated"] == 0 and survived["returns_conditional_on_survival"] is False
    assert summary_of(totals, trades=trades, adverse=adverse, leverage=5)["n_adverse_unknown"] == 0
    assert summary_of(totals, trades=trades, adverse=adverse, leverage=5)["liquidation_distance"] == pytest.approx(0.18518519)


def test_unknown_adverse_moves_are_visible_not_hidden():
    trades = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0),
                        (-1, "2024-12-31 10:00", "2025-01-01 05:00", 19, 0.0))
    adverse = adverse_of(trades, daily_bars())  # [0.111, nan]
    out = summary_of([0.0] * 3, trades=trades, adverse=adverse, leverage=10)
    assert out["n_adverse_unknown"] == 1 and out["n_liquidated"] == 1
    assert math.isnan(out["worst_adverse_move"])
    out = summary_of([0.0] * 3, trades=trades, adverse=adverse_of(trades, daily_bars().iloc[:0]))
    assert out["n_adverse_unknown"] == 2 and out["n_liquidated"] == 0 and math.isnan(out["worst_adverse_move"])


def test_period_masks_split():
    times = pd.date_range("2025-05-31 22:00", periods=4, freq="h", tz="UTC")
    masks = period_masks(times, np.array([0, 0, 1, 1]), overlap_start=pd.Timestamp("2025-06-01 00:00", tz="UTC"))
    counts = {name: int(mask.sum()) for name, mask in masks.items()}
    assert counts == {"full": 4, "in_sample": 2, "out_of_sample": 2, "year_2025": 4, "regime_0": 2, "regime_1": 2,
                      "overlap": 2}
    assert "overlap" not in period_masks(times, np.zeros(4, dtype=int))


def test_summarise_drawdown_and_annualisation():
    # leverage 1: capital is 2 per unit notional, so totals are twice the returns
    assert summary_of([0.002, -0.004, 0.001], leverage=1)["max_drawdown"] == pytest.approx(0.002)
    flat_then_gain = summary_of([0, 0, 0, 0.0008], leverage=1)
    assert flat_then_gain["ann_return"] == pytest.approx(0.876)
    assert flat_then_gain["pnl_usd_1k"] == pytest.approx(0.4)
    assert flat_then_gain["ann_pnl_usd_10k"] == pytest.approx(8760.0)


def test_long_run_vol_and_sharpe_see_autocorrelation():
    # AR(1) with phi 0.8: the long-run variance is about sigma^2 (1 + phi)/(1 - phi) = 9 sigma^2 (less with finite
    # Bartlett lags), so the long-run vol is larger and the long-run Sharpe smaller than the iid figures
    rng = np.random.default_rng(11)
    totals = np.empty(2000)
    totals[0] = 0.0
    for t in range(1, 2000):
        totals[t] = 0.8 * totals[t - 1] + rng.normal(0, 0.001)
    totals += 0.0002
    out = summary_of(totals.tolist(), leverage=1)
    assert out["ann_vol_lr"] > 1.5 * out["ann_vol"]
    assert 0 < out["sharpe_lr"] < out["sharpe"] / 1.5
    # both long-run figures come from the same variance: sharpe_lr x ann_vol_lr = ann_return
    assert out["sharpe_lr"] * out["ann_vol_lr"] == pytest.approx(out["ann_return"], rel=1e-12)
    returns = totals / 2                     # capital 2 per unit notional at leverage 1
    lags = out["hac_lags"]
    centered = returns - returns.mean()
    long_run = (centered @ centered + 2 * sum((1 - j / (lags + 1)) * (centered[j:] @ centered[:-j])
                                              for j in range(1, lags + 1))) / len(returns)
    assert out["ann_vol_lr"] == pytest.approx(math.sqrt(long_run * HOURS_PER_YEAR), rel=1e-9)


def test_long_run_figures_of_a_flat_or_short_period_are_nan():
    for totals in ([0.0] * 5, [0.001]):
        out = summary_of(totals)
        assert math.isnan(out["sharpe_lr"])
    assert summary_of([0.0] * 5)["ann_vol_lr"] == 0


def test_summarise_drawdown_peak_includes_the_start():
    assert summary_of([-0.002, -0.002], leverage=1)["max_drawdown"] == pytest.approx(0.002)


def test_summarise_no_trades_is_nan_not_error():
    out = summary_of([0.0] * 50, bootstrap=True)
    assert out["n_trades"] == 0
    assert all(math.isnan(out[key]) for key in ("sharpe", "sharpe_se", "sharpe_ci_low", "sharpe_ci_high",
                                                "mean_hold_hours", "p90_hold_hours", "longest_hold_hours"))
    assert out["max_drawdown"] == 0 and out["worst_trade"] == 0 and out["n_liquidated"] == 0
    assert out["time_in_trade"] == 0 and out["pnl_usd_1k"] == 0
    assert out["hac_lags"] >= 0 and 1 <= out["block_length"] <= 50


def test_summarise_short_period_does_not_raise():
    for n in (0, 1):
        out = summary_of([0.001] * n, bootstrap=True)
        assert all(math.isnan(out[key]) for key in ("sharpe", "sharpe_se", "sharpe_ci_low", "sharpe_ci_high"))
        assert out["n_trades"] == 0


def test_summarise_trade_statistics_and_windows():
    rng = np.random.default_rng(3)
    totals = rng.normal(0.0002, 0.001, 400)
    held = np.zeros(400, dtype=int)
    held[10:30] = -1
    trades = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 06:00", 20, 0.01),
                        (-1, "2025-01-05 00:00", "2025-01-05 04:00", 4, -0.02),
                        (1, "2025-01-10 00:00", None, 10, 0.0))
    out = summary_of(totals, held, trades, bootstrap=True, leverage=2)
    assert out["n_trades"] == 3 and out["longest_hold_hours"] == 20
    assert out["mean_hold_hours"] == pytest.approx(34 / 3) and out["p90_hold_hours"] == 20
    assert out["time_in_trade"] == pytest.approx(20 / 400)
    # worst trade is the sum of the capital returns over its own rows [entry, exit]
    hourly = hourly_rows(totals, held)
    returns = pd.Series(returns_of(hourly, 2), index=pd.DatetimeIndex(hourly["time"]))
    window = returns[pd.Timestamp("2025-01-05 00:00", tz="UTC"):pd.Timestamp("2025-01-05 04:00", tz="UTC")]
    assert out["worst_trade"] == pytest.approx(min(window.sum(), returns[trades["entry_time"][0]:trades["exit_time"][0]].sum(),
                                                   returns[trades["entry_time"][2]:].sum()))
    assert out["hac_lags"] == 12  # ceil(mean hold 11.33) beats the default rule
    assert out["block_length"] == 23  # ceil(2 x 11.33) beats n^(1/3) = 7
    assert out["sharpe_ci_low"] < out["sharpe"] < out["sharpe_ci_high"]
    assert 0 <= out["bootstrap_dropped_fraction"] < 1
    assert math.isnan(summary_of(totals, held, trades, bootstrap=False)["sharpe_ci_low"])
    assert math.isnan(summary_of(totals, held, trades, bootstrap=False)["bootstrap_dropped_fraction"])


def test_summarise_clamps_windows_to_a_short_period():
    trades = trade_rows((-1, "2025-01-01 00:00", "2025-01-01 05:00", 500, 0.0))
    out = summary_of([0.001, -0.0005, 0.002, 0.0, 0.001], trades=trades, bootstrap=True)
    assert out["hac_lags"] == 4 and out["block_length"] == 5
    assert math.isfinite(out["sharpe"])


def test_leg_notional():
    assert leg_notional_usd(1000, 1) == 500
    assert leg_notional_usd(1000, 3) == pytest.approx(750)
    assert summary_of([0.0] * 3, leverage=1)["leg_notional_usd_1k"] == 500


def test_components_are_on_capital_and_add_up_to_the_period_return():
    hourly = hourly_rows([0.0] * 4, [0, -1, 1, 0], r_8h=0.0008)
    hourly["funding_pnl"] = [0.0, 0.001, 0.002, 0.0]
    hourly["fee_pnl"] = [0.0, -0.0003, -0.0003, 0.0]
    hourly["convergence_pnl"] = [0.0, 0.0, 0.0005, -0.0004]
    hourly["total"] = hourly[COMPONENTS].sum(axis=1)
    out = one_leverage(summarise_hourly(hourly, NO_TRADES, (np.zeros(0, dtype=int), np.zeros(0, dtype=int)),
                                        np.zeros(0), (3,), bootstrap=False))
    capital = 1 + 1 / 3
    assert out["funding_pnl"] == pytest.approx(0.003 / capital) and out["fee_pnl"] == pytest.approx(-0.0006 / capital)
    assert out["margin_pnl"] == pytest.approx(-2 * 0.0008 / 8 / 3 / capital)
    assert sum(out[name] for name in (*COMPONENTS, "margin_pnl")) == pytest.approx(returns_of(hourly, 3).sum())
    assert out["pnl_usd_1k"] == pytest.approx(1000 * returns_of(hourly, 3).sum())
