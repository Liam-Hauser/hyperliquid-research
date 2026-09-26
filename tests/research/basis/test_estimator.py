import pytest

from research.basis.calendar import HOUR_MS, Weekend, placebo_anchor_ms
from research.basis.estimator import (evaluate_window, placebo_window, round_trip_cost_bps,
                                       sensitivity_surface, weekend_window)

A = 1_000 * HOUR_MS          # an arbitrary anchor on the hour grid
EXIT = A + 50 * HOUR_MS


def path(**kw):
    """helper: build {close_time: gap} from (hours-after-anchor -> gap) pairs."""
    return {A + int(h) * HOUR_MS: g for h, g in kw.items()}


def P(*pairs):
    return {A + h * HOUR_MS: g for h, g in pairs}


def test_round_trip_cost_is_four_fills():
    assert round_trip_cost_bps(1.0, 0.0) == 4.0
    assert round_trip_cost_bps(0.86, 0.5) == pytest.approx(5.44)


def test_profitable_short_a_case_matches_hand_calculation():
    # decision bar (e=1): +20 -> short A / long B. Enter at next bar (+18). Exit gap +5.
    p = P((1, 20.0), (2, 18.0), (50, 5.0))
    r = evaluate_window(p, A, EXIT, entry_hour=1, theta_bps=0.0, cost_bps=4.0)
    assert (r.valid, r.traded, r.direction) == (True, True, 1)
    assert r.gross_bps == pytest.approx(13.0)      # 1 * (18 - 5)
    assert r.net_bps == pytest.approx(9.0)


def test_sign_trap_case_a_cheaper_still_profits_when_gap_closes():
    # decision gap -20 -> long A / short B. Enter at -18, exit at -5: gross = -1 * (-18 - -5) = +13.
    p = P((1, -20.0), (2, -18.0), (50, -5.0))
    r = evaluate_window(p, A, EXIT, 1, 0.0, 4.0)
    assert r.direction == -1
    assert r.gross_bps == pytest.approx(13.0)


def test_a_gap_that_widens_loses():
    p = P((1, 20.0), (2, 22.0), (50, 30.0))
    r = evaluate_window(p, A, EXIT, 1, 0.0, 4.0)
    assert r.gross_bps == pytest.approx(-8.0)


def test_direction_depends_only_on_the_decision_bar_not_on_later_bars():
    base = P((1, 20.0), (2, 18.0), (50, 5.0))
    perturbed = P((1, 20.0), (2, -999.0), (50, 999.0))  # wildly different entry/exit bars
    assert evaluate_window(base, A, EXIT, 1, 0.0, 4.0).direction == \
           evaluate_window(perturbed, A, EXIT, 1, 0.0, 4.0).direction == 1


def test_no_lag_diagnostic_uses_the_decision_bar_as_the_entry_price():
    p = P((1, 20.0), (2, 18.0), (50, 5.0))
    r = evaluate_window(p, A, EXIT, 1, 0.0, 4.0, lag=False)
    assert r.g_in == 20.0
    assert r.gross_bps == pytest.approx(15.0)      # biased upward vs 13.0 with lag


def test_theta_filter_leaves_window_valid_but_untraded():
    p = P((1, 3.0), (2, 3.0), (50, 1.0))
    r = evaluate_window(p, A, EXIT, 1, theta_bps=5.0, cost_bps=4.0)
    assert (r.valid, r.traded, r.direction, r.net_bps) == (True, False, 0, None)


def test_zero_decision_gap_is_never_traded():
    p = P((1, 0.0), (2, 4.0), (50, 1.0))
    assert evaluate_window(p, A, EXIT, 1, 0.0, 4.0).traded is False


@pytest.mark.parametrize("missing,reason", [
    (1, "no_decision_bar"), (2, "no_entry_bar"), (50, "no_exit_bar"),
])
def test_missing_bar_invalidates_the_window_with_a_reason(missing, reason):
    p = P((1, 20.0), (2, 18.0), (50, 5.0))
    del p[A + missing * HOUR_MS]
    r = evaluate_window(p, A, EXIT, 1, 0.0, 4.0)
    assert (r.valid, r.reason) == (False, reason)


def test_exit_must_be_after_entry():
    p = P((1, 20.0), (2, 18.0))
    r = evaluate_window(p, A, A + 2 * HOUR_MS, 1, 0.0, 4.0)   # exit == entry bar
    assert (r.valid, r.reason) == (False, "exit_not_after_entry")


def make_weekend():
    return Weekend(anchor_ms=A, reopen_ms=A + 49 * HOUR_MS, cash_open_ms=A + 64 * HOUR_MS)


def test_weekend_window_exits_relative_to_the_reopen():
    wk = make_weekend()
    p = {A + 1 * HOUR_MS: 20.0, A + 2 * HOUR_MS: 18.0, wk.reopen_ms + 1 * HOUR_MS: 5.0}
    r = weekend_window(p, wk, entry_hour=1, exit_after_reopen_h=1, theta_bps=0.0, cost_bps=4.0)
    assert r.gross_bps == pytest.approx(13.0)


def test_placebo_uses_same_offsets_started_tuesday_and_is_keyed_by_the_weekend():
    wk = make_weekend()
    pa = placebo_anchor_ms(wk)
    exit_offset = (wk.reopen_ms + 1 * HOUR_MS) - wk.anchor_ms
    p = {pa + 1 * HOUR_MS: 10.0, pa + 2 * HOUR_MS: 9.0, pa + exit_offset: 4.0}
    r = placebo_window(p, wk, 1, 1, 0.0, 4.0)
    assert r.kind == "placebo" and r.anchor_ms == wk.anchor_ms
    assert r.gross_bps == pytest.approx(5.0)


def test_surface_reports_every_cell_including_empty_ones():
    wk = make_weekend()
    p = {A + 1 * HOUR_MS: 20.0, A + 2 * HOUR_MS: 18.0, wk.reopen_ms + 1 * HOUR_MS: 5.0}
    rows = sensitivity_surface(p, [wk], entry_hours=[1, 2], exit_after_reopen_hours=[1, 2],
                                thetas=[0.0, 25.0], cost_bps=4.0)
    assert len(rows) == 8
    cell = next(r for r in rows if (r["entry_hour"], r["exit_after_reopen_h"], r["theta_bps"]) == (1, 1, 0.0))
    assert cell["n_traded"] == 1 and cell["median_net_bps"] == pytest.approx(9.0)
    filtered = next(r for r in rows if (r["entry_hour"], r["exit_after_reopen_h"], r["theta_bps"]) == (1, 1, 25.0))
    assert filtered["n_valid"] == 1 and filtered["n_traded"] == 0 and filtered["median_net_bps"] is None
    empty = next(r for r in rows if (r["entry_hour"], r["exit_after_reopen_h"]) == (2, 2))
    assert empty["n_valid"] == 0


def test_a_gap_exactly_equal_to_theta_is_traded():
    p = P((1, 5.0), (2, 5.0), (50, 1.0))
    assert evaluate_window(p, A, EXIT, 1, theta_bps=5.0, cost_bps=4.0).traded is True
    assert evaluate_window(p, A, EXIT, 1, theta_bps=5.01, cost_bps=4.0).traded is False
