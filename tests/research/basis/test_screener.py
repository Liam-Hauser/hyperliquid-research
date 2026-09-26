from datetime import datetime, timezone

import pytest

from research.basis.calendar import HOUR_MS, Weekend, placebo_anchor_ms, weekends
from research.basis.screener import ScreenConfig, rank_results, screen_pair, split_closure_gaps

H = HOUR_MS


def utc_ms(y, m, d):
    return int(datetime(y, m, d, tzinfo=timezone.utc).timestamp() * 1000)


START, END = utc_ms(2026, 1, 1), utc_ms(2026, 4, 1)
WKS = weekends(START, END)
CFG = ScreenConfig(start_ms=START, end_ms=END, bootstrap_b=200, min_windows=5, min_window_notional_usd=1e6)


def planted(also_midweek):
    """Gap of +30 bps at the decision and entry bars (anchor+1h, +2h), +5 at the exit bar
    (reopen+1h); a 0.5 bps baseline everywhere else. Optionally the identical pattern mid-week."""
    points = {}
    for wk in WKS:
        anchors = [wk.anchor_ms] + ([placebo_anchor_ms(wk)] if also_midweek else [])
        for a in anchors:
            off = (wk.reopen_ms + 1 * H) - wk.anchor_ms
            points[a + 1 * H] = 30.0
            points[a + 2 * H] = 30.0
            points[a + off] = 5.0
    return lambda t: points.get(t, 0.5)


def test_a_weekend_only_gap_shows_a_positive_excess_over_the_placebo(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False))
    r = screen_pair("xyz:SP500", "mkts:US500", 1.0, 1.0, a, b, CFG, WKS)
    assert r.n_weekends == len(WKS) >= 12 and r.n_traded == len(WKS)
    assert r.median_net_bps == pytest.approx(21.0, abs=0.01)         # 1 * (30 - 5) - 4 fees
    assert r.hit_rate == 1.0 and r.sign_persistence == 1.0
    assert r.placebo_median_bps == pytest.approx(-4.0, abs=0.01)     # baseline gap never moves: costs only
    assert r.excess_median_bps == pytest.approx(25.0, abs=0.01)
    assert r.excess_ci_low == pytest.approx(25.0, abs=0.01) and r.excess_ci_high == pytest.approx(25.0, abs=0.01)


def test_the_same_gap_mid_week_shows_no_excess_so_it_is_not_a_closure_effect(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=True))
    r = screen_pair("a", "b", 1.0, 1.0, a, b, CFG, WKS)
    assert r.median_net_bps == pytest.approx(21.0, abs=0.01)
    assert r.placebo_median_bps == pytest.approx(21.0, abs=0.01)
    assert r.excess_median_bps == pytest.approx(0.0, abs=0.01)


def test_lag_removes_look_ahead_bias_visible_in_the_diagnostic(build_rows):
    # Gap is +30 at the decision bar only; entry bar is +10. Lagged entry sees 10, unlagged sees 30.
    pts = {}
    for wk in WKS:
        pts[wk.anchor_ms + 1 * H] = 30.0
        pts[wk.anchor_ms + 2 * H] = 10.0
        pts[wk.reopen_ms + 1 * H] = 5.0
    a, b = build_rows(START, END, lambda t: pts.get(t, 0.5))
    lagged = screen_pair("a", "b", 1.0, 1.0, a, b, CFG, WKS)
    cfg_nolag = ScreenConfig(start_ms=START, end_ms=END, bootstrap_b=200, lag=False)
    unlagged = screen_pair("a", "b", 1.0, 1.0, a, b, cfg_nolag, WKS)
    assert lagged.median_net_bps == pytest.approx(1.0, abs=0.01)     # 10 - 5 - 4
    assert unlagged.median_net_bps == pytest.approx(21.0, abs=0.01)  # 30 - 5 - 4: flattered by 20 bps


def test_scale_is_applied_so_a_tenth_quoted_leg_gives_the_true_gap(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False), base=7700.0, b_div=10.0)
    r = screen_pair("xyz:SP500", "mkts:US500", 1.0, 10.0, a, b, CFG, WKS)
    assert r.median_net_bps == pytest.approx(21.0, abs=0.01)


def test_too_few_windows_is_listed_but_unranked_with_a_reason(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False))
    strict = ScreenConfig(start_ms=START, end_ms=END, bootstrap_b=200, min_windows=99, min_window_notional_usd=1e6)
    r = screen_pair("a", "b", 1.0, 1.0, a, b, strict, WKS)
    assert r.unranked_reason and r.unranked_reason.startswith("n_windows")
    assert rank_results([r]) == [] and r.rank is None


def test_ranking_orders_by_median_net_descending(build_rows):
    good_a, good_b = build_rows(START, END, planted(also_midweek=False))
    flat_a, flat_b = build_rows(START, END, lambda t: 0.5)
    good = screen_pair("g1", "g2", 1.0, 1.0, good_a, good_b, CFG, WKS)
    flat = screen_pair("f1", "f2", 1.0, 1.0, flat_a, flat_b, CFG, WKS)
    ranked = rank_results([flat, good])
    assert [r.name_a for r in ranked] == ["g1", "f1"] and (good.rank, flat.rank) == (1, 2)


def test_no_data_at_all_gives_empty_stats_not_a_crash():
    r = screen_pair("a", "b", 1.0, 1.0, [], [], CFG, WKS)
    assert r.n_traded == 0 and r.median_net_bps is None and r.ci_low is None
    assert r.unranked_reason is not None


def test_windows_surface_gap_paths_and_monthly_are_populated(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False))
    r = screen_pair("a", "b", 1.0, 1.0, a, b, CFG, WKS)
    assert len(r.windows) == len(WKS) and r.windows[0]["net_bps"] == pytest.approx(21.0, abs=0.01)
    assert len(r.surface) == 5 * 6 * 3
    assert r.gap_paths[1]["hour_since_close"] == 1 and r.gap_paths[1]["median"] == pytest.approx(30.0, abs=0.01)
    assert set(r.monthly) == {"2026-01", "2026-02", "2026-03"}
    assert r.p90_abs_gap_closure is not None and r.min_leg_notional_usd > 1e6


def test_a_range_with_no_complete_weekend_gives_empty_stats_not_a_crash(build_rows):
    a, b = build_rows(START, START + 24 * H, lambda t: 0.5)
    r = screen_pair("a", "b", 1.0, 1.0, a, b, CFG, weekends(START, START + 24 * H))
    assert r.n_weekends == 0 and r.n_traded == 0 and r.median_net_bps is None
    assert r.gap_paths[0]["n"] == 0 and r.monthly == {} and r.unranked_reason is not None


def test_a_market_listed_mid_range_only_counts_weekends_it_has_bars_for(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False))
    listed = utc_ms(2026, 2, 15)
    b_late = [row for row in b if row["server_time"] >= listed]          # leg B has no history before Feb 15
    r = screen_pair("a", "b", 1.0, 1.0, a, b_late, CFG, WKS)
    later = [wk for wk in WKS if wk.anchor_ms >= listed]
    assert r.n_weekends == len(WKS) and r.n_valid == len(later) < len(WKS)
    assert r.n_traded == len(later)
    assert set(r.monthly) <= {"2026-02", "2026-03"}


def test_too_few_paired_weeks_blocks_ranking_and_edge_support(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False))
    drop = [(placebo_anchor_ms(wk), placebo_anchor_ms(wk) + 70 * H) for wk in WKS[2:]]   # placebo bars gone for all but 2 weeks
    keep = lambda row: not any(lo <= row["server_time"] < hi for lo, hi in drop)
    r = screen_pair("a", "b", 1.0, 1.0, [x for x in a if keep(x)], [x for x in b if keep(x)], CFG, WKS)
    assert r.n_traded == len(WKS) and r.n_paired == 2
    assert r.unranked_reason == "n_paired 2 < 5" and r.edge_supported is False
    assert rank_results([r]) == []


def test_edge_supported_needs_both_the_net_and_the_excess_lower_bounds_above_zero(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False))
    good = screen_pair("a", "b", 1.0, 1.0, a, b, CFG, WKS)
    # the range's last weekend has no placebo yet (its Tuesday window lies past the end of the data)
    assert good.n_paired == len(WKS) - 1 and good.unranked_reason is None and good.edge_supported is True
    fa, fb = build_rows(START, END, lambda t: 0.5)
    flat = screen_pair("f1", "f2", 1.0, 1.0, fa, fb, CFG, WKS)       # gap never moves: net is just -costs
    assert flat.median_net_bps == pytest.approx(-4.0, abs=0.01) and flat.edge_supported is False


def test_slippage_sensitivity_lowers_net_by_four_bps_per_bps_of_slippage(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False))
    r = screen_pair("a", "b", 1.0, 1.0, a, b, CFG, WKS)
    assert r.slippage_sensitivity == pytest.approx({0: 21.0, 1: 17.0, 2: 13.0, 3: 9.0}, abs=0.01)


def test_window_rows_flag_weekends_that_touch_a_us_holiday_and_carry_the_anchor(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False))
    r = screen_pair("a", "b", 1.0, 1.0, a, b, CFG, WKS)
    by_anchor = {w["anchor_utc"]: w for w in r.windows}
    assert by_anchor["2026-01-16 22:00"]["touches_holiday"] is True        # Monday 2026-01-19 is MLK Day
    assert by_anchor["2026-01-09 22:00"]["touches_holiday"] is False


def test_monthly_counts_and_medians_follow_the_weekend_anchor_month(build_rows):
    from collections import Counter
    a, b = build_rows(START, END, planted(also_midweek=False))
    r = screen_pair("a", "b", 1.0, 1.0, a, b, CFG, WKS)
    expected = Counter(datetime.fromtimestamp(wk.anchor_ms / 1000, tz=timezone.utc).strftime("%Y-%m") for wk in WKS)
    assert {m: v["n"] for m, v in r.monthly.items()} == dict(expected)
    assert all(v["median_net_bps"] == pytest.approx(21.0, abs=0.01) for v in r.monthly.values())


def test_min_leg_notional_is_the_smaller_legs_total_not_the_larger(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=False))
    b_small = [dict(row, volume=row["volume"] * 0.1) for row in b]

    def total(rows):
        s = 0.0
        for row in rows:
            close_t = row["server_time"] + H
            if any(wk.anchor_ms <= close_t <= wk.cash_open_ms for wk in WKS):
                s += row["close"] * row["volume"]
        return s

    r = screen_pair("a", "b", 1.0, 1.0, a, b_small, CFG, WKS)
    assert r.min_leg_notional_usd == pytest.approx(total(b_small))
    assert r.min_leg_notional_usd < total(a)


def test_split_closure_gaps_is_anchor_exclusive_and_reopen_inclusive():
    wk = Weekend(anchor_ms=1_000 * H, reopen_ms=1_049 * H, cash_open_ms=1_064 * H)
    path = {wk.anchor_ms: 100.0, wk.anchor_ms + H: -10.0, wk.reopen_ms: 20.0, wk.reopen_ms + H: 30.0}
    inside, outside = split_closure_gaps(path, [wk])
    assert sorted(inside) == [10.0, 20.0] and sorted(outside) == [30.0, 100.0]


def test_a_gap_that_also_appears_mid_week_is_not_an_edge_even_though_net_is_positive(build_rows):
    a, b = build_rows(START, END, planted(also_midweek=True))
    r = screen_pair("a", "b", 1.0, 1.0, a, b, CFG, WKS)
    assert r.median_net_bps == pytest.approx(21.0, abs=0.01) and r.ci_low > 0      # looks profitable on its own ...
    assert abs(r.excess_median_bps) < 1e-6                                          # ... but so does an ordinary Tuesday
    assert r.edge_supported is False


def test_the_no_lag_diagnostic_is_never_ranked_and_never_called_an_edge(build_rows):
    pts = {}
    for wk in WKS:
        pts[wk.anchor_ms + 1 * H] = 30.0
        pts[wk.anchor_ms + 2 * H] = 10.0
        pts[wk.reopen_ms + 1 * H] = 5.0
    a, b = build_rows(START, END, lambda t: pts.get(t, 0.5))
    cfg = ScreenConfig(start_ms=START, end_ms=END, bootstrap_b=200, min_windows=5,
                       min_window_notional_usd=1e6, lag=False)
    r = screen_pair("a", "b", 1.0, 1.0, a, b, cfg, WKS)
    assert r.median_net_bps == pytest.approx(21.0, abs=0.01)         # the flattered number is still reported ...
    assert r.unranked_reason == "no_lag diagnostic (never ranked)"   # ... but never ranked
    assert r.edge_supported is False
    assert rank_results([r]) == [] and r.rank is None
