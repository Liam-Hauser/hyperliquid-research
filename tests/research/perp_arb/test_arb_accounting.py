"""Two-leg P&L tests, every value hand-computed (q_h = held[h], q_{h-1} the previous row, row 0 has q_{-1} = 0).

convergence_h = q_{h-1}(p_h - p_{h-1}); funding_h = -q_h Phi_h; rate_h = -r_8h / 8 if q_h = -1 else 0; fee_h = -|q_h - q_{h-1}| fee.
"""
import numpy as np
import pandas as pd
import pytest
from arb_fakes import market_frame

from research.perp_arb.accounting import (
    COMPONENTS,
    HOURLY_COLUMNS,
    TRADE_COLUMNS,
    hourly_arrays,
    hourly_frame,
    market_arrays,
    trade_arrays,
    trades_frame,
)

PNL_COLUMNS = ["convergence_pnl", "funding_pnl", "rate_pnl", "borrow_pnl", "fee_pnl", "spread_pnl", "total"]


def hourly_pnl(frame, held, fee_per_fill, *, marks="premium", **options) -> pd.DataFrame:
    """One coin's frame through the ladder's path: market_arrays -> hourly_arrays -> hourly_frame."""
    market = market_arrays(frame, marks)
    return hourly_frame(market, hourly_arrays(market, held, fee_per_fill, **options))


def trades_from_hourly(hourly: pd.DataFrame) -> pd.DataFrame:
    """The ladder's trade_arrays -> trades_frame on an hourly_pnl frame."""
    times = pd.DatetimeIndex(hourly["time"])
    arrays = {name: hourly[name].to_numpy() for name in ("held", "gap", *COMPONENTS)}
    return trades_frame(times, str(hourly["coin"].iloc[0]), trade_arrays(arrays, times.as_unit("ms").asi8))


def one_trade_case():
    """held [0,0,-1,-1,-1,0]; premium [.0013,.0043,.0033,.0018,.0012,.0013]; Phi_h(p) per row; r_8h .0008; fee .001."""
    frame = market_frame([0.0013, 0.0043, 0.0033, 0.0018, 0.0012, 0.0013],
                         [0.0001, 0.000475, 0.00035, 0.0001625, 0.0000875, 0.0001], r_8h=0.0008)
    return hourly_pnl(frame, np.array([0, 0, -1, -1, -1, 0]), 0.001)


def test_hourly_pnl_premium_marks_hand_computed():
    """convergence: row 3 -1(.0018-.0033) = .0015; row 4 -1(.0012-.0018) = .0006; row 5 -1(.0013-.0012) = -.0001;
    rows 0-2 have q_{h-1} = 0. funding: -(-1)Phi on rows 2-4 = .00035, .0001625, .0000875.
    rate: -1 x .0008/8 = -1e-4 on rows 2-4. fee: one fill at row 2 (entry) and row 5 (exit), -.001 each.
    total = .002 + .0006 - .0003 - .002 = .0003."""
    hourly = one_trade_case()
    assert list(hourly.columns) == HOURLY_COLUMNS
    assert hourly["convergence_pnl"].to_numpy() == pytest.approx([0, 0, 0, 0.0015, 0.0006, -0.0001], abs=1e-15)
    assert hourly["funding_pnl"].to_numpy() == pytest.approx([0, 0, 0.00035, 0.0001625, 0.0000875, 0], abs=1e-15)
    assert hourly["rate_pnl"].to_numpy() == pytest.approx([0, 0, -1e-4, -1e-4, -1e-4, 0], abs=1e-15)
    assert hourly["fee_pnl"].to_numpy() == pytest.approx([0, 0, -0.001, 0, 0, -0.001], abs=1e-15)
    assert (hourly["borrow_pnl"] == 0).all() and (hourly["spread_pnl"] == 0).all()
    assert hourly["total"].sum() == pytest.approx(0.0003, abs=1e-15)
    assert not hourly["gap"].any()
    assert hourly["r_8h"].tolist() == [0.0008] * 6 and hourly["held"].tolist() == [0, 0, -1, -1, -1, 0]


def test_trades_from_hourly_one_trade():
    """Entry row 2, exit row 5: hours 3, convergence .0015 + .0006 - .0001 = .002, total .0003 (as above)."""
    trades = trades_from_hourly(one_trade_case())
    assert list(trades.columns) == TRADE_COLUMNS
    assert len(trades) == 1
    trade = trades.iloc[0]
    assert trade["perp_side"] == -1 and trade["hours"] == 3
    assert trade["entry_time"] == pd.Timestamp("2025-01-01 02:00", tz="UTC")
    assert trade["exit_time"] == pd.Timestamp("2025-01-01 05:00", tz="UTC")
    assert trade["convergence_pnl"] == pytest.approx(0.002, abs=1e-15)
    assert trade["fee_pnl"] == pytest.approx(-0.002, abs=1e-15)
    assert trade["total"] == pytest.approx(0.0003, abs=1e-15)
    assert not trade["open_at_end"] and not trade["closed_at_gap"]


def test_hourly_pnl_price_marks_two_legs():
    """held [0,-1,-1,0], entry row a = 1 (F_a = S_a = 100). Row 2: -1[(99-100)/100 - (100-100)/100] = .01 (short perp
    gains 1 %). Row 3: -1[(98-99)/100 - (99-100)/100] = -1[-.01 + .01] = 0 (both legs fall 1 % of entry).
    spread: one fill at rows 1 and 3, -(1e-4 + 5e-5) = -1.5e-4 each. fee, funding, r all 0.
    total = .01 - .0003 = .0097."""
    frame = market_frame([0.0] * 4, [0.0] * 4, perp_close=[100, 100, 99, 98], spot_close=[100, 100, 100, 99],
                         spot_half_spread=[1e-4] * 4, perp_half_spread=[5e-5] * 4)
    hourly = hourly_pnl(frame, np.array([0, -1, -1, 0]), 0.0, marks="prices")
    assert hourly["convergence_pnl"].to_numpy() == pytest.approx([0, 0, 0.01, 0.0], abs=1e-15)
    assert hourly["spread_pnl"].to_numpy() == pytest.approx([0, -1.5e-4, 0, -1.5e-4], abs=1e-15)
    assert hourly["total"].sum() == pytest.approx(0.0097, abs=1e-15)


def test_gap_contributes_zero_and_flags_trade():
    """premium [.001,.002,nan,.002], funding [0,1e-4,nan,0], held [0,-1,0,0], fee .001: row 2 is missing (not
    tradable), so the exit mark is row 1's and row 2's convergence is 0, gap True. Row 1: funding -(-1)1e-4 = 1e-4,
    fee -.001; row 2: exit fee -.001. Trade total 1e-4 - .002 = -.0019, closed_at_gap."""
    frame = market_frame([0.001, 0.002, np.nan, 0.002], [0, 1e-4, np.nan, 0])
    hourly = hourly_pnl(frame, np.array([0, -1, 0, 0]), 0.001)
    assert not hourly[PNL_COLUMNS].isna().any().any()
    assert hourly["gap"].tolist() == [False, False, True, False]
    assert hourly["convergence_pnl"].iloc[2] == 0
    trade = trades_from_hourly(hourly).iloc[0]
    assert trade["closed_at_gap"] and not trade["open_at_end"]
    assert trade["exit_time"] == pd.Timestamp("2025-01-01 02:00", tz="UTC")
    assert trade["total"] == pytest.approx(-0.0019, abs=1e-15)


def test_phi_mismatch_exit_marks_at_last_tradable_row():
    """Row 2 has a premium (.005) but is not tradable (a Phi-mismatch hour): the exit mark is row 1's, so
    convergence at row 2 is 0, not -1(.005-.002) = -.003; the row is a gap and the trade closed_at_gap."""
    frame = market_frame([0.001, 0.002, 0.005, 0.002], [0, 0, 0.001, 0], tradable=[True, True, False, True])
    hourly = hourly_pnl(frame, np.array([0, -1, 0, 0]), 0.0)
    assert hourly["convergence_pnl"].tolist() == [0, 0, 0, 0]
    assert hourly["gap"].tolist() == [False, False, True, False]
    assert trades_from_hourly(hourly)["closed_at_gap"].tolist() == [True]


def test_flip_is_an_exit_and_an_entry_at_the_same_mark():
    """held [0,-1,1,0], premium [.001,.002,.004,.003], funding [0,1e-4,2e-4,1e-4], fee .001.
    Row 1: fee -.001, funding -(-1)1e-4 = 1e-4. Row 2 (flip, 2 fills): convergence -1(.004-.002) = -.002,
    fee -.002, funding -(+1)2e-4 = -2e-4. Row 3: convergence +1(.003-.004) = -.001, fee -.001.
    Short trade (rows 1-2): -.002 + 1e-4 + (-.001 - .001) = -.0039. Long trade (rows 2-3): fee -.001 - .001,
    funding -2e-4, convergence -.001 -> -.0032. Together -.0071 = the hourly total."""
    frame = market_frame([0.001, 0.002, 0.004, 0.003], [0, 1e-4, 2e-4, 1e-4])
    hourly = hourly_pnl(frame, np.array([0, -1, 1, 0]), 0.001)
    assert hourly["fee_pnl"].to_numpy() == pytest.approx([0, -0.001, -0.002, -0.001], abs=1e-15)
    trades = trades_from_hourly(hourly)
    assert trades["perp_side"].tolist() == [-1, 1]
    assert trades["hours"].tolist() == [1, 1]
    assert trades["exit_time"].iloc[0] == trades["entry_time"].iloc[1] == pd.Timestamp("2025-01-01 02:00", tz="UTC")
    assert trades["fee_pnl"].to_numpy() == pytest.approx([-0.002, -0.002], abs=1e-15)
    assert trades["convergence_pnl"].to_numpy() == pytest.approx([-0.002, -0.001], abs=1e-15)
    assert trades["funding_pnl"].to_numpy() == pytest.approx([1e-4, -2e-4], abs=1e-15)
    assert trades["total"].to_numpy() == pytest.approx([-0.0039, -0.0032], abs=1e-15)
    assert trades["total"].sum() == pytest.approx(hourly["total"].sum(), abs=1e-15)


def test_open_at_end():
    """held [0,-1,-1], premium [.001,.002,.001], fee .001: only the entry fill is charged (-.001); convergence at
    row 2 is -1(.001-.002) = .001; no exit fee is invented, exit_time NaT, hours so far 1."""
    frame = market_frame([0.001, 0.002, 0.001], [0, 0, 0])
    trade = trades_from_hourly(hourly_pnl(frame, np.array([0, -1, -1]), 0.001)).iloc[0]
    assert trade["open_at_end"] and not trade["closed_at_gap"]
    assert pd.isna(trade["exit_time"])
    assert trade["hours"] == 1
    assert trade["fee_pnl"] == pytest.approx(-0.001, abs=1e-15)
    assert trade["convergence_pnl"] == pytest.approx(0.001, abs=1e-15)


def test_borrow_charged_on_short_spot():
    """held [0,1,1] (long perp / short spot), borrow .0008 per 8h -> -.0008/8 = -1e-4 on rows 1-2."""
    frame = market_frame([0.001] * 3, [0] * 3)
    hourly = hourly_pnl(frame, np.array([0, 1, 1]), 0.0, borrow_8h=0.0008)
    assert hourly["borrow_pnl"].to_numpy() == pytest.approx([0, -1e-4, -1e-4], abs=1e-15)


def test_rate_is_paid_on_long_spot_and_not_earned_on_short_spot():
    """r_8h .0008 -> -1e-4 per held hour for short perp / long spot; long perp / short spot earns no r (the proceeds'
    r is offset by the collateral's opportunity cost); a NaN r on a held row is a gap, never a NaN in the P&L."""
    frame = market_frame([0.001] * 4, [0] * 4, r_8h=0.0008)
    short_perp = hourly_pnl(frame, np.array([0, -1, -1, 0]), 0.0)
    long_perp = hourly_pnl(frame, np.array([0, 1, 1, 0]), 0.0)
    assert short_perp["rate_pnl"].to_numpy() == pytest.approx([0, -1e-4, -1e-4, 0], abs=1e-15)
    assert long_perp["rate_pnl"].tolist() == [0, 0, 0, 0]
    frame.loc[1, "r_8h"] = np.nan
    gapped = hourly_pnl(frame, np.array([0, 1, 1, 0]), 0.0)
    assert gapped["gap"].tolist() == [False, True, False, False] and gapped["total"].notna().all()


def test_paper_ideal_short_spot_earns_r():
    """short_spot_earns_r (L0, the paper's Table 1): long perp / short spot earns +r_8h/8 = +1e-4 per held hour;
    the long-spot side still pays -1e-4."""
    frame = market_frame([0.001] * 4, [0] * 4, r_8h=0.0008)
    long_perp = hourly_pnl(frame, np.array([0, 1, 1, 0]), 0.0, short_spot_earns_r=True)
    short_perp = hourly_pnl(frame, np.array([0, -1, -1, 0]), 0.0, short_spot_earns_r=True)
    assert long_perp["rate_pnl"].to_numpy() == pytest.approx([0, 1e-4, 1e-4, 0], abs=1e-15)
    assert short_perp["rate_pnl"].to_numpy() == pytest.approx([0, -1e-4, -1e-4, 0], abs=1e-15)


def test_never_trading_gives_empty_trades():
    frame = market_frame([0.001] * 3, [0] * 3)
    trades = trades_from_hourly(hourly_pnl(frame, np.zeros(3, dtype=np.int8), 0.001))
    assert trades.empty and list(trades.columns) == TRADE_COLUMNS


def test_rejects_a_position_on_a_non_tradable_row():
    frame = market_frame([0.001, np.nan, 0.001], [0, np.nan, 0])
    with pytest.raises(ValueError, match="non-tradable"):
        hourly_pnl(frame, np.array([0, -1, 0]), 0.0)


@pytest.mark.parametrize("fee, spreads", [
    (np.nan, {}),
    (0.001, {"spot_half_spread": [1e-4, np.nan, 1e-4], "perp_half_spread": [5e-5] * 3}),
])
def test_non_finite_cost_on_a_fill_row_raises(fee, spreads):
    """Row 1 is an entry fill; a NaN fee or half-spread there would understate cost, so it is an error."""
    frame = market_frame([0.001] * 3, [0] * 3, **spreads)
    with pytest.raises(ValueError, match="finite"):
        hourly_pnl(frame, np.array([0, -1, -1]), fee)


def test_nan_half_spread_on_a_flat_row_is_ignored():
    frame = market_frame([0.001] * 3, [0] * 3, spot_half_spread=[np.nan, 1e-4, 1e-4], perp_half_spread=[0.0] * 3)
    hourly = hourly_pnl(frame, np.array([0, -1, -1]), 0.0)
    assert hourly["spread_pnl"].to_numpy() == pytest.approx([0, -1e-4, 0], abs=1e-15)


def test_one_half_spread_column_alone_raises():
    frame = market_frame([0.001] * 3, [0] * 3, spot_half_spread=[1e-4] * 3)
    with pytest.raises(ValueError, match="both half-spread columns"):
        hourly_pnl(frame, np.array([0, -1, -1]), 0.0)


def test_several_coins_raise_in_market_arrays():
    frame = market_frame([0.001] * 3, [0] * 3)
    both = pd.concat([frame, frame.assign(coin="ETH")], ignore_index=True)
    with pytest.raises(ValueError, match="market_arrays takes one coin"):
        hourly_pnl(both, np.zeros(6, dtype=np.int8), 0.0)


def test_unordered_times_raise():
    frame = market_frame([0.001] * 3, [0] * 3).iloc[[0, 2, 1]].reset_index(drop=True)
    with pytest.raises(ValueError, match="strictly increasing"):
        hourly_pnl(frame, np.array([0, -1, -1]), 0.0)
