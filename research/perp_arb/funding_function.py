"""Hyperliquid's funding function and the no-arbitrage perp price it implies (pure, no I/O).

Source: He, Manela, Ross, von Wachter, "Fundamentals of Perpetual Futures", arXiv 2212.06888v7
(Prop. 1-3, eq. 17-19), re-derived for Hyperliquid's premium definition. Measured exact (|err| <= 5e-11)
on 30 days of BTC, HYPE and ZEC funding records (see the design spec in docs/superpowers/specs).

Notation (all rates in 8-hour units; S = oracle price, F = perp price, i = INTEREST_8H, c = CLAMP_8H):

* Premium p = (F - S) / S. Hyperliquid divides by the oracle S, the paper by F.
* Hourly funding rate Phi_h(p) = (p + clamp(i - p, -c, c)) / 8; the 8-hour rate is Phi(p) = 8 * Phi_h(p)
  = p + clamp(i - p, -c, c). Phi is weakly increasing (the paper's Assumption 3): slope 1 for
  |i - p| >= c, slope 0 (flat at i) on [i - c, i + c].
* Inverse. For a rate r (8-hour units) with r != i, Phi(x) = r has the single solution
  x*(r) = r + c * sgn(r - i): if r > i then p > i + c is needed (p + (i - p) clipped to -c gives p - c = r);
  if r < i then p < i - c (p + c = r). For r = i every p in [i - c, i + c] solves it (the flat part), so
  x*(i) is that whole interval (Prop. 2); the single-point branch must therefore not be taken at r = i.
  The r = i test uses RATE_TOLERANCE because r = 0.1095 / 1095 is not bit-exactly 1e-4 in float.
* No-arbitrage price. The long perp pays r * S per 8 hours to the short exactly when Phi(p) = r,
  so F* satisfies (F* - S) / S = x*(r), i.e. F* = (1 + x*) S. At r = i, F* is the interval
  [(1 + i - c) S, (1 + i + c) S].
* Cost band (Prop. 3, to first order in the round-trip proportional cost k, i.e. F ~ S in the cost term):
  F in [(1 + x_low - k) S, (1 + x_high + k) S], with x_low = x_high = x* away from r = i.
* Deviation delta = p - x*(r) (eq. 17 in Hyperliquid form: p + c * sgn(i - r) - r). It is linear in p, so it
  crosses 0 at the no-arbitrage premium. A Phi-implied rate would be flat inside the clamp and never
  return to 0, which is why delta is measured in premium space. At r = i it is the signed distance from p
  to [i - c, i + c] (0 inside the band).
* Entry threshold theta = m * k (eq. 18-19: theta ~ k in premium units to first order).

Functions taking and returning a single number are scalar-in/float-out; the elementwise ones
(funding_rate_hourly, deviation) also take numpy arrays and pandas Series and return arrays.
"""

import numpy as np
import pandas as pd

INTEREST_8H = 1e-4
CLAMP_8H = 5e-4
PERIODS_8H_PER_YEAR = 1095
RATE_TOLERANCE = 1e-12
# Records carry 10 decimals, Phi_h has 13: a rounding tie leaves a residual of exactly 5e-11, so the bound sits
# just above it (and below one 1e-10 quantum) to keep float noise from deciding.
FUNDING_CHECK_TOLERANCE = 6e-11
# Pre-current regime: rate = premium + 3e-4 (first BTC record, 2023-05-12).
LEGACY_OFFSET = 3e-4


def rate_8h_from_annual[T: (float, np.ndarray)](r_annual: T) -> T:
    return r_annual / PERIODS_8H_PER_YEAR


def annualise_8h(x):
    return x * PERIODS_8H_PER_YEAR


def _scalar_or_array(values):
    return float(values) if np.ndim(values) == 0 else values


def funding_rate_hourly(premium):
    """Phi_h(p) = (p + clamp(i - p, -c, c)) / 8, the hourly funding rate for an hourly average premium p."""
    p = np.asarray(premium, dtype=float)
    return _scalar_or_array((p + np.clip(INTEREST_8H - p, -CLAMP_8H, CLAMP_8H)) / 8)


def _is_at_interest(r_8h):
    return np.abs(np.asarray(r_8h, dtype=float) - INTEREST_8H) <= RATE_TOLERANCE


def implied_premium(r_8h: float) -> tuple[float, float]:
    """x*(r) as a band (low, high): the premiums at which Phi pays r. (i - c, i + c) when r = i (Prop. 2), else the
    single point x* = r + c sgn(r - i) as low == high, so callers never branch on the type."""
    if _is_at_interest(r_8h):
        return INTEREST_8H - CLAMP_8H, INTEREST_8H + CLAMP_8H
    x_star = float(r_8h + CLAMP_8H * np.sign(r_8h - INTEREST_8H))
    return x_star, x_star


def fair_value(oracle_px: float, r_8h: float) -> tuple[float, float]:
    """The market maker's fair-value API: the no-arbitrage perp price band F* = ((1 + x_low) S, (1 + x_high) S) for
    oracle price S and rate r_8h; low == high (a single price) unless r = i, where every price in the band is
    arbitrage-free."""
    x_low, x_high = implied_premium(r_8h)
    return (1 + x_low) * oracle_px, (1 + x_high) * oracle_px


def cost_band(oracle_px: float, r_8h: float, round_trip_cost: float) -> tuple[float, float]:
    """No-trade band ((1 + x_low - k) S, (1 + x_high + k) S): Prop. 3 to first order in k."""
    x_low, x_high = implied_premium(r_8h)
    return (1 + x_low - round_trip_cost) * oracle_px, (1 + x_high + round_trip_cost) * oracle_px


def deviation(premium, r_8h):
    """delta = p - x*(r); at r = i the signed distance from p to [i - c, i + c] (0 inside). Arrays allowed for both."""
    p = np.asarray(premium, dtype=float)
    r = np.asarray(r_8h, dtype=float)
    point = p - (r + CLAMP_8H * np.sign(r - INTEREST_8H))
    band = p - np.clip(p, INTEREST_8H - CLAMP_8H, INTEREST_8H + CLAMP_8H)
    return _scalar_or_array(np.where(_is_at_interest(r), band, point))


def entry_threshold(round_trip_cost: float, multiple: float = 1.0) -> float:
    """theta = m * k in premium units (paper eq. 18-19)."""
    return multiple * round_trip_cost


def check_funding_records(funding: pd.DataFrame, tolerance: float = FUNDING_CHECK_TOLERANCE) -> pd.DataFrame:
    """Compare every record's rate with Phi_h(premium); flag formula changes as regimes.

    Input columns time, coin, funding_rate, premium. Adds expected_rate, fits (current formula),
    fits_legacy (rate = premium + LEGACY_OFFSET) and regime_id (per coin, 0 at the first record, +1 each
    time `fits` changes). Sorted by coin, time.
    """
    checked = funding.sort_values(["coin", "time"]).reset_index(drop=True)
    checked["expected_rate"] = funding_rate_hourly(checked["premium"].to_numpy())
    checked["fits"] = (checked["funding_rate"] - checked["expected_rate"]).abs() <= tolerance
    checked["fits_legacy"] = (checked["funding_rate"] - (checked["premium"] + LEGACY_OFFSET)).abs() <= tolerance
    changed = (checked["coin"] != checked["coin"].shift()) | (checked["fits"] != checked["fits"].shift())
    checked["regime_id"] = changed.groupby(checked["coin"]).cumsum() - 1
    return checked


def funding_regimes(checked: pd.DataFrame) -> pd.DataFrame:
    """One row per (coin, regime): fits, start, end (first and last record time), hours (records), legacy_share."""
    grouped = checked.groupby(["coin", "regime_id"], sort=True)
    return grouped.agg(
        fits=("fits", "first"),
        start=("time", "min"),
        end=("time", "max"),
        hours=("time", "size"),
        legacy_share=("fits_legacy", "mean"),
    ).reset_index()
