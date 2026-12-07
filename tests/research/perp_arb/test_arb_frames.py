import numpy as np
import pandas as pd
import pytest

from research.perp_arb import frames
from research.perp_arb.frames import (
    daily_extremes, excluded_hour_counts, funding_frame, load_rate_csv, maintenance_margins, rate_on_grid,
)
from arb_fakes import FakeClient, candle, funding_frame_rows

PREMIUM = 0.0003778          # inside the clamp band: Phi_h = interest / 8 = 1.25e-5
RATE = 1.25e-5
DAY_MS = 86_400_000


def patch_funding(monkeypatch, records: pd.DataFrame):
    monkeypatch.setattr(frames, "load_funding", lambda coins, start, end, *, source=None: records)


def two_hours(rate_of_second=RATE):
    return funding_frame_rows("BTC", "2025-01-01", [PREMIUM, PREMIUM], [RATE, rate_of_second])


def test_funding_frame_columns_and_floor(monkeypatch):
    patch_funding(monkeypatch, two_hours())
    frame = funding_frame(["BTC"], "2025-01-01", "2025-01-02", 0.05)
    assert list(frame.columns) == ["time", "coin", "premium", "funding_rate", "fits", "regime_id", "r_8h", "tradable"]
    assert list(frame["time"]) == [pd.Timestamp("2025-01-01 00:00", tz="UTC"), pd.Timestamp("2025-01-01 01:00", tz="UTC")]
    assert frame["tradable"].tolist() == [True, True]
    assert frame["r_8h"].to_numpy() == pytest.approx(0.05 / 1095)


def test_funding_frame_fills_a_missing_hour(monkeypatch):
    records = pd.concat([funding_frame_rows("BTC", "2025-01-01 00:00", [PREMIUM], [RATE]),
                         funding_frame_rows("BTC", "2025-01-01 02:00", [PREMIUM], [RATE])], ignore_index=True)
    patch_funding(monkeypatch, records)
    frame = funding_frame(["BTC"], "2025-01-01", "2025-01-02", 0.05)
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
    frame = funding_frame(["BTC"], "2025-01-01", "2025-01-02", 0.05)
    assert frame["tradable"].tolist() == [True, False, True]
    assert frame["r_8h"].notna().all()


def test_funding_frame_coin_without_records_is_an_error(monkeypatch):
    patch_funding(monkeypatch, two_hours())
    with pytest.raises(ValueError, match="ETH"):
        funding_frame(["BTC", "ETH"], "2025-01-01", "2025-01-02", 0.05)


def test_funding_frame_hourly_rate_series(monkeypatch):
    patch_funding(monkeypatch, two_hours())
    rate = pd.Series([0.05, 0.10], index=pd.DatetimeIndex(["2025-01-01 00:00", "2025-01-01 01:00"], tz="UTC"))
    frame = funding_frame(["BTC"], "2025-01-01", "2025-01-02", rate)
    assert frame["r_8h"].to_numpy() == pytest.approx(np.array([0.05, 0.10]) / 1095)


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


def test_maintenance_margins():
    client = FakeClient(meta={"universe": [{"name": "BTC", "maxLeverage": 40}, {"name": "HYPE", "maxLeverage": 10}]})
    assert maintenance_margins(client, ["BTC", "HYPE"]) == {"BTC": 0.0125, "HYPE": 0.05}
    with pytest.raises(ValueError, match="ETH"):
        maintenance_margins(client, ["BTC", "ETH"])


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
    frame = funding_frame(["BTC"], "2025-01-01", "2025-01-02", 0.05)
    assert frame["tradable"].tolist() == [True, False, False, True, False, True]
    assert frame["r_8h"].notna().all()


def test_excluded_hour_counts_split_missing_legacy_mismatch(monkeypatch):
    patch_funding(monkeypatch, mixed_records())
    frame = funding_frame(["BTC"], "2025-01-01", "2025-01-02", 0.05)
    counts = excluded_hour_counts(frame)
    assert counts.to_dict("records") == [{"coin": "BTC", "n_missing": 1, "n_legacy": 1, "n_mismatch": 1}]


def test_funding_frame_does_not_mutate_the_loaded_records(monkeypatch):
    records = two_hours()
    before = records.copy()
    patch_funding(monkeypatch, records)
    funding_frame(["BTC"], "2025-01-01", "2025-01-02", 0.05)
    pd.testing.assert_frame_equal(records, before)
