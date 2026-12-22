"""State-machine tests, each hand-traced (theta = 0.001, target 0, all tradable unless stated).

Decision at row h uses delta_h only; with lag, held[h+1] is that decision.
* entry/exit: delta [0, .003, .002, .0005, -.0001, 0]: row 1 enters (pos -1, held from row 2); rows 2-3 stay
  (delta > 0); row 4 closes (delta <= 0, held[4] still -1 as the exit mark is the next hour); row 5 flat.
  lag -> [0,0,-1,-1,-1,0]; no lag shows the decision at its own row -> [0,-1,-1,-1,0,0].
* long perp: delta [0,-.003,-.002,0]: row 1 enters pos +1; row 3 delta 0 >= -0 closes -> held [0,0,1,1];
  long_spot never takes pos +1 -> all 0.
* flip: [.003,-.003,-.003]: row 0 enters -1; row 1 closes (delta <= 0) and re-enters +1 in the same row
  -> held [0,-1,1].
* max hold 2 on delta .003 x5: row 0 enters (age 0); row 1 age 1; row 2 age 2 -> expired, closes, no re-entry
  that row; row 3 enters again -> held [0,-1,-1,0,-1].
* untradable row 2 of [T,T,F,T]: row 0 enters, held[1] = -1, row 2 forced flat (held 0, pos reset), row 3 held 0
  (the pre-gap position is gone) and enters -> [0,-1,0,0].
* threshold array [.003,.001,.001] on delta .002: row 0 below its threshold, row 1 enters -> [0,0,-1].
"""
import numpy as np
import pytest

from research.perp_arb.strategy import ExitTargetAboveThreshold, StrategyParams, held_positions

THETA = 0.001
DEFAULT_PARAMS = StrategyParams()


def run(delta, params=DEFAULT_PARAMS, tradable=None, threshold=THETA):
    delta = np.array(delta, dtype=float)
    tradable = np.ones(len(delta), dtype=bool) if tradable is None else np.array(tradable)
    return held_positions(delta, tradable, threshold, params).tolist()


def test_lagged_entry_and_exit():
    assert run([0, 0.003, 0.002, 0.0005, -0.0001, 0]) == [0, 0, -1, -1, -1, 0]


def test_no_lag_diagnostic_is_one_hour_earlier():
    assert run([0, 0.003, 0.002, 0.0005, -0.0001, 0], StrategyParams(lag=False)) == [0, -1, -1, -1, 0, 0]


def test_long_spot_only_blocks_long_perp():
    delta = [0, -0.003, -0.002, 0]
    assert run(delta, StrategyParams(directions="both")) == [0, 0, 1, 1]
    assert run(delta, StrategyParams(directions="long_spot")) == [0, 0, 0, 0]


def test_flip_in_one_hour():
    assert run([0.003, -0.003, -0.003]) == [0, -1, 1]


def test_max_hold_closes_without_same_hour_reentry():
    assert run([0.003] * 5, StrategyParams(max_hold_hours=2)) == [0, -1, -1, 0, -1]


def test_untradable_hour_forces_flat():
    assert run([0.003] * 4, tradable=[True, True, False, True]) == [0, -1, 0, 0]


def test_untradable_hour_is_flat_without_lag_too():
    assert run([0.003] * 4, StrategyParams(lag=False), tradable=[True, True, False, True]) == [-1, -1, 0, -1]


def test_threshold_array():
    assert run([0.002] * 3, threshold=np.array([0.003, 0.001, 0.001])) == [0, 0, -1]


def test_positive_exit_target_closes_short_earlier():
    # short enters at row 0; delta .0004 <= target .0005 closes at row 1
    assert run([0.003, 0.0004, 0.0004], StrategyParams(exit_target=0.0005)) == [0, -1, 0]


def test_nan_delta_on_a_tradable_row_is_an_error():
    with pytest.raises(ValueError, match="NaN"):
        run([0.0, float("nan")])


def test_unknown_direction_is_an_error():
    with pytest.raises(ValueError, match="directions"):
        StrategyParams(directions="short_spot")


def test_exit_target_above_the_threshold_is_an_error():
    with pytest.raises(ExitTargetAboveThreshold, match="exit_target"):
        run([0.0, 0.003], StrategyParams(exit_target=0.002))
    with pytest.raises(ExitTargetAboveThreshold, match="exit_target"):  # the smallest threshold in an array counts
        run([0.0, 0.003], StrategyParams(exit_target=0.002), threshold=np.array([0.003, 0.001]))


def test_exit_target_equal_to_the_threshold_is_well_defined():
    # theta = target = 0 (L0): row 0 enters short; row 1 closes (delta -.001 <= 0) and enters long (-.001 < -0) in
    # the same row; row 2 closes the long (delta 0 >= -0) and does not re-enter (0 is not > 0)
    assert run([0.003, -0.001, 0.0, 0.0], threshold=0.0) == [0, -1, 1, 0]


def test_nan_threshold_on_a_tradable_row_is_an_error():
    with pytest.raises(ValueError, match="threshold"):
        run([0.0, 0.003], threshold=np.array([THETA, np.nan]))
    assert run([0.0, 0.003, 0.0], tradable=[True, False, True], threshold=np.array([THETA, np.nan, THETA])) == [0, 0, 0]


def test_integer_tradable_mask_is_read_as_a_mask():
    # without coercion delta[[0, 1, 1, 1]] would pick the NaN of the untradable row 0 and raise
    assert run([float("nan"), 0.003, 0.003, 0.003], tradable=[0, 1, 1, 1]) == [0, 0, -1, -1]


def reference_held(delta, tradable, threshold, params):
    """The row-by-row state machine held_positions implements (its first version), the oracle for the event jumps."""
    held = np.zeros(len(delta), dtype=np.int8)
    pos, age = 0, 0
    for h in range(len(delta)):
        if params.lag:
            held[h] = pos if tradable[h] else 0
        if not tradable[h]:
            pos, age = 0, 0
            continue
        age = age + 1 if pos else 0
        expired = params.max_hold_hours is not None and age >= params.max_hold_hours
        if (pos == -1 and (delta[h] <= params.exit_target or expired)) or \
                (pos == 1 and (delta[h] >= -params.exit_target or expired)):
            pos, age = 0, 0
        if pos == 0 and not expired:
            if delta[h] > threshold[h]:
                pos = -1
            elif delta[h] < -threshold[h] and params.directions == "both":
                pos = 1
        if not params.lag:
            held[h] = pos
    return held


@pytest.mark.parametrize("seed", range(40))
def test_event_jumps_match_the_row_by_row_state_machine(seed):
    rng = np.random.default_rng(seed)
    n = 300
    delta = np.round(rng.normal(0, 0.002, n), 4)          # rounded: ties with theta and the target happen
    tradable = rng.random(n) > 0.05
    delta[~tradable & (rng.random(n) > 0.5)] = np.nan
    threshold = np.round(rng.choice([0.0, 0.001, 0.002]) + rng.choice([0, 1]) * rng.uniform(0, 0.001, n), 4)
    target = float(rng.choice([-0.0002, 0.0, min(0.0002, threshold[tradable].min())]))
    params = StrategyParams(exit_target=target, directions=str(rng.choice(["both", "long_spot"])),
                            max_hold_hours=[None, 1, 3, 12][seed % 4], lag=bool(seed % 3))
    expected = reference_held(delta, tradable, threshold, params)
    assert held_positions(delta, tradable, threshold, params).tolist() == expected.tolist()
