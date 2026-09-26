import pytest

from research.basis.gap_series import INTERVAL_MS, align_bars, build_gap_path, gap_bps


def row(t, close, volume):
    return {"server_time": t, "open": close, "high": close, "low": close, "close": close, "volume": volume}


def test_gap_sign_and_size_a_richer():
    # A=100.20, B=100.00 -> +19.98 bps (spec §7 worked example)
    assert gap_bps(100.20, 100.00) == pytest.approx(19.98, abs=0.01)


def test_gap_sign_a_cheaper_is_negative():
    assert gap_bps(100.00, 100.20) == pytest.approx(-19.98, abs=0.01)


def test_gap_is_zero_when_equal():
    assert gap_bps(50.0, 50.0) == 0.0


def test_align_bars_inner_joins_on_open_time_and_sorts():
    a = [row(2 * INTERVAL_MS, 10, 5), row(1 * INTERVAL_MS, 9, 5), row(3 * INTERVAL_MS, 11, 5)]
    b = [row(1 * INTERVAL_MS, 90, 1), row(3 * INTERVAL_MS, 110, 1)]
    aligned = align_bars(a, b)
    assert [x.open_time_ms for x in aligned] == [1 * INTERVAL_MS, 3 * INTERVAL_MS]
    assert aligned[0].close_a == 9 and aligned[0].close_b == 90


def test_build_gap_path_keys_by_bar_close_time_and_applies_scale():
    # B is quoted at 1/10 of A's level (scale 10). Equal after scaling -> gap 0.
    a = [row(0, 7700.0, 1000)]
    b = [row(0, 770.0, 10000)]
    path = build_gap_path(align_bars(a, b), scale_a=1.0, scale_b=10.0, min_bar_notional_usd=1000)
    assert path == {INTERVAL_MS: pytest.approx(0.0)}


def test_build_gap_path_drops_bars_where_either_leg_is_too_thin():
    a = [row(0, 100.0, 100), row(INTERVAL_MS, 100.0, 100)]     # notional 10,000 each
    b = [row(0, 100.0, 100), row(INTERVAL_MS, 100.0, 5)]       # second bar: notional 500 < 1,000
    path = build_gap_path(align_bars(a, b), 1.0, 1.0, min_bar_notional_usd=1000)
    assert list(path) == [INTERVAL_MS]  # only the first bar (closes at 1h) survives


def test_notional_uses_raw_close_not_scaled_price():
    # km-style leg: raw close 770 * volume 2 = $1,540 notional (scaled price would be 15,400).
    a = [row(0, 7700.0, 1)]
    b = [row(0, 770.0, 2)]
    kept = build_gap_path(align_bars(a, b), 1.0, 10.0, min_bar_notional_usd=1500)
    dropped = build_gap_path(align_bars(a, b), 1.0, 10.0, min_bar_notional_usd=1600)
    assert len(kept) == 1
    assert len(dropped) == 0


def test_build_gap_path_drops_bars_where_leg_a_is_too_thin():
    a = [row(0, 100.0, 5), row(INTERVAL_MS, 100.0, 100)]       # first bar: notional 500 < 1,000
    b = [row(0, 100.0, 100), row(INTERVAL_MS, 100.0, 100)]
    path = build_gap_path(align_bars(a, b), 1.0, 1.0, min_bar_notional_usd=1000)
    assert list(path) == [2 * INTERVAL_MS]
