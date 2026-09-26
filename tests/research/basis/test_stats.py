import pytest

from research.basis.stats import (bootstrap_ci_median, hit_rate, median, paired_differences,
                                   percentile, sign_persistence, unranked_reason)


def test_median():
    assert median([3.0, 1.0, 2.0]) == 2.0


def test_bootstrap_ci_is_deterministic_for_a_fixed_seed():
    xs = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    assert bootstrap_ci_median(xs, b=500, seed=7) == bootstrap_ci_median(xs, b=500, seed=7)


def test_bootstrap_ci_of_constant_data_collapses_to_that_value():
    assert bootstrap_ci_median([5.0] * 10, b=200) == (5.0, 5.0)


def test_bootstrap_ci_brackets_the_sample_median_and_is_ordered():
    xs = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0]
    lo, hi = bootstrap_ci_median(xs, b=1000, seed=1)
    assert lo <= median(xs) <= hi
    assert lo < hi


def test_bootstrap_single_observation_and_empty():
    assert bootstrap_ci_median([2.5]) == (2.5, 2.5)
    with pytest.raises(ValueError):
        bootstrap_ci_median([])


def test_hit_rate_counts_strictly_positive():
    assert hit_rate([1.0, -1.0, 0.0, 2.0]) == 0.5


def test_sign_persistence_ignores_untraded_zero_direction():
    assert sign_persistence([1, 1, 1, -1, 0, 0]) == 0.75
    assert sign_persistence([0, 0]) == 0.0


def test_paired_differences_only_uses_weeks_present_in_both():
    wk = {1: 10.0, 2: 4.0, 3: 6.0}
    pl = {2: 1.0, 3: -2.0, 4: 9.0}
    assert paired_differences(wk, pl) == [3.0, 8.0]


def test_unranked_reason_rules():
    assert unranked_reason(11, 5e6, 12, 2e5) == "n_windows 11 < 12"
    assert unranked_reason(20, 1.5e5, 12, 2e5) == "min leg notional 150,000 < 200,000"
    assert unranked_reason(20, 5e6, 12, 2e5) is None


def test_percentile_nearest_rank():
    xs = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]
    assert percentile(xs, 90) == 90.0
    assert percentile(xs, 50) == 50.0
    assert percentile(xs, 100) == 100.0
    assert percentile([7.0], 90) == 7.0
    with pytest.raises(ValueError):
        percentile([], 90)


def test_bootstrap_ci_uses_the_2_5th_and_97_5th_percentile_order_statistics():
    import random
    import statistics
    xs = [float(i) ** 1.7 for i in range(1, 61)]      # distinct, unevenly spread: neighbouring order statistics differ
    b, seed = 200, 9
    rng = random.Random(seed)
    meds = sorted(statistics.median([xs[rng.randrange(60)] for _ in range(60)]) for _ in range(b))
    assert bootstrap_ci_median(xs, b=b, seed=seed) == (meds[int((0.05 / 2) * b)], meds[int((1 - 0.05 / 2) * b) - 1])


def test_percentile_rounds_the_rank_up_when_n_is_not_a_multiple():
    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0], 90) == 7.0     # ceil(6.3) = 7th value
    assert percentile([1.0, 2.0, 3.0], 50) == 2.0                          # ceil(1.5) = 2nd value


def test_bootstrap_lower_and_upper_bounds_are_distinct_order_statistics_here():
    import random
    import statistics
    xs = [float(i) ** 1.7 for i in range(1, 61)]
    b, seed = 200, 9
    rng = random.Random(seed)
    meds = sorted(statistics.median([xs[rng.randrange(60)] for _ in range(60)]) for _ in range(b))
    assert meds[5] != meds[6] and meds[194] != meds[195]     # so an off-by-one index would change the result
