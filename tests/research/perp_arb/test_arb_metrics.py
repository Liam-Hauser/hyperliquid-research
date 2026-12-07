import math

import numpy as np
import pandas as pd
import pytest

from research.perp_arb.accounting import COMPONENTS, TRADE_COLUMNS
from research.perp_arb.metrics import (leg_notional_usd, liquidation_distance, period_masks, summarise,
                                       capital_returns, worst_adverse_moves)
from arb_fakes import hourly_rows

NO_TRADES = pd.DataFrame(columns=TRADE_COLUMNS)


def trade_rows(*specs) -> pd.DataFrame:
    """specs: (perp_side, entry, exit, hours, total); exit None = open at the end."""
    rows = [{"coin": "BTC", "perp_side": side, "entry_time": pd.Timestamp(entry, tz="UTC"),
             "exit_time": pd.NaT if exit_ is None else pd.Timestamp(exit_, tz="UTC"), "hours": float(hours),
             "convergence_pnl": 0.0, "funding_pnl": 0.0, "rate_pnl": 0.0, "borrow_pnl": 0.0, "fee_pnl": 0.0,
             "spread_pnl": 0.0, "total": total, "open_at_end": exit_ is None, "closed_at_gap": False}
            for side, entry, exit_, hours, total in specs]
    return pd.DataFrame(rows, columns=TRADE_COLUMNS)


def summary_of(totals, held=None, trades=NO_TRADES, *, bootstrap=False, leverage=2.0, adverse=None, **hourly_args):
    hourly = hourly_rows(totals, held, **hourly_args)
    adverse = pd.Series(np.zeros(len(trades)), index=trades.index) if adverse is None else adverse
    return summarise(capital_returns(hourly, leverage), hourly, trades, leverage=leverage, maintenance_margin=0.0125,
                     adverse=adverse, bootstrap=bootstrap)


def test_capital_returns():
    hourly = hourly_rows([0.003, 0.0], [-1, 0], r_8h=0.0008)
    assert capital_returns(hourly, 2).tolist() == pytest.approx([(0.003 - 0.00005) / 1.5, 0.0])
    assert capital_returns(hourly, 2).index.equals(pd.DatetimeIndex(hourly["time"]))


def test_capital_returns_exit_row():
    hourly = hourly_rows([0.0, -0.0011], [-1, 0])
    assert capital_returns(hourly, 2).tolist() == pytest.approx([0.0, -0.0011 / 1.5])


def test_liquidation_distance():
    assert liquidation_distance(5, 0.0125, -1) == pytest.approx(0.18518519)
    assert liquidation_distance(5, 0.0125, 1) == pytest.approx(0.18987342)
    assert liquidation_distance(1, 0.0125, -1) == pytest.approx(0.97530864)
    with pytest.raises(ValueError):
        liquidation_distance(5, 0.0125, 0)
    for leverage in (80, 100):  # 1/L <= m: liquidated on entry
        with pytest.raises(ValueError):
            liquidation_distance(leverage, 0.0125, -1)


def daily_bars():
    return pd.DataFrame({"time": pd.to_datetime(["2025-01-01", "2025-01-02"], utc=True), "open": [100.0, 103.0],
                         "high": [104.0, 110.0], "low": [99.0, 101.0], "close": [103.0, 105.0]})


def test_worst_adverse_moves_daily():
    trades = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0),
                        (1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0))
    moves = worst_adverse_moves(trades, daily_bars())
    # reference = the first bar's adverse extreme: short 110/99 - 1, long 1 - 99/104 (the second bar's low is 101)
    assert moves.tolist() == pytest.approx([110 / 99 - 1, 1 - 99 / 104])
    assert moves.index.equals(trades.index)


def test_worst_adverse_moves_open_trade_runs_to_last_bar_and_uncovered_is_nan():
    trades = trade_rows((-1, "2025-01-01 10:00", None, 5, 0.0), (-1, "2024-12-31 10:00", "2025-01-01 05:00", 19, 0.0))
    moves = worst_adverse_moves(trades, daily_bars())
    assert moves[0] == pytest.approx(110 / 99 - 1)
    assert math.isnan(moves[1])


def test_worst_adverse_moves_no_trades_and_coin_filter():
    assert worst_adverse_moves(NO_TRADES, daily_bars()).empty
    bars = pd.concat([daily_bars().assign(coin="BTC"), daily_bars().assign(coin="ETH", high=[200.0, 300.0])])
    trades = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0))
    assert worst_adverse_moves(trades, bars)[0] == pytest.approx(110 / 99 - 1)
    other_coin = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0)).assign(coin="SOL")
    assert math.isnan(worst_adverse_moves(other_coin, bars)[0])


def test_liquidation_count_uses_each_trades_own_side():
    trades = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0),
                        (1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0))
    adverse = worst_adverse_moves(trades, daily_bars())
    totals = [0.0] * 3
    assert summary_of(totals, trades=trades, adverse=adverse, leverage=10)["n_liquidated"] == 1  # short 0.111 > 0.0864
    assert summary_of(totals, trades=trades, adverse=adverse, leverage=5)["n_liquidated"] == 0
    assert summary_of(totals, trades=trades, adverse=adverse, leverage=5)["n_adverse_unknown"] == 0
    assert summary_of(totals, trades=trades, adverse=adverse, leverage=5)["liquidation_distance"] == pytest.approx(0.18518519)


def test_unknown_adverse_moves_are_visible_not_hidden():
    trades = trade_rows((-1, "2025-01-01 10:00", "2025-01-02 05:00", 19, 0.0),
                        (-1, "2024-12-31 10:00", "2025-01-01 05:00", 19, 0.0))
    adverse = worst_adverse_moves(trades, daily_bars())  # [0.111, nan]
    out = summary_of([0.0] * 3, trades=trades, adverse=adverse, leverage=10)
    assert out["n_adverse_unknown"] == 1 and out["n_liquidated"] == 1
    assert math.isnan(out["worst_adverse_move"])
    uncovered = trades.assign(coin="SOL")
    out = summary_of([0.0] * 3, trades=uncovered, adverse=worst_adverse_moves(uncovered, daily_bars().assign(coin="BTC")))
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
    returns = capital_returns(hourly, 2)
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
    assert summary_of([0.0] * 3, leverage=1)["meets_min_order_1k"] is True
    assert summary_of([0.0] * 3, leverage=1)["leg_notional_usd_1k"] == 500
    assert summary_of([0.0] * 3, leverage=1e-3)["meets_min_order_1k"] is False


def test_components_are_on_capital_and_add_up_to_the_period_return():
    hourly = hourly_rows([0.0] * 4, [0, -1, 1, 0], r_8h=0.0008)
    hourly["funding_pnl"] = [0.0, 0.001, 0.002, 0.0]
    hourly["fee_pnl"] = [0.0, -0.0003, -0.0003, 0.0]
    hourly["convergence_pnl"] = [0.0, 0.0, 0.0005, -0.0004]
    hourly["total"] = hourly[COMPONENTS].sum(axis=1)
    out = summarise(capital_returns(hourly, 3), hourly, NO_TRADES, leverage=3, maintenance_margin=0.0125,
                    adverse=pd.Series(dtype=float), bootstrap=False)
    capital = 1 + 1 / 3
    assert out["funding_pnl"] == pytest.approx(0.003 / capital) and out["fee_pnl"] == pytest.approx(-0.0006 / capital)
    assert out["margin_pnl"] == pytest.approx(-2 * 0.0008 / 8 / 3 / capital)
    assert sum(out[name] for name in (*COMPONENTS, "margin_pnl")) == pytest.approx(capital_returns(hourly, 3).sum())
    assert out["pnl_usd_1k"] == pytest.approx(1000 * capital_returns(hourly, 3).sum())
