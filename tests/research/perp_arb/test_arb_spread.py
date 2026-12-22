import numpy as np
import pandas as pd
import pytest
from arb_fakes import trade_rows

from research.perp_arb.spread import daily_effective_spread

DAY = "2025-01-01"


def one_day(px, sides, replay=None, coin="BTC", day=DAY):
    times = [f"{day} 00:00:{k:02d}" for k in range(len(px))]
    return trade_rows(coin, times, px, sides, replay)


def test_effective_spread_eq22():
    result = daily_effective_spread(one_day([100, 101, 100, 101, 100], "BBABA"))
    assert list(result.columns) == ["coin", "day", "spread", "tick_floor", "floored", "n_trades"]
    row = result.iloc[0]
    assert row["coin"] == "BTC" and row["day"] == pd.Timestamp(DAY, tz="UTC") and row["n_trades"] == 5
    assert row["spread"] == pytest.approx(2 * np.log(1.01))
    assert row["tick_floor"] == pytest.approx(1 / 100.4)
    assert not row["floored"]


def test_effective_spread_floored_at_tick():
    row = daily_effective_spread(one_day([100, 100.5, 100.5, 100, 100], "BABAB")).iloc[0]
    assert row["spread"] == pytest.approx(0.5 / 100.2)
    assert row["tick_floor"] == pytest.approx(0.5 / 100.2)
    assert row["floored"]


def test_effective_spread_nan_cases():
    too_few = daily_effective_spread(one_day([100, 101], "BA")).iloc[0]
    assert np.isnan(too_few["spread"]) and too_few["n_trades"] == 2
    one_sided = daily_effective_spread(one_day([100, 101, 100, 101], "BBBB")).iloc[0]
    assert np.isnan(one_sided["spread"])
    no_move = daily_effective_spread(one_day([100, 100, 100, 100], "BABA")).iloc[0]
    assert np.isnan(no_move["spread"]) and np.isnan(no_move["tick_floor"]) and not no_move["floored"]


def test_effective_spread_excludes_replay_trades():
    trades = one_day([100, 101, 100, 101, 100], "BBABA", replay=[True, True, False, False, False])
    row = daily_effective_spread(trades).iloc[0]
    assert row["n_trades"] == 3
    only_replay = one_day([100, 101, 100], "BBA", replay=[True] * 3)
    assert daily_effective_spread(only_replay).empty


def test_effective_spread_per_coin_and_day():
    trades = pd.concat([one_day([100, 101, 100, 101, 100], "BBABA"),
                        one_day([100, 101, 100, 101, 100], "BBABA", day="2025-01-02"),
                        one_day([10, 11, 10, 11, 10], "BBABA", coin="@142")], ignore_index=True)
    result = daily_effective_spread(trades)
    assert result[["coin", "day"]].values.tolist() == [
        ["@142", pd.Timestamp("2025-01-01", tz="UTC")], ["BTC", pd.Timestamp("2025-01-01", tz="UTC")],
        ["BTC", pd.Timestamp("2025-01-02", tz="UTC")]]
    assert result["spread"].iloc[0] == pytest.approx(2 * np.log(1.1))


def test_effective_spread_never_pairs_trades_across_connections():
    trades = trade_rows("BTC", [f"2025-01-01 00:00:0{k}" for k in range(6)], [100, 101, 100, 200, 201, 200], "BBABBA",
                        connection_id=[1, 1, 1, 2, 2, 2])
    row = daily_effective_spread(trades).iloc[0]
    # pairs (100->101, B), (101->100, A), (200->201, B), (201->200, A); the 100->200 jump is not a pair
    assert row["spread"] == pytest.approx(np.log(1.01) + np.log(201 / 200))
    assert row["tick_floor"] == pytest.approx(1 / (902 / 6))
    assert not row["floored"] and row["n_trades"] == 6
    only_cross = trade_rows("BTC", [f"2025-01-01 00:00:0{k}" for k in range(4)], [100, 101, 200, 201], "BABA",
                            connection_id=[1, 1, 2, 3])
    assert np.isnan(daily_effective_spread(only_cross).iloc[0]["spread"])  # one valid pair left: Var(q) = 0


def test_effective_spread_orders_ties_by_trade_id():
    trades = trade_rows("BTC", [f"{DAY} 00:00:00"] * 5, [100, 101, 100, 101, 100], "BBABA").iloc[::-1]
    assert daily_effective_spread(trades).iloc[0]["spread"] == pytest.approx(2 * np.log(1.01))


def test_effective_spread_rejects_unknown_side():
    with pytest.raises(ValueError, match="side"):
        daily_effective_spread(one_day([100, 101, 100], "BXA"))


def test_effective_spread_empty_frame_keeps_columns():
    result = daily_effective_spread(trade_rows("BTC", [], [], []))
    assert result.empty and list(result.columns) == ["coin", "day", "spread", "tick_floor", "floored", "n_trades"]
