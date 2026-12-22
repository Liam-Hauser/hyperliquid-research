"""Pure statistics helpers: medians, bootstrap intervals, hit rate, sign
persistence, paired excess over a placebo, the ranking eligibility rule, the Bartlett long-run variance,
HAC Sharpe and a moving-block bootstrap Sharpe interval."""

from __future__ import annotations

import functools
import math
import random
import statistics
from collections import Counter
from dataclasses import dataclass

import numpy as np


def median(xs: list[float]) -> float:
    return statistics.median(xs)


def bootstrap_ci_median(xs: list[float], b: int = 2000, seed: int = 12345,
                        alpha: float = 0.05) -> tuple[float, float]:
    """Percentile bootstrap confidence interval for the median, resampling the
    observations (weekends) with replacement. Deterministic for a fixed seed."""
    n = len(xs)
    if n == 0:
        raise ValueError("bootstrap_ci_median needs at least one observation")
    if n == 1:
        return xs[0], xs[0]
    rng = random.Random(seed)
    meds = sorted(statistics.median([xs[rng.randrange(n)] for _ in range(n)]) for _ in range(b))
    lo = meds[int((alpha / 2) * b)]
    hi = meds[int((1 - alpha / 2) * b) - 1]
    return lo, hi


def percentile(xs: list[float], q: float) -> float:
    """Nearest-rank percentile, q in (0, 100]."""
    if not xs:
        raise ValueError("percentile needs at least one observation")
    ordered = sorted(xs)
    rank = max(1, math.ceil(q / 100.0 * len(ordered)))
    return ordered[rank - 1]


def hit_rate(xs: list[float]) -> float:
    return sum(1 for x in xs if x > 0) / len(xs)


def sign_persistence(directions: list[int]) -> float:
    """Share of traded windows whose direction equals the most common one
    (1.0 = the same venue was always the rich one; ~0.5 = no persistent side)."""
    traded = [d for d in directions if d != 0]
    if not traded:
        return 0.0
    return Counter(traded).most_common(1)[0][1] / len(traded)


def paired_differences(weekend_net: dict[int, float], placebo_net: dict[int, float]) -> list[float]:
    """weekend minus placebo for every week (keyed by weekend anchor_ms) in which
    both windows produced a result."""
    return [weekend_net[k] - placebo_net[k] for k in sorted(weekend_net) if k in placebo_net]


def unranked_reason(n_windows: int, min_leg_notional_usd: float, min_windows: int,
                    min_notional_usd: float) -> str | None:
    """None when a pair is eligible for ranking, else the reason it is listed but unranked."""
    if n_windows < min_windows:
        return f"n_windows {n_windows} < {min_windows}"
    if min_leg_notional_usd < min_notional_usd:
        return f"min leg notional {min_leg_notional_usd:,.0f} < {min_notional_usd:,.0f}"
    return None


@dataclass(frozen=True)
class SharpeEstimate:
    sharpe: float
    se: float
    lags: int  # Bartlett truncation lag used; sharpe and se are scaled by sqrt(periods_per_year)
    long_run_variance: float  # of the series itself at these lags (long_run_variance), per period, not annualised


def default_hac_lags(n: int) -> int:
    """Newey-West (1994) plug-in truncation lag, floor(4 (n/100)^(2/9))."""
    return int(4 * (n / 100) ** (2 / 9))


def default_block_length(n: int) -> int:
    """Rule-of-thumb moving-block length, n^(1/3) (at least 1)."""
    return max(1, round(n ** (1 / 3)))


def _next_smooth_length(minimum: int) -> int:
    """Smallest 2^a 3^b 5^c >= minimum (a length the FFT handles fast)."""
    length = minimum
    while True:
        rest = length
        for prime in (2, 3, 5):
            while rest % prime == 0:
                rest //= prime
        if rest == 1:
            return length
        length += 1


# measured crossover (n = 300..31000, 2 rows): the FFT is 2-10x slower than the direct sums below ~40 lags, equal
# around 40-60 and up to 6x faster at 300 lags; re-measured at 8 rows (the ladder's 4 leverages): equal at 40-64
# lags (n <= 1000 at ~40, n >= 3000 at ~64), so unchanged
FFT_MIN_LAGS = 64


def _bartlett_sums(centered: np.ndarray, lags: int) -> np.ndarray:
    """Per row of a 2-D array of demeaned series, n times its Bartlett long-run variance: sum_t c_t^2
    + 2 sum_{j=1..lags} (1 - j/(lags+1)) sum_t c_t c_{t+j} (lags >= n add exact zeros)."""
    rows, n = centered.shape
    max_lag = min(lags, n - 1)
    if max_lag < FFT_MIN_LAGS:
        # every lag's sum in one einsum over a zero-padded sliding window (no copy of the windows)
        padded = np.concatenate([centered, np.zeros((rows, max_lag))], axis=1)
        windows = np.lib.stride_tricks.sliding_window_view(padded, max_lag + 1, axis=1)     # (rows, n, max_lag + 1)
        autocovariance_sums = np.einsum("ki,kij->kj", centered, windows)
    else:
        # the sums over t of c_t c_{t+j} are the autocorrelation, by one real FFT per row; padding to n + max_lag + 1
        # makes the circular wrap-around miss every lag up to max_lag
        fft_length = _next_smooth_length(n + max_lag + 1)
        spectrum = np.fft.rfft(centered, fft_length, axis=1)
        power = np.square(spectrum.real)
        power += np.square(spectrum.imag)
        autocovariance_sums = np.fft.irfft(power, fft_length, axis=1)[:, : max_lag + 1]
    weights = np.concatenate([[1.0], 2 * (1 - np.arange(1, max_lag + 1) / (lags + 1))])
    return autocovariance_sums @ weights


def long_run_variance(xs: np.ndarray, lags: int) -> float:
    """Newey-West (Bartlett-weighted) long-run variance of xs around its mean,
    gamma_0 + 2 sum_{j=1..lags} (1 - j/(lags+1)) gamma_j with gamma_j = (1/n) sum_{t>=j} (x_t - mu)(x_{t-j} - mu):
    n Var(mean) under serial dependence (sigma^2 (1 + phi)/(1 - phi) for an AR(1) as lags grow). Never negative
    (Bartlett weights keep it positive semi-definite); nan for an empty series."""
    xs = np.asarray(xs, dtype=float)
    if len(xs) == 0:
        return math.nan
    return float(_bartlett_sums((xs - xs.mean())[np.newaxis], lags)[0]) / len(xs)


def hac_sharpe(xs: np.ndarray, lags: int | None = None, periods_per_year: float = 1.0) -> SharpeEstimate:
    """Sharpe ratio SR = mu / sigma (population moments) with a HAC standard error.

    Delta method on the moment vector u_t = (x_t - mu, (x_t - mu)^2 - sigma^2): SR = f(mu, sigma^2)
    has gradient g = (1/sigma, -mu / (2 sigma^3)) and Var(SR_hat) = g' Omega g / n, where Omega is the
    Newey-West (1987) long-run covariance of u_t with Bartlett weights w_j = 1 - j/(lags+1):
        Omega = G_0 + sum_{j=1..lags} w_j (G_j + G_j'),   G_j = (1/n) sum_{t>=j} u_t u_{t-j}'.
    With lags = 0 this is the i.i.d. non-normal Sharpe variance of Lo (2002); the HAC version also
    absorbs autocorrelation (e.g. overlapping or serially dependent trade returns).
    Default lags: `default_hac_lags(n)`. A flat (zero-variance) or empty series gives nan.
    long_run_variance is the series' own long_run_variance at the same lags, from the same pass over the lags
    (0 for a flat series, nan for an empty one).
    """
    xs = np.asarray(xs, dtype=float)
    if lags is None:
        lags = default_hac_lags(len(xs))
    sharpe, se, long_run = hac_sharpe_rows(xs[np.newaxis], lags, periods_per_year)
    return SharpeEstimate(float(sharpe[0]), float(se[0]), lags, float(long_run[0]))


def hac_sharpe_rows(xs: np.ndarray, lags: int, periods_per_year: float = 1.0) -> tuple[np.ndarray, ...]:
    """hac_sharpe of every row of a 2-D array of series of one length, as arrays (sharpe, se, long_run_variance);
    all rows share one _bartlett_sums call. A row's se and long-run variance equal those of the row alone only to
    rounding (the Bartlett sums of more rows may round differently); its Sharpe ratio exactly."""
    rows, n = xs.shape
    sharpe, se = np.full(rows, math.nan), np.full(rows, math.nan)
    long_run = np.full(rows, math.nan if n == 0 else 0.0)
    live = np.ptp(xs, axis=1) != 0 if n else np.zeros(rows, dtype=bool)
    if not live.any():
        return sharpe, se, long_run
    x = xs[live]
    mu = x.mean(axis=1, keepdims=True)
    centered = x - mu
    sigma2 = np.mean(centered**2, axis=1, keepdims=True)
    sigma = np.sqrt(sigma2)
    # g' Omega g is the Bartlett long-run variance of the scalar series w_t = g' u_t (mean zero by construction)
    w = centered / sigma - mu / (2 * sigma**3) * (centered**2 - sigma2)
    sum_w, sum_x = np.split(_bartlett_sums(np.vstack([w, centered]), lags), 2)
    scale = math.sqrt(periods_per_year)
    sharpe[live] = mu[:, 0] / sigma[:, 0] * scale
    se[live] = np.sqrt(np.maximum(sum_w / n / n, 0.0)) * scale
    long_run[live] = np.maximum(sum_x / n, 0.0)
    return sharpe, se, long_run


# gathered block sums per chunk (128 KB): measured 2-3x faster than one gather of all b resamples (1.7 MB at a year,
# 8 MB at 31k hours), which costs fresh pages on every call
_GATHER_CHUNK_ELEMENTS = 16_384


# Distinct (n, block_length) per run are many (one block length per key's mean hold), so a draw is reused only
# across keys with the same block length: measured on the one-coin year (3633 calls, 158 distinct), maxsize 8 hits
# 9 % of calls and saves ~3 % of the run; at 31k hours an entry is <= 4 MB (500 x 1000 int64), so <= 32 MB.
# Kept int64: int32 indices gather ~1.7x slower (converted on every use).
@functools.lru_cache(maxsize=8)
def _block_starts(n: int, block_length: int, b: int, seed: int) -> np.ndarray:
    """The resamples' block starts; cached because they depend only on these four numbers (many series of the same
    length and block length are resampled with the same seed), read-only so no caller can change a cached draw."""
    starts = np.random.default_rng(seed).integers(0, n - block_length + 1, size=(b, n // block_length))
    starts.flags.writeable = False
    return starts


def block_bootstrap_sharpe_ci(xs: np.ndarray, block_length: int, b: int = 500, seed: int = 12345,
                              alpha: float = 0.05, periods_per_year: float = 1.0) -> tuple[float, float, int]:
    """Percentile confidence interval for the Sharpe ratio from a moving-block bootstrap
    (Kuensch 1989): each of b resamples concatenates n // block_length blocks of consecutive
    observations, starting anywhere in 0..n-block_length (non-circular), so serial dependence
    inside a block is preserved. Per-start block sums of x and x^2 make a resample O(n / block_length).
    Deterministic for a fixed seed. Returns (low, high, n_dropped): n_dropped of the b resamples had no Sharpe
    ratio (zero variance) and are left out, so a large n_dropped makes the interval conditional on the rest.
    A flat series gives (nan, nan, b).
    """
    low, high, n_dropped = block_bootstrap_sharpe_ci_rows(np.asarray(xs, dtype=float)[np.newaxis], block_length, b,
                                                          seed, alpha, periods_per_year)
    return float(low[0]), float(high[0]), int(n_dropped[0])


def block_bootstrap_sharpe_ci_rows(xs: np.ndarray, block_length: int, b: int = 500, seed: int = 12345,
                                   alpha: float = 0.05, periods_per_year: float = 1.0) -> tuple[np.ndarray, ...]:
    """block_bootstrap_sharpe_ci of every row of a 2-D array of series of one length, as arrays (low, high,
    n_dropped): every row is resampled with the same block starts, so a row equals block_bootstrap_sharpe_ci of
    it alone."""
    rows, n = xs.shape
    if not 1 <= block_length <= n:
        raise ValueError(f"block_length must be in 1..{n}, got {block_length}")
    low, high = np.full(rows, math.nan), np.full(rows, math.nan)
    n_dropped = np.full(rows, b)
    live = np.flatnonzero(np.ptp(xs, axis=1) != 0)
    if not len(live):
        return low, high, n_dropped
    starts = _block_starts(n, block_length, b, seed)
    m = starts.shape[1] * block_length
    x = xs[live]
    cum1 = np.concatenate([np.zeros((len(x), 1)), np.cumsum(x, axis=1)], axis=1)
    cum2 = np.concatenate([np.zeros((len(x), 1)), np.cumsum(x**2, axis=1)], axis=1)
    block_sum_x = cum1[:, block_length:] - cum1[:, :-block_length]
    block_sum_x2 = cum2[:, block_length:] - cum2[:, :-block_length]
    mean, mean_sq = np.empty((len(live), b)), np.empty((len(live), b))
    # one series and a few resamples at a time: each resample's blocks are summed in the same order as a whole
    # gather (identical results), and the gathered blocks stay in cache instead of a fresh multi-MB temporary
    chunk = max(1, _GATHER_CHUNK_ELEMENTS // starts.shape[1])
    for first in range(0, b, chunk):
        chunk_starts = starts[first:first + chunk]
        resamples = slice(first, first + len(chunk_starts))
        for row in range(len(live)):
            block_sum_x[row][chunk_starts].sum(axis=1, out=mean[row, resamples])
            block_sum_x2[row][chunk_starts].sum(axis=1, out=mean_sq[row, resamples])
    mean /= m
    mean_sq /= m
    variance = mean_sq - mean**2
    # A resample of identical blocks has zero variance up to rounding; it has no Sharpe ratio.
    ok = variance > 1e-12 * mean_sq
    with np.errstate(invalid="ignore", divide="ignore"):
        sharpe = mean / np.sqrt(variance) * math.sqrt(periods_per_year)
    n_dropped[live] = b - ok.sum(axis=1)
    quantiles = [alpha / 2, 1 - alpha / 2]
    if ok.all():
        low[live], high[live] = np.quantile(sharpe, quantiles, axis=1)
    else:
        for live_row, row_sharpe, row_ok in zip(live, sharpe, ok, strict=True):
            if row_ok.any():
                low[live_row], high[live_row] = np.quantile(row_sharpe[row_ok], quantiles)
    return low, high, n_dropped
