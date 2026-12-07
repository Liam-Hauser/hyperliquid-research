import numpy as np
import pandas as pd
import pytest

from research.perp_arb.funding_function import (
    annualise_8h,
    check_funding_records,
    cost_band,
    deviation,
    entry_threshold,
    fair_value,
    funding_rate_hourly,
    funding_regimes,
    implied_premium,
    rate_8h_from_annual,
)

ABS = 1e-12


def test_funding_rate_hourly_current_regime():
    assert funding_rate_hourly(0.0003778) == pytest.approx(1.25e-05, abs=ABS)
    assert funding_rate_hourly(0.001) == pytest.approx(6.25e-05, abs=ABS)
    out = funding_rate_hourly(np.array([0.0003778, 0.001]))
    assert out == pytest.approx([1.25e-05, 6.25e-05], abs=ABS)


def test_implied_premium_point_is_a_degenerate_band():
    assert implied_premium(0.0) == (pytest.approx(-5e-4, abs=ABS), pytest.approx(-5e-4, abs=ABS))
    for r_annual, x_star in ((0.10, 0.10 / 1095 - 5e-4), (0.15, 0.15 / 1095 + 5e-4)):
        low, high = implied_premium(rate_8h_from_annual(r_annual))
        assert low == high == pytest.approx(x_star, abs=ABS)


def test_implied_premium_band_at_interest():
    # 0.1095/1095 is not bit-exactly 1e-4 in float; it must still be the Prop. 2 band.
    lo, hi = implied_premium(rate_8h_from_annual(0.1095))
    assert (lo, hi) == (pytest.approx(-4e-4, abs=ABS), pytest.approx(6e-4, abs=ABS))


def test_phi_of_implied_premium_returns_r():
    for r in [0.0, 0.10 / 1095, 0.15 / 1095]:
        assert 8 * funding_rate_hourly(implied_premium(r)[0]) == pytest.approx(r, abs=ABS)


def test_phi_is_flat_across_the_band_at_interest():
    r = rate_8h_from_annual(0.1095)
    lo, hi = implied_premium(r)
    for p in (lo, 0.5 * (lo + hi), hi):
        assert 8 * funding_rate_hourly(p) == pytest.approx(r, abs=ABS)


def test_fair_value():
    assert fair_value(100.0, 0.0) == (pytest.approx(99.95, abs=ABS), pytest.approx(99.95, abs=ABS))
    low, high = fair_value(100.0, 1e-4)
    assert (low, high) == (pytest.approx(99.96, abs=ABS), pytest.approx(100.06, abs=ABS))


def test_cost_band():
    low, high = cost_band(100.0, 0.0, 0.001)
    assert (low, high) == (pytest.approx(99.85, abs=ABS), pytest.approx(100.05, abs=ABS))


def test_cost_band_at_interest_uses_the_whole_premium_band():
    low, high = cost_band(100.0, rate_8h_from_annual(0.1095), 0.001)
    assert (low, high) == (pytest.approx(99.86, abs=ABS), pytest.approx(100.16, abs=ABS))


def test_deviation_point_and_band():
    assert deviation(0.0003778, 0.0) == pytest.approx(0.0008778, abs=ABS)
    out = deviation(np.array([0.0007, -0.0005, 0.0002]), 1e-4)
    assert out == pytest.approx([1e-4, -1e-4, 0.0], abs=ABS)
    assert annualise_8h(0.0008778) == pytest.approx(0.961191, abs=1e-6)


def test_deviation_band_branch_for_float_interest_and_series_r():
    r = rate_8h_from_annual(0.1095)
    assert deviation(0.0007, r) == pytest.approx(1e-4, abs=ABS)
    mixed = deviation(pd.Series([0.0007, 0.0007]), np.array([r, 0.0]))
    assert mixed == pytest.approx([1e-4, 0.0007 + 5e-4], abs=ABS)


def test_entry_threshold():
    assert entry_threshold(0.002, 1.5) == pytest.approx(0.003, abs=ABS)
    assert entry_threshold(0.002) == pytest.approx(0.002, abs=ABS)


def _records(coin, fits_pattern):
    # a current-regime row fits; a row with a wrong rate does not
    rows = []
    for hour, fits in enumerate(fits_pattern):
        rows.append({
            "time": pd.Timestamp("2026-01-01", tz="UTC") + pd.Timedelta(hours=hour),
            "coin": coin,
            "funding_rate": 1.25e-05 if fits else 9e-05,
            "premium": 0.0003778,
        })
    return rows


def test_check_funding_records_flags_old_regime():
    funding = pd.DataFrame([
        {"time": pd.Timestamp(1683849600048, unit="ms", tz="UTC"), "coin": "BTC",
         "funding_rate": -0.0006133368, "premium": -0.0009133368},
        {"time": pd.Timestamp(1683849600048, unit="ms", tz="UTC") + pd.Timedelta(hours=1), "coin": "BTC",
         "funding_rate": 0.0000125, "premium": 0.0003778},
    ])
    checked = check_funding_records(funding)
    assert checked["fits"].tolist() == [False, True]
    assert checked["fits_legacy"].tolist() == [True, False]
    assert checked["regime_id"].tolist() == [0, 1]
    assert checked["expected_rate"].iloc[0] == pytest.approx(-5.16671e-05, abs=1e-10)


def test_regime_ids_per_coin():
    funding = pd.DataFrame(_records("ETH", [True, True]) + _records("BTC", [False, False, True, True, False]))
    checked = check_funding_records(funding)
    assert checked["coin"].tolist() == ["BTC"] * 5 + ["ETH"] * 2
    assert checked.loc[checked["coin"] == "BTC", "regime_id"].tolist() == [0, 0, 1, 1, 2]
    assert checked.loc[checked["coin"] == "ETH", "regime_id"].tolist() == [0, 0]
    regimes = funding_regimes(checked)
    assert len(regimes) == 4
    btc_1 = regimes[(regimes["coin"] == "BTC") & (regimes["regime_id"] == 1)].iloc[0]
    assert btc_1["hours"] == 2 and bool(btc_1["fits"])
    assert btc_1["start"] == pd.Timestamp("2026-01-01 02:00", tz="UTC")
    assert btc_1["end"] == pd.Timestamp("2026-01-01 03:00", tz="UTC")
    assert btc_1["legacy_share"] == 0.0


def _single_record(premium, rate):
    return pd.DataFrame([{"time": pd.Timestamp("2026-01-01", tz="UTC"), "coin": "BTC",
                          "funding_rate": rate, "premium": premium}])


@pytest.mark.parametrize("rate", [-5.1667e-05, -5.16671e-05])
def test_check_funding_records_accepts_both_roundings_of_an_exact_tie(rate):
    # Phi_h(-0.0009133364) = -5.166705e-05 exactly: half a 1e-10 quantum from either 10-decimal rate.
    checked = check_funding_records(_single_record(-0.0009133364, rate))
    assert checked["fits"].tolist() == [True]


def test_check_funding_records_rejects_a_one_quantum_mismatch():
    checked = check_funding_records(_single_record(0.0003778, 1.25e-05 + 1e-10))
    assert checked["fits"].tolist() == [False]
