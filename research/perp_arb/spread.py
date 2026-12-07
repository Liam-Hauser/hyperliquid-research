"""Effective spread from trades with aggressor side (paper eq. 22), daily per coin.

With q_t = +1 for a buyer-initiated trade ("B") and -1 for a seller-initiated one ("A"), the spread is
s = 2 Cov(dlog p_t, q_t) / Var(q_t) over the pairs t = 2..n of a day's trades in trade order (a Roll-type estimator
that uses the side). It is a fraction of price for the FULL spread; a fill pays half. Floored at one tick: the most
common nonzero |dp| of the day over the day's mean price, so a day whose estimate is below the grid the book can
quote on is read as "one tick wide".
"""
import numpy as np
import pandas as pd

SPREAD_COLUMNS = ["coin", "day", "spread", "tick_floor", "floored", "n_trades"]
MIN_TRADES = 3
PX_DECIMALS = 8     # stored prices are exact at 1e-8 (units.PX_SCALE); rounding removes float noise from dp


def _day_spread(px: np.ndarray, is_buy: np.ndarray) -> tuple[float, float, bool]:
    """(spread, tick_floor, floored) of one day's trades in order; NaN spread and tick when undefined."""
    if len(px) < MIN_TRADES:
        return np.nan, np.nan, False
    price_change = np.abs(np.round(np.diff(px), PX_DECIMALS))
    moves = price_change[price_change > 0]
    q = np.where(is_buy, 1.0, -1.0)[1:]
    if len(moves) == 0 or q.var() == 0:
        return np.nan, np.nan, False
    values, counts = np.unique(moves, return_counts=True)
    tick_floor = values[np.argmax(counts)] / px.mean()          # ties go to the smaller tick
    log_return = np.diff(np.log(px))
    estimate = 2 * (np.mean(log_return * q) - log_return.mean() * q.mean()) / q.var()
    return max(estimate, tick_floor), tick_floor, estimate < tick_floor


def daily_effective_spread(trades: pd.DataFrame) -> pd.DataFrame:
    """A load_trades frame (replay rows dropped) -> one row per coin and UTC day: coin, day (midnight), spread,
    tick_floor, floored, n_trades (non-replay trades). spread and tick_floor are NaN with fewer than 3 trades,
    one-sided flow (Var(q) = 0) or no price change; `floored` marks days lifted to the tick floor."""
    live = trades[~trades["replay"].astype(bool)]
    if not live["side"].isin(["B", "A"]).all():
        raise ValueError(f"side must be 'B' or 'A', got {sorted(set(live['side']) - {'B', 'A'})}")
    live = live.sort_values(["coin", "time"], kind="stable").assign(day=lambda f: f["time"].dt.floor("D"))
    rows = []
    for (coin, day), group in live.groupby(["coin", "day"], sort=True):
        spread, tick_floor, floored = _day_spread(group["px"].to_numpy(dtype=float), (group["side"] == "B").to_numpy())
        rows.append({"coin": coin, "day": day, "spread": spread, "tick_floor": tick_floor, "floored": floored,
                     "n_trades": len(group)})
    return pd.DataFrame(rows, columns=SPREAD_COLUMNS)
