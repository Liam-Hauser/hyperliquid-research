import math
from typing import NamedTuple

import numpy as np
import pytest

from research.stats import (
    _bartlett_sums,
    block_bootstrap_sharpe_ci_rows,
    bootstrap_ci_median,
    default_block_length,
    default_hac_lags,
    hac_sharpe_rows,
    hit_rate,
    median,
    paired_differences,
    percentile,
    sign_persistence,
    unranked_reason,
)


class Sharpe(NamedTuple):
    sharpe: float
    se: float
    long_run_variance: float


def hac_sharpe(xs: np.ndarray, lags: int, periods_per_year: float = 1.0) -> Sharpe:
    """hac_sharpe_rows of one series."""
    return Sharpe(*(float(values[0]) for values in hac_sharpe_rows(np.asarray(xs, float)[np.newaxis], lags, periods_per_year)))


def block_bootstrap_sharpe_ci(xs: np.ndarray, block_length: int, **options) -> tuple[float, float, int]:
    """block_bootstrap_sharpe_ci_rows of one series."""
    low, high, n_dropped = block_bootstrap_sharpe_ci_rows(np.asarray(xs, float)[np.newaxis], block_length, **options)
    return float(low[0]), float(high[0]), int(n_dropped[0])


def direct_long_run_variance(xs: np.ndarray, lags: int) -> float:
    """The Bartlett long-run variance as written: the readable check of the einsum / FFT sums."""
    centered = xs - xs.mean()
    n = len(xs)
    gammas = [centered[j:] @ centered[: n - j] / n for j in range(lags + 1)]
    return gammas[0] + 2 * sum((1 - j / (lags + 1)) * gammas[j] for j in range(1, lags + 1))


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


def test_hac_sharpe_iid_delta_method():
    est = hac_sharpe(np.array([0., 0, 0, 4]), lags=0)
    assert est.sharpe == pytest.approx(1 / math.sqrt(3), rel=1e-9)
    assert est.se == pytest.approx(1 / 3, rel=1e-9)


def test_hac_sharpe_annualises():
    est = hac_sharpe(np.array([0., 0, 0, 4]), lags=0, periods_per_year=4)
    assert est.sharpe == pytest.approx(2 / math.sqrt(3), rel=1e-9)
    assert est.se == pytest.approx(2 / 3, rel=1e-9)


def test_hac_sharpe_negative_autocorrelation_shrinks_se():
    xs = np.array([1., -1, 1, -1])
    no_lag = hac_sharpe(xs, lags=0)
    one_lag = hac_sharpe(xs, lags=1)
    assert (no_lag.sharpe, no_lag.se) == (pytest.approx(0.0, abs=1e-12), pytest.approx(0.5, rel=1e-9))
    assert one_lag.se == pytest.approx(0.25, rel=1e-9)


def test_long_run_variance_bartlett_by_hand():
    # demeaned [1, -1, 1, -1]: gamma_0 = 1, gamma_1 = -3/4, gamma_2 = 2/4
    xs = np.array([2., 0, 2, 0])
    assert hac_sharpe(xs, 0).long_run_variance == pytest.approx(1.0, rel=1e-12)
    assert hac_sharpe(xs, 1).long_run_variance == pytest.approx(1 + 2 * 0.5 * -0.75, rel=1e-12)            # 0.25
    assert hac_sharpe(xs, 2).long_run_variance == pytest.approx(1 + 2 * (2 / 3) * -0.75 + 2 * (1 / 3) * 0.5, rel=1e-12)


def test_hac_sharpe_reports_the_long_run_variance_of_the_series():
    ys = np.random.default_rng(5).normal(0.1, 1, 300)
    assert hac_sharpe(ys, lags=7).long_run_variance == pytest.approx(direct_long_run_variance(ys, 7), rel=1e-12)
    assert hac_sharpe(np.full(10, 0.1), 2).long_run_variance == 0
    assert math.isnan(hac_sharpe(np.array([]), 1).long_run_variance)


def test_hac_sharpe_flat_series_is_nan():
    est = hac_sharpe(np.zeros(10), 2)
    assert math.isnan(est.sharpe) and math.isnan(est.se)
    est = hac_sharpe(np.full(10, 0.1), 2)
    assert math.isnan(est.sharpe) and math.isnan(est.se)


def test_hac_sharpe_empty_series_is_nan():
    est = hac_sharpe(np.array([]), 0)
    assert math.isnan(est.sharpe) and math.isnan(est.se)


def test_default_hac_lags():
    assert default_hac_lags(100) == 4
    assert default_hac_lags(31_000) == 14


def test_default_block_length():
    assert default_block_length(1000) == 10
    assert default_block_length(1) == 1


def test_block_bootstrap_single_block_collapses():
    lo, hi, n_dropped = block_bootstrap_sharpe_ci(np.array([0., 0, 0, 4]), block_length=4)
    assert n_dropped == 0
    assert lo == pytest.approx(1 / math.sqrt(3), rel=1e-9)
    assert hi == pytest.approx(1 / math.sqrt(3), rel=1e-9)


def test_block_bootstrap_deterministic_and_ordered():
    xs = np.random.default_rng(1).normal(0.1, 1, 200)
    first = block_bootstrap_sharpe_ci(xs, block_length=5)
    assert first == block_bootstrap_sharpe_ci(xs, block_length=5)
    assert first[0] < hac_sharpe(xs, lags=0).sharpe < first[1]


def test_block_bootstrap_annualises():
    xs = np.random.default_rng(1).normal(0.1, 1, 200)
    lo, hi, _ = block_bootstrap_sharpe_ci(xs, block_length=5)
    lo4, hi4, _ = block_bootstrap_sharpe_ci(xs, block_length=5, periods_per_year=4)
    assert (lo4, hi4) == (pytest.approx(2 * lo, rel=1e-9), pytest.approx(2 * hi, rel=1e-9))


def test_block_bootstrap_rejects_bad_block_length():
    xs = np.array([0., 1, 2, 3])
    for bad in (0, 5):
        with pytest.raises(ValueError):
            block_bootstrap_sharpe_ci(xs, block_length=bad)


def test_block_bootstrap_flat_series_is_nan():
    lo, hi, n_dropped = block_bootstrap_sharpe_ci(np.zeros(10), block_length=2, b=50)
    assert math.isnan(lo) and math.isnan(hi)
    assert n_dropped == 50


def test_block_bootstrap_counts_degenerate_resamples():
    # one nonzero block start in five: a resample of two blocks is flat unless it draws that start at least once
    xs = np.array([0., 0, 0, 0, 0, 0, 0, 4])
    lo, hi, n_dropped = block_bootstrap_sharpe_ci(xs, block_length=4, b=500)
    assert 0.64 * 500 - 50 < n_dropped < 0.64 * 500 + 50
    assert math.isfinite(lo) and math.isfinite(hi)
    ordinary = np.random.default_rng(1).normal(0.1, 1, 200)
    assert block_bootstrap_sharpe_ci(ordinary, block_length=5)[2] == 0


def series_rows(n: int = 60) -> np.ndarray:
    """Rows of one length as the ladder batches them: a series at several scales (leverages), a flat row and a
    row whose resamples are often flat (one nonzero hour)."""
    xs = np.random.default_rng(3).normal(1e-4, 1e-3, n)
    rare = np.zeros(n)
    rare[-1] = 4.0
    return np.vstack([xs, xs / 1.5, xs * 3 - 1e-4, np.zeros(n), rare])


def test_hac_sharpe_rows_equal_one_series_at_a_time():
    rows = series_rows()
    sharpe, se, long_run = hac_sharpe_rows(rows, 7, periods_per_year=8760)
    for k, row in enumerate(rows):
        one = hac_sharpe(row, 7, periods_per_year=8760)
        assert sharpe[k] == one.sharpe or np.isnan([sharpe[k], one.sharpe]).all()
        # the Bartlett sums of 2 rows and of 10 may round differently (BLAS kernels): the ladder's HAC tolerance
        np.testing.assert_allclose([se[k], long_run[k]], [one.se, one.long_run_variance], rtol=1e-12)
    assert np.isnan(sharpe[3]) and long_run[3] == 0
    empty = hac_sharpe_rows(np.zeros((2, 0)), 3)
    assert np.isnan(np.concatenate(empty)).all()


def test_block_bootstrap_rows_equal_one_series_at_a_time():
    rows = series_rows()
    low, high, n_dropped = block_bootstrap_sharpe_ci_rows(rows, 10, periods_per_year=8760)
    for k, row in enumerate(rows):
        np.testing.assert_array_equal([low[k], high[k], n_dropped[k]],
                                      block_bootstrap_sharpe_ci(row, 10, periods_per_year=8760))
    assert n_dropped[3] == 500 and 0 < n_dropped[4] < 500


@pytest.mark.parametrize("chunk_elements", [None, 1, 40_000])
def test_block_bootstrap_gathered_in_chunks_equals_one_gather(monkeypatch, chunk_elements):
    """The 500 resamples of 600 blocks gathered in chunks (the default: 27 resamples; 1 element: one resample per
    chunk; 40000: 66 resamples and a remainder of 38) equal one gather of them all, bit for bit."""
    rows = series_rows(1200)
    monkeypatch.setattr("research.stats._GATHER_CHUNK_ELEMENTS", 10**9)
    whole = block_bootstrap_sharpe_ci_rows(rows, 2, periods_per_year=8760)
    monkeypatch.undo()
    if chunk_elements is not None:
        monkeypatch.setattr("research.stats._GATHER_CHUNK_ELEMENTS", chunk_elements)
    for now, before in zip(block_bootstrap_sharpe_ci_rows(rows, 2, periods_per_year=8760), whole, strict=True):
        np.testing.assert_array_equal(now, before)


THRESHOLD_LAGS = {0, 1, 39, 63, 64, 65}      # around FFT_MIN_LAGS
BARTLETT_CASES = [(n, {0, 1, 39, n - 1, n + 5}) for n in (1, 2, 5)] + [
    (200, THRESHOLD_LAGS | {199, 205}), (1000, THRESHOLD_LAGS | {999, 1005}), (31_000, THRESHOLD_LAGS | {300})]


@pytest.mark.parametrize("fft_min_lags", [None, 0, 10**9], ids=["default", "always_fft", "never_fft"])
@pytest.mark.parametrize("n, lags_to_check", BARTLETT_CASES)
def test_bartlett_sums_match_the_direct_double_sum(monkeypatch, n, lags_to_check, fft_min_lags):
    if fft_min_lags is not None:
        monkeypatch.setattr("research.stats.FFT_MIN_LAGS", fft_min_lags)
    row = np.random.default_rng(n).normal(size=n)
    centered = (row - row.mean())[np.newaxis]
    for lags in sorted(lags_to_check):
        max_lag = min(lags, n - 1)
        # exact O(n x lags) sums of products over only the lags used, no FFT
        direct_sums = [centered[0, : n - j] @ centered[0, j:] for j in range(max_lag + 1)]
        weights = [1.0] + [2 * (1 - j / (lags + 1)) for j in range(1, max_lag + 1)]
        np.testing.assert_allclose(_bartlett_sums(centered, lags), [direct_sums @ np.array(weights)],
                                   rtol=1e-10, atol=1e-12 * direct_sums[0])


def test_bartlett_sums_rows_are_independent():
    rows = np.random.default_rng(4).normal(size=(4, 50))
    centered = rows - rows.mean(axis=1, keepdims=True)
    np.testing.assert_allclose(_bartlett_sums(centered, 6),
                               [_bartlett_sums(row[np.newaxis], 6)[0] for row in centered], rtol=1e-12)


@pytest.mark.perf
def test_benchmark_hac_sharpe_one_series_of_31000_hours(benchmark):
    xs = np.random.default_rng(0).normal(1e-4, 1e-3, 31_000)
    benchmark(hac_sharpe_rows, xs[np.newaxis], 300)
