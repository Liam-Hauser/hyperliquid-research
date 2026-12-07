"""Two-leg P&L per unit perp notional: positions + market frame + costs -> hourly components and a trades list.

Position q in {-1, 0, +1} is the perp side (-1 short perp / long spot). Timing (spec "Timing rule"): q_h = held[h]
is held at settlement h; a trade entered at row a is marked at row a and earns funding from settlement a.

Derivation (L0/L1, marks="premium"). A short-perp trade entered at row a holds 1/F_a perp units short and 1/S_a
spot (oracle) units long, unit notional per leg. Over hour h its value changes by

    dV_h = -(F_h - F_{h-1})/F_a + (S_h - S_{h-1})/S_a + Phi_h * S_h/F_a - r_h * S_{h-1}/S_a

(funding is paid on size x oracle price; r_h = r_8h/8 is the financing of the spot leg). With F = S(1 + p),
F_h - F_{h-1} = (S_h - S_{h-1})(1 + p_h) + S_{h-1}(p_h - p_{h-1}), so exactly

    dV_h = (dS_h/S_a)(p_a - p_h)/(1 + p_a) - (S_{h-1}/S_a) dp_h/(1 + p_a) + Phi_h S_h/(S_a(1 + p_a)) - r_h S_{h-1}/S_a
         = -dp_h + Phi_h - r_h + (second order),

which needs no price levels. Long perp is the negative of the market terms. Neglected (second-order) terms:
  * p dS/S: (dS_h/S_a)(p_a - p_h), the hedge ratio drifting with the premium;
  * -dp_h [(S_{h-1} - S_a)/S_a - p_a]: the convergence on the drifted notional;
  * Phi_h [(S_h - S_a)/S_a - p_a] and r_h (S_{h-1} - S_a)/S_a: funding and financing on the drifted notional.
The published hourly premium is an impact-price average over the hour, taken as the mark of F/S - 1 (an
assumption, not an identity). At L2 (marks="prices") the convergence is the exact two-leg price change above
with perp_close / spot_close; funding and financing stay first order (unit notional).

Per row h: convergence = q_{h-1}(p_h - p_{h-1}) (L2: q_{h-1}[(F_h - F_{h-1})/F_a - (S_h - S_{h-1})/S_a]);
funding = -q_h Phi_h; rate = -r_8h/8 when q_h = -1, +r_8h/8 when q_h = +1 and short_spot_earns_r, else 0;
borrow = -borrow_8h/8 when q_h = +1 (short spot); fee and spread = -|q_h - q_{h-1}| per fill. Capital is 1 + 1/L
in both directions. Long spot (q = -1) pays r on the spot notional it finances. Short spot (q = +1): with
short_spot_earns_r (the paper's frictionless Table 1, used at L0 paper-ideal) the short-sale proceeds earn +r;
without it (L1 and up, the conservative convention) they earn nothing, the r on the proceeds being taken as offset by
the opportunity cost of the posted short-sale collateral. Any borrow fee stays its own explicit charge. The perp
margin's own cost r/L is in metrics.capital_returns.

A row whose needed mark or rate is missing, or that is not tradable while a trade
closes into it, contributes 0 for that input and is flagged `gap`: the exit mark is the last tradable row's.
A non-finite cost (fee, half-spread, borrow) is an error, never a silent 0.
"""
import numpy as np
import pandas as pd

HOURLY_COLUMNS = ["time", "coin", "held", "r_8h", "convergence_pnl", "funding_pnl", "rate_pnl", "borrow_pnl",
                  "fee_pnl", "spread_pnl", "total", "gap"]
TRADE_COLUMNS = ["coin", "perp_side", "entry_time", "exit_time", "hours", "convergence_pnl", "funding_pnl",
                 "rate_pnl", "borrow_pnl", "fee_pnl", "spread_pnl", "total", "open_at_end", "closed_at_gap"]
COMPONENTS = ["convergence_pnl", "funding_pnl", "rate_pnl", "borrow_pnl", "fee_pnl", "spread_pnl"]
HOUR = pd.Timedelta(hours=1)


def _previous(values: np.ndarray, first) -> np.ndarray:
    return np.concatenate([[first], values[:-1]])


def _price_step(frame: pd.DataFrame, q: np.ndarray, q_prev: np.ndarray) -> np.ndarray:
    """(F_h - F_{h-1})/F_a - (S_h - S_{h-1})/S_a, with a the entry row of the trade held at h-1."""
    perp = frame["perp_close"].to_numpy(dtype=float)
    spot = frame["spot_close"].to_numpy(dtype=float)
    rows = np.arange(len(q))
    entry_row = pd.Series(np.where((q != 0) & (q != q_prev), rows, np.nan)).ffill().fillna(0).to_numpy(dtype=int)
    entry_of_prev = _previous(entry_row, 0)
    return ((perp - _previous(perp, np.nan)) / perp[entry_of_prev]
            - (spot - _previous(spot, np.nan)) / spot[entry_of_prev])


def hourly_pnl(frame: pd.DataFrame, held: np.ndarray, fee_per_fill: float, *, marks: str = "premium",
               borrow_8h: float = 0.0, short_spot_earns_r: bool = False) -> pd.DataFrame:
    """Hourly P&L components of one coin's positions (frame rows in time order, held aligned with them).

    fee_per_fill = round_trip_cost / 2 (fees only; half-spreads come from the frame's spot_half_spread and
    perp_half_spread columns when present, else 0). marks: "premium" (L0/L1) or "prices" (L2, perp_close and
    spot_close columns). short_spot_earns_r: credit +r_8h/8 to a long-perp / short-spot hour (paper-ideal) instead
    of 0 (conservative); see the module docstring. ValueError if held is nonzero on a non-tradable row (the strategy
    forces flat there), if times are not strictly increasing, or if a cost is not finite where it is charged.
    """
    if marks not in ("premium", "prices"):
        raise ValueError(f"marks must be 'premium' or 'prices', got {marks!r}")
    if frame["coin"].nunique() != 1:
        raise ValueError("hourly_pnl takes one coin's frame")
    if not (frame["time"].is_monotonic_increasing and frame["time"].is_unique):
        raise ValueError(f"{frame['coin'].iloc[0]}: frame times must be strictly increasing")
    if not (np.isfinite(fee_per_fill) and np.isfinite(borrow_8h)):
        raise ValueError(f"fee_per_fill {fee_per_fill} and borrow_8h {borrow_8h} must be finite")
    held = np.asarray(held)
    if len(held) != len(frame):
        raise ValueError(f"held has {len(held)} rows, the frame {len(frame)}")
    if not np.isin(held, (-1, 0, 1)).all():
        raise ValueError("held must be -1, 0 or +1")
    tradable = frame["tradable"].to_numpy(dtype=bool)
    if (held[~tradable] != 0).any():
        raise ValueError("held is nonzero on a non-tradable row")

    q = held.astype(float)
    q_prev = _previous(q, 0.0)
    fills = np.abs(q - q_prev)
    if marks == "premium":
        premium = frame["premium"].to_numpy(dtype=float)
        step = premium - _previous(premium, np.nan)
    else:
        step = _price_step(frame, q, q_prev)
    spread_columns = [name for name in ("spot_half_spread", "perp_half_spread") if name in frame]
    if len(spread_columns) == 1:
        raise ValueError(f"only {spread_columns[0]} is present; give both half-spread columns or neither")
    half_spread = sum((frame[name].to_numpy(dtype=float) for name in spread_columns), np.zeros(len(frame)))
    bad_cost = (fills > 0) & ~np.isfinite(half_spread)
    if bad_cost.any():
        raise ValueError(f"{frame['coin'].iloc[0]}: non-finite half-spread on a fill row at "
                         f"{frame['time'].iloc[int(np.argmax(bad_cost))]}")
    # (raw value, rows that need it); a needed NaN mark or rate is a gap
    raw = {
        # shortcut: a trade closed at gap row g exits at row g-1's mark, set before the gap was known (mildly
        # optimistic look-ahead; gaps are rare and closed_at_gap trades are counted), upgrade to the first mark
        # after the gap if gaps prove common
        "convergence_pnl": (np.where(tradable, q_prev * step, np.nan), q_prev != 0),
        "funding_pnl": (-q * frame["funding_rate"].to_numpy(dtype=float), q != 0),
        # shortcut: without short_spot_earns_r the short-sale proceeds earn no r (taken as not usable as collateral),
        # upgrade if Hyperliquid spot margin lets the proceeds back the short
        "rate_pnl": (frame["r_8h"].to_numpy(dtype=float) / 8 * (q if short_spot_earns_r else np.minimum(q, 0.0)),
                     q != 0),
        "borrow_pnl": (np.full(len(q), -borrow_8h / 8), q == 1),
        "fee_pnl": (-fills * fee_per_fill, fills > 0),
        "spread_pnl": (-fills * half_spread, fills > 0),
    }
    gap = np.zeros(len(q), dtype=bool)
    components = {}
    for name, (values, needed) in raw.items():
        missing = needed & ~np.isfinite(values)
        gap |= missing
        components[name] = np.where(needed & ~missing, values, 0.0)
    total = components[COMPONENTS[0]].copy()
    for name in COMPONENTS[1:]:      # left to right, as a row sum
        total += components[name]
    # .array keeps the tz-aware times as one typed array (to_numpy() would box every row as a Timestamp object)
    return pd.DataFrame({"time": frame["time"].array, "coin": frame["coin"].array, "held": held.astype(np.int8),
                         "r_8h": frame["r_8h"].to_numpy(dtype=float), **components, "total": total, "gap": gap},
                        columns=HOURLY_COLUMNS)


def _coin_trades(hourly: pd.DataFrame) -> pd.DataFrame:
    """Trades of one coin. Row h's funding, rate, borrow and opening fill go to the trade held at h; its
    convergence and closing fill go to the trade held at h-1 (a flip row splits its two fills one each)."""
    q = hourly["held"].to_numpy(dtype=int)
    q_prev = _previous(q, 0)
    fills = np.abs(q - q_prev)
    opening = (q != 0) & (q != q_prev)
    closing = (q_prev != 0) & (q != q_prev)
    n_trades = int(opening.sum())
    if n_trades == 0:
        return pd.DataFrame(columns=TRADE_COLUMNS)
    trade_id = np.cumsum(opening) - 1
    own = q != 0
    held_before = q_prev != 0
    prev_id = _previous(trade_id, 0)
    per_fill = np.divide(1.0, fills, out=np.zeros(len(q)), where=fills > 0)

    def to_trades(values: np.ndarray, mask: np.ndarray, ids: np.ndarray) -> np.ndarray:
        return np.bincount(ids[mask], weights=values[mask], minlength=n_trades)

    sums = {}
    for name in COMPONENTS:
        values = hourly[name].to_numpy(dtype=float)
        if name in ("fee_pnl", "spread_pnl"):
            sums[name] = (to_trades(values * per_fill, opening, trade_id)
                          + to_trades(values * per_fill, closing, prev_id))
        elif name == "convergence_pnl":
            sums[name] = to_trades(values, held_before, prev_id)
        else:
            sums[name] = to_trades(values, own, trade_id)

    times = hourly["time"].reset_index(drop=True)
    entry_time = times[opening].reset_index(drop=True)
    exit_time = pd.Series(pd.NaT, index=range(n_trades), dtype=times.dtype)
    exit_time[prev_id[closing]] = times[closing].to_numpy()
    closed_at_gap = np.zeros(n_trades, dtype=bool)
    closed_at_gap[prev_id[closing]] = hourly["gap"].to_numpy()[closing]
    open_at_end = exit_time.isna().to_numpy()
    trades = pd.DataFrame({
        "coin": hourly["coin"].iloc[0], "perp_side": q[opening], "entry_time": entry_time, "exit_time": exit_time,
        # an open trade's hours run to the last row (held so far)
        "hours": (exit_time.fillna(times.iloc[-1]) - entry_time) / HOUR, **sums,
        "open_at_end": open_at_end, "closed_at_gap": closed_at_gap,
    })
    trades["total"] = trades[COMPONENTS].sum(axis=1)
    return trades[TRADE_COLUMNS]


def trades_from_hourly(hourly: pd.DataFrame) -> pd.DataFrame:
    """One row per trade (entry row a to exit row b inclusive, hours = b - a); a trade still open at the last
    row has exit_time NaT, open_at_end True and no exit fill charged."""
    per_coin = [_coin_trades(group) for _, group in hourly.groupby("coin", sort=False)]
    trades = [frame for frame in per_coin if not frame.empty]
    return pd.concat(trades, ignore_index=True) if trades else pd.DataFrame(columns=TRADE_COLUMNS)
