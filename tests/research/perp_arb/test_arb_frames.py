import numpy as np
import pandas as pd
import pytest
from arb_fakes import FakeClient, candle, funding_frame_rows, hourly_candles, market_frame, trade_rows

from research.perp_arb import frames
from research.perp_arb.frames import (
    FRAME_COLUMNS,
    daily_extremes,
    excluded_hour_counts,
    executable_base,
    funding_base,
    load_checked_funding,
    load_rate_csv,
    maintenance_margin,
    max_leverages,
    measured_spreads,
    rate_on_grid,
    with_assumed_half_spread,
    with_rate,
)

PREMIUM = 0.0003778          # inside the clamp band: Phi_h = interest / 8 = 1.25e-5
RATE = 1.25e-5
DAY_MS = 86_400_000


def patch_funding(monkeypatch, records: pd.DataFrame):
    monkeypatch.setattr(frames, "load_funding", lambda coins, start, end, *, source=None: records)


def checked(coins=("BTC",)) -> pd.DataFrame:
    return load_checked_funding(list(coins), "2025-01-01", "2025-01-02")


def two_hours(rate_of_second=RATE):
    return funding_frame_rows("BTC", "2025-01-01", [PREMIUM, PREMIUM], [RATE, rate_of_second])


def test_funding_frame_columns_and_floor(monkeypatch):
    patch_funding(monkeypatch, two_hours())
    frame = with_rate(funding_base(checked()), 0.05)
    assert list(frame.columns) == ["time", "coin", "premium", "funding_rate", "fits", "regime_id", "r_8h", "tradable"]
    assert list(frame["time"]) == [pd.Timestamp("2025-01-01 00:00", tz="UTC"), pd.Timestamp("2025-01-01 01:00", tz="UTC")]
    assert frame["tradable"].tolist() == [True, True]
    assert frame["r_8h"].to_numpy() == pytest.approx(0.05 / 1095)


def test_funding_frame_fills_a_missing_hour(monkeypatch):
    records = pd.concat([funding_frame_rows("BTC", "2025-01-01 00:00", [PREMIUM], [RATE]),
                         funding_frame_rows("BTC", "2025-01-01 02:00", [PREMIUM], [RATE])], ignore_index=True)
    patch_funding(monkeypatch, records)
    frame = with_rate(funding_base(checked()), 0.05)
    assert len(frame) == 3
    hole = frame.iloc[1]
    assert np.isnan(hole["premium"]) and np.isnan(hole["funding_rate"])
    assert not hole["fits"]
    assert frame["tradable"].tolist() == [True, False, True]
    assert hole["regime_id"] == frame.iloc[0]["regime_id"]
    assert frame["r_8h"].notna().all()
    assert frame["fits"].dtype == bool and frame["tradable"].dtype == bool


def test_funding_frame_mismatch_hour_not_tradable(monkeypatch):
    records = funding_frame_rows("BTC", "2025-01-01", [PREMIUM] * 3, [RATE, RATE + 1e-6, RATE])
    patch_funding(monkeypatch, records)
    frame = with_rate(funding_base(checked()), 0.05)
    assert frame["tradable"].tolist() == [True, False, True]
    assert frame["r_8h"].notna().all()


def test_load_checked_funding_coin_without_records_is_an_error(monkeypatch):
    patch_funding(monkeypatch, two_hours())
    with pytest.raises(ValueError, match="ETH"):
        checked(("BTC", "ETH"))


def test_funding_frame_hourly_rate_series(monkeypatch):
    patch_funding(monkeypatch, two_hours())
    rate = pd.Series([0.05, 0.10], index=pd.DatetimeIndex(["2025-01-01 00:00", "2025-01-01 01:00"], tz="UTC"))
    frame = with_rate(funding_base(checked()), rate)
    assert frame["r_8h"].to_numpy() == pytest.approx(np.array([0.05, 0.10]) / 1095)


def test_with_rate_sets_r_8h_on_a_copy_of_the_base(monkeypatch):
    patch_funding(monkeypatch, two_hours())
    base = funding_base(checked())
    assert "r_8h" not in base
    frame = with_rate(base, 0.05)
    assert list(frame.columns) == FRAME_COLUMNS and frame["r_8h"].tolist() == [0.05 / 1095] * 2
    assert "r_8h" not in base
    hourly = pd.Series([0.05, 0.10], index=pd.date_range("2025-01-01", periods=2, freq="h", tz="UTC"))
    assert with_rate(base, hourly)["r_8h"].to_numpy() == pytest.approx(np.array([0.05, 0.10]) / 1095)
    with pytest.raises(ValueError, match="precedes the first rate row"):
        with_rate(base, hourly.iloc[1:])


def test_rate_on_grid_and_csv(tmp_path):
    path = tmp_path / "rate.csv"
    path.write_text("time,r_annual\n2025-01-01T00:00,0.05\n2025-01-01T02:00,0.10\n")
    rate = load_rate_csv(str(path))
    hours = pd.date_range("2025-01-01 00:00", periods=4, freq="h", tz="UTC")
    assert rate_on_grid(rate, hours) == pytest.approx(np.array([0.05, 0.05, 0.10, 0.10]) / 1095)
    with pytest.raises(ValueError, match="precedes"):
        rate_on_grid(rate, pd.date_range("2024-12-31 23:00", periods=2, freq="h", tz="UTC"))


def test_daily_extremes_uses_daily_candles():
    day0 = 1_735_689_600_000   # 2025-01-01 00:00 UTC
    client = FakeClient(candles={("BTC", "1d"): [
        {**candle(day0, 100, 110, 90, 105), "T": day0 + DAY_MS - 1},
        {**candle(day0 + DAY_MS, 105, 120, 100, 115), "T": day0 + 2 * DAY_MS - 1}]})
    frame = daily_extremes(client, ["BTC"], day0, day0 + 2 * DAY_MS)
    assert list(frame.columns) == ["coin", "time", "open", "high", "low", "close"]
    assert frame["time"].tolist() == [pd.Timestamp("2025-01-01", tz="UTC"), pd.Timestamp("2025-01-02", tz="UTC")]
    assert frame["high"].tolist() == [110.0, 120.0] and frame["low"].tolist() == [90.0, 100.0]
    assert frame["close"].dtype == float
    assert {call[5] for call in client.calls if call[0] == "fetch_candles"} == {"1d"}


def test_max_leverages_and_maintenance_margin():
    client = FakeClient(meta={"universe": [{"name": "BTC", "maxLeverage": 40}, {"name": "HYPE", "maxLeverage": 10}]})
    assert max_leverages(client, ["BTC", "HYPE"]) == {"BTC": 40, "HYPE": 10}
    assert (maintenance_margin(40), maintenance_margin(10)) == (0.0125, 0.05)
    with pytest.raises(ValueError, match="ETH"):
        max_leverages(client, ["BTC", "ETH"])


LEGACY_PREMIUM, LEGACY_RATE = -0.0009133368, -0.0006133368   # the 2023-05-12 BTC record: rate = premium + 3e-4


def mixed_records():
    """Hours 00 current, 01 legacy, 02 missing, 03 current, 04 off by 1e-9, 05 current."""
    parts = [funding_frame_rows("BTC", "2025-01-01 00:00", [PREMIUM], [RATE]),
             funding_frame_rows("BTC", "2025-01-01 01:00", [LEGACY_PREMIUM], [LEGACY_RATE]),
             funding_frame_rows("BTC", "2025-01-01 03:00", [PREMIUM], [RATE]),
             funding_frame_rows("BTC", "2025-01-01 04:00", [PREMIUM], [RATE + 1e-9]),
             funding_frame_rows("BTC", "2025-01-01 05:00", [PREMIUM], [RATE])]
    return pd.concat(parts, ignore_index=True)


def test_funding_frame_legacy_hour_not_tradable(monkeypatch):
    patch_funding(monkeypatch, mixed_records())
    frame = with_rate(funding_base(checked()), 0.05)
    assert frame["tradable"].tolist() == [True, False, False, True, False, True]
    assert frame["r_8h"].notna().all()


def test_excluded_hour_counts_split_missing_legacy_mismatch(monkeypatch):
    patch_funding(monkeypatch, mixed_records())
    frame = with_rate(funding_base(checked()), 0.05)
    counts = excluded_hour_counts(frame, checked())
    assert counts.to_dict("records") == [{"coin": "BTC", "n_missing": 1, "n_legacy": 1, "n_mismatch": 1}]


def test_funding_frame_does_not_mutate_the_loaded_records(monkeypatch):
    records = two_hours()
    before = records.copy()
    patch_funding(monkeypatch, records)
    with_rate(funding_base(checked()), 0.05)
    pd.testing.assert_frame_equal(records, before)


def test_load_checked_funding_flags_and_regimes(monkeypatch):
    patch_funding(monkeypatch, mixed_records())
    records = checked()
    assert records["time"].tolist() == list(pd.date_range("2025-01-01", periods=6, freq="h", tz="UTC").delete(2))
    assert records["fits"].tolist() == [True, False, True, False, True]
    assert records["fits_legacy"].tolist() == [False, True, False, False, False]
    assert records["regime_id"].tolist() == [0, 1, 2, 3, 4]


# ---- L2: measured spreads and the executable frame ----

HOUR_MS = 3_600_000
DAY0_MS = 1_735_689_600_000   # 2025-01-01 00:00 UTC


def exec_client(perp_closes, spot_closes, *, spot_first_open_ms=DAY0_MS):
    return FakeClient(candles={("BTC", "1h"): hourly_candles(DAY0_MS, perp_closes),
                               ("@142", "1h"): hourly_candles(spot_first_open_ms, spot_closes)})


def funding_input(*args, **kwargs) -> pd.DataFrame:
    """A one-coin funding_base-shaped frame (market_frame without r_8h)."""
    return market_frame(*args, **kwargs).drop(columns="r_8h")


def spreads_frame(rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["coin", "day", "spread"]).assign(
        day=lambda f: pd.to_datetime(f["day"], utc=True), tick_floor=0.0, floored=False, n_trades=10)


def test_executable_aligns_bar_after_decision():
    funding = funding_input([0.0003] * 4, [RATE] * 4)
    client = exec_client([101, 102, 103], [100, 100, 100])
    frame = with_rate(with_assumed_half_spread(executable_base(funding, client, spreads_frame([])), 0.0001), 0.0)
    assert list(frame.columns) == [*FRAME_COLUMNS, "perp_open", "perp_close", "perp_high", "perp_low", "spot_close",
                                   "exec_premium", "spot_half_spread", "perp_half_spread", "spread_assumed"]
    # the bar opening 00:00 closes at settlement 01:00; row 00:00 has no bar and is trimmed
    assert frame["time"].tolist() == list(pd.date_range("2025-01-01 01:00", periods=3, freq="h", tz="UTC"))
    assert frame["perp_close"].tolist() == [101.0, 102.0, 103.0]
    assert frame["perp_high"].tolist() == [102.0, 103.0, 104.0] and frame["perp_low"].tolist() == [100.0, 101.0, 102.0]
    assert frame["perp_open"].tolist() == [101.0, 102.0, 103.0]
    assert frame["exec_premium"].to_numpy() == pytest.approx([0.01, 0.02, 0.03])
    assert frame["tradable"].all()
    assert {call[1:3] for call in client.calls if call[0] == "fetch_candles"} == {("", "BTC"), ("", "@142")}


def test_executable_base_fetches_each_leg_once_and_takes_any_assumed_spread():
    funding = funding_input([0.0003] * 3, [RATE] * 3)
    client = exec_client([100, 100], [100, 100])
    spreads = spreads_frame([["BTC", "2024-12-31", 0.0004], ["@142", "2024-12-31", 0.0002]])
    base = executable_base(funding, client, spreads)
    assert [call[1:3] for call in client.calls if call[0] == "fetch_candles"] == [("", "BTC"), ("", "@142")]
    assert "perp_half_spread" not in base
    for assumed in (0.0, 0.0001, 0.0005):
        frame = with_rate(with_assumed_half_spread(base, assumed), 0.0)
        assert list(frame.columns) == [*FRAME_COLUMNS, "perp_open", "perp_close", "perp_high", "perp_low",
                                       "spot_close", "exec_premium", "spot_half_spread", "perp_half_spread",
                                       "spread_assumed"]
        # day 2024-12-31 is measured for both legs: the assumption never applies, and the label does not depend on it
        assert (frame["perp_half_spread"] == 0.0002).all() and (frame["spot_half_spread"] == 0.0001).all()
        assert not frame["spread_assumed"].any()
    assert len(client.calls) == 2
    with pytest.raises(ValueError, match="assumed_half_spread"):
        with_assumed_half_spread(base, -1e-4)


def test_executable_with_no_collected_trades_assumes_every_spread():
    # measured_spreads' result when neither leg is collected: an empty table without a datetime "day" column
    funding = funding_input([0.0003] * 3, [RATE] * 3)
    empty = pd.DataFrame(columns=["coin", "day", "spread", "tick_floor", "floored", "n_trades"])
    frame = with_assumed_half_spread(executable_base(funding, exec_client([100, 100], [100, 100]), empty), 0.0001)
    assert (frame[["perp_half_spread", "spot_half_spread"]] == 0.0001).all().all() and frame["spread_assumed"].all()


def test_executable_uses_the_previous_days_spread():
    funding = funding_input([0.0003] * 54, [RATE] * 54)
    client = exec_client([100] * 53, [100] * 53)
    # day 1 is measured, and so is day 2 (with other values): no row may use the spread of its own day
    spreads = spreads_frame([["BTC", "2025-01-01", 0.0004], ["@142", "2025-01-01", 0.0002],
                             ["BTC", "2025-01-02", 0.0100], ["@142", "2025-01-02", 0.0100]])
    frame = with_assumed_half_spread(executable_base(funding, client, spreads), 0.0001)
    # a fill at settlement h trades inside the bar [h - 1h, h), so 2025-01-02 00:00 still belongs to day 1
    day_one = frame["time"] <= pd.Timestamp("2025-01-02 00:00", tz="UTC")
    day_two = (~day_one) & (frame["time"] <= pd.Timestamp("2025-01-03 00:00", tz="UTC"))
    day_three = frame["time"] > pd.Timestamp("2025-01-03 00:00", tz="UTC")
    assert (day_one.sum(), day_two.sum(), day_three.sum()) == (24, 24, 5)
    assert (frame.loc[day_one, ["perp_half_spread", "spot_half_spread"]] == 0.0001).all().all()   # nothing known yet
    assert frame.loc[day_one, "spread_assumed"].all()
    assert (frame.loc[day_two, "perp_half_spread"] == 0.0002).all()
    assert (frame.loc[day_two, "spot_half_spread"] == 0.0001).all()
    assert not frame.loc[day_two, "spread_assumed"].any()
    assert (frame.loc[day_three, ["perp_half_spread", "spot_half_spread"]] == 0.0050).all().all()
    assert not frame.loc[day_three, "spread_assumed"].any()


def test_executable_one_leg_measured_is_still_labelled_assumed():
    funding = funding_input([0.0003] * 3, [RATE] * 3)
    spreads = spreads_frame([["BTC", "2024-12-31", 0.0004], ["@142", "2024-12-31", np.nan]])
    frame = with_assumed_half_spread(executable_base(funding, exec_client([100, 100], [100, 100]), spreads), 0.0003)
    assert (frame["perp_half_spread"] == 0.0002).all() and (frame["spot_half_spread"] == 0.0003).all()
    assert frame["spread_assumed"].all()


def test_executable_spot_listed_later():
    funding = funding_input([0.0003] * 5, [RATE] * 5)
    client = exec_client([100] * 4, [100, 100], spot_first_open_ms=DAY0_MS + 2 * HOUR_MS)
    frame = with_assumed_half_spread(executable_base(funding, client, spreads_frame([])), 0.0001)
    assert frame["tradable"].tolist() == [False, False, True, True]
    assert frame["spot_close"].isna().tolist() == [True, True, False, False]
    assert frame.loc[~frame["tradable"], "exec_premium"].isna().all()
    assert np.isfinite(frame[["spot_half_spread", "perp_half_spread"]].to_numpy()).all()
    assert frame["spread_assumed"].all()


def test_executable_keeps_funding_untradable_and_interior_gaps():
    funding = funding_input([0.0003] * 5, [RATE] * 5, tradable=[True, True, True, False, True])
    perp_bars = hourly_candles(DAY0_MS, [100, 100, 100, 100])
    del perp_bars[1]                                    # settlement 02:00 has no perp bar
    client = FakeClient(candles={("BTC", "1h"): perp_bars, ("@142", "1h"): hourly_candles(DAY0_MS, [100] * 4)})
    frame = with_assumed_half_spread(executable_base(funding, client, spreads_frame([])), 0.0001)
    assert frame["time"].tolist() == list(pd.date_range("2025-01-01 01:00", periods=4, freq="h", tz="UTC"))
    assert frame["tradable"].tolist() == [True, False, False, True]    # 02:00 no perp bar, 03:00 funding not tradable
    assert frame["perp_close"].isna().tolist() == [False, True, False, False]


def test_executable_per_coin_grids_and_no_perp_bars():
    both = pd.concat([funding_input([0.0003] * 3, [RATE] * 3),
                      funding_input([0.0003] * 3, [RATE] * 3, coin="ETH")], ignore_index=True)
    client = FakeClient(candles={(name, "1h"): hourly_candles(DAY0_MS, [100, 100]) for name in ("BTC", "@142", "ETH", "@151")})
    frame = with_assumed_half_spread(executable_base(both, client, spreads_frame([])), 0.0001)
    assert frame["coin"].tolist() == ["BTC", "BTC", "ETH", "ETH"]
    with pytest.raises(ValueError, match="BTC"):
        with_assumed_half_spread(executable_base(funding_input([0.0003] * 3, [RATE] * 3), FakeClient(), spreads_frame([])), 0.0001)


def test_executable_base_rejects_a_frame_with_r_8h_and_a_coin_without_overlapping_rows():
    with pytest.raises(ValueError, match="without r_8h"):
        executable_base(market_frame([0.0003] * 3, [RATE] * 3), exec_client([100], [100]), spreads_frame([]))
    # funding rows at 00:00 and 05:00 only, one perp bar opening 02:00: no row is left inside the bars' span
    funding = funding_input([0.0003] * 6, [RATE] * 6).iloc[[0, 5]]
    client = FakeClient(candles={("BTC", "1h"): hourly_candles(DAY0_MS + 2 * HOUR_MS, [100]), ("@142", "1h"): []})
    with pytest.raises(ValueError, match="no L2 rows for BTC"):
        executable_base(funding, client, spreads_frame([]))


def test_executable_rejects_bad_assumed_half_spread():
    with pytest.raises(ValueError, match="assumed_half_spread"):
        with_assumed_half_spread(executable_base(funding_input([0.0003] * 3, [RATE] * 3), exec_client([100], [100]),
                                                 spreads_frame([])), np.nan)


def test_measured_spreads_unknown_coin_is_empty(monkeypatch):
    perp = trade_rows("BTC", [f"2025-01-01 00:00:0{k}" for k in range(5)], [100, 101, 100, 101, 100], "BBABA")

    def fake_load_trades(names, start, end, *, source=None):
        if names == "@142":
            raise ValueError("unknown coin(s): '@142'")
        return perp

    monkeypatch.setattr(frames, "load_trades", fake_load_trades)
    result = measured_spreads(["BTC"], "2025-01-01", "2025-01-02")
    assert result["coin"].tolist() == ["BTC"] and result["n_trades"].tolist() == [5]

    def failing_load_trades(names, start, end, *, source=None):
        raise ValueError("end must be after start")

    monkeypatch.setattr(frames, "load_trades", failing_load_trades)
    with pytest.raises(ValueError, match="end must be after start"):
        measured_spreads(["BTC"], "2025-01-01", "2025-01-02")


def test_measured_spreads_nothing_known_is_empty(monkeypatch):
    def unknown(names, start, end, *, source=None):
        raise ValueError(f"unknown coin(s): {names!r}")

    monkeypatch.setattr(frames, "load_trades", unknown)
    result = measured_spreads(["BTC"], "2025-01-01", "2025-01-02")
    assert result.empty and list(result.columns) == ["coin", "day", "spread", "tick_floor", "floored", "n_trades"]
