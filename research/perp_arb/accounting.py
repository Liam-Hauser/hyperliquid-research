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
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

HOURLY_COLUMNS = ["time", "coin", "held", "r_8h", "convergence_pnl", "funding_pnl", "rate_pnl", "borrow_pnl",
                  "fee_pnl", "spread_pnl", "total", "gap"]
TRADE_COLUMNS = ["coin", "perp_side", "entry_time", "exit_time", "hours", "convergence_pnl", "funding_pnl",
                 "rate_pnl", "borrow_pnl", "fee_pnl", "spread_pnl", "total", "open_at_end", "closed_at_gap"]
COMPONENTS = ["convergence_pnl", "funding_pnl", "rate_pnl", "borrow_pnl", "fee_pnl", "spread_pnl"]
HOUR_MS = 3_600_000
SPREAD_COLUMNS = ("spot_half_spread", "perp_half_spread")


def _absent() -> np.ndarray:
    """The arrays of the marks a frame does not have."""
    return np.empty(0)


@dataclass(frozen=True)
class MarketArrays:
    """One coin's market frame as the arrays hourly_arrays reads, extracted and validated once per frame (not once
    per position path). times / coin are the frame's own columns for building output frames; the rest are float64
    except time_ms (int64 epoch ms) and tradable (bool)."""
    times: pd.DatetimeIndex
    coin: str
    time_ms: np.ndarray
    tradable: np.ndarray
    funding_rate: np.ndarray
    r_8h: np.ndarray
    half_spread: np.ndarray
    marks: str
    premium_change: np.ndarray = field(default_factory=_absent)           # premium marks: p_h - p_{h-1}
    perp_close: np.ndarray = field(default_factory=_absent)               # price marks: the closes and their changes
    spot_close: np.ndarray = field(default_factory=_absent)
    perp_change: np.ndarray = field(default_factory=_absent)
    spot_change: np.ndarray = field(default_factory=_absent)


def _previous(values: np.ndarray, first) -> np.ndarray:
    """values shifted down one row (row 0 = first), in values' own dtype."""
    previous = np.empty_like(values)
    previous[:1] = first
    previous[1:] = values[:-1]
    return previous


def market_arrays(frame: pd.DataFrame, marks: str = "premium") -> MarketArrays:
    """The arrays of one coin's frame (rows in time order). marks: "premium" (L0/L1) or "prices" (L2, perp_close and
    spot_close columns). ValueError if marks is unknown, the frame has several coins, its times are not strictly
    increasing, or it has only one of the two half-spread columns (both or neither; neither means 0)."""
    if marks not in ("premium", "prices"):
        raise ValueError(f"marks must be 'premium' or 'prices', got {marks!r}")
    if frame["coin"].nunique() != 1:
        raise ValueError("market_arrays takes one coin's frame")
    if not (frame["time"].is_monotonic_increasing and frame["time"].is_unique):
        raise ValueError(f"{frame['coin'].iloc[0]}: frame times must be strictly increasing")
    spread_columns = [name for name in SPREAD_COLUMNS if name in frame]
    if len(spread_columns) == 1:
        raise ValueError(f"only {spread_columns[0]} is present; give both half-spread columns or neither")
    times = pd.DatetimeIndex(frame["time"])
    half_spread = sum((frame[name].to_numpy(dtype=float) for name in spread_columns), np.zeros(len(frame)))
    fields = {}
    if marks == "premium":
        premium = frame["premium"].to_numpy(dtype=float)
        fields["premium_change"] = premium - _previous(premium, np.nan)
    else:
        perp, spot = frame["perp_close"].to_numpy(dtype=float), frame["spot_close"].to_numpy(dtype=float)
        fields.update(perp_close=perp, spot_close=spot, perp_change=perp - _previous(perp, np.nan),
                      spot_change=spot - _previous(spot, np.nan))
    return MarketArrays(
        times=times, coin=str(frame["coin"].iloc[0]), time_ms=times.as_unit("ms").asi8,
        tradable=frame["tradable"].to_numpy(dtype=bool), funding_rate=frame["funding_rate"].to_numpy(dtype=float),
        r_8h=frame["r_8h"].to_numpy(dtype=float), half_spread=half_spread, marks=marks, **fields)


def _price_step(market: MarketArrays, opening: np.ndarray) -> np.ndarray:
    """(F_h - F_{h-1})/F_a - (S_h - S_{h-1})/S_a, with a the entry row of the trade held at h-1."""
    entry_row = np.maximum.accumulate(np.where(opening, np.arange(len(opening)), 0))   # rows rise: a forward fill
    entry_of_prev = _previous(entry_row, 0)
    return (market.perp_change / market.perp_close[entry_of_prev]
            - market.spot_change / market.spot_close[entry_of_prev])


def hourly_arrays(market: MarketArrays, held: np.ndarray, fee_per_fill: float, *, borrow_8h: float = 0.0,
                  short_spot_earns_r: bool = False) -> dict[str, np.ndarray]:
    """Hourly P&L components of one coin's positions (held aligned with the market's rows), as arrays:
    {"held" (int8), "r_8h", the COMPONENTS, "total", "gap" (bool)}: HOURLY_COLUMNS without time and coin.

    fee_per_fill = round_trip_cost / 2 (fees only; half-spreads come from the market's spot_half_spread and
    perp_half_spread columns when present, else 0). short_spot_earns_r: credit +r_8h/8 to a long-perp / short-spot
    hour (paper-ideal) instead of 0 (conservative); see the module docstring. ValueError if held is nonzero on a
    non-tradable row (the strategy forces flat there) or if a cost is not finite where it is charged.
    """
    if not (np.isfinite(fee_per_fill) and np.isfinite(borrow_8h)):
        raise ValueError(f"fee_per_fill {fee_per_fill} and borrow_8h {borrow_8h} must be finite")
    held = np.asarray(held)
    if len(held) != len(market.time_ms):
        raise ValueError(f"held has {len(held)} rows, the frame {len(market.time_ms)}")
    if not np.isin(held, (-1, 0, 1)).all():
        raise ValueError("held must be -1, 0 or +1")
    if (held[~market.tradable] != 0).any():
        raise ValueError("held is nonzero on a non-tradable row")

    q = held.astype(float)
    q_prev = _previous(q, 0.0)
    fills = np.abs(q - q_prev)
    bad_cost = (fills > 0) & ~np.isfinite(market.half_spread)
    if bad_cost.any():
        raise ValueError(f"{market.coin}: non-finite half-spread on a fill row at "
                         f"{market.times[int(np.argmax(bad_cost))]}")
    step = (market.premium_change if market.marks == "premium"
            else _price_step(market, (q != 0) & (q != q_prev)))
    # (raw value, rows that need it); a needed NaN mark or rate is a gap
    raw = {
        # shortcut: a trade closed at gap row g exits at row g-1's mark, set before the gap was known (mildly
        # optimistic look-ahead; gaps are rare and closed_at_gap trades are counted), upgrade to the first mark
        # after the gap if gaps prove common
        "convergence_pnl": (np.where(market.tradable, q_prev * step, np.nan), q_prev != 0),
        "funding_pnl": (-q * market.funding_rate, q != 0),
        # shortcut: without short_spot_earns_r the short-sale proceeds earn no r (taken as not usable as collateral),
        # upgrade if Hyperliquid spot margin lets the proceeds back the short
        "rate_pnl": (market.r_8h / 8 * (q if short_spot_earns_r else np.minimum(q, 0.0)), q != 0),
        "borrow_pnl": (np.full(len(q), -borrow_8h / 8), q == 1),
        "fee_pnl": (-fills * fee_per_fill, fills > 0),
        "spread_pnl": (-fills * market.half_spread, fills > 0),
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
    return {"held": held.astype(np.int8, copy=False), "r_8h": market.r_8h, **components, "total": total, "gap": gap}


def hourly_frame(market: MarketArrays, hourly: dict[str, np.ndarray]) -> pd.DataFrame:
    """The HOURLY_COLUMNS frame of hourly_arrays (report cells only: the hot path stays on arrays)."""
    return pd.DataFrame({"time": market.times, "coin": market.coin, **hourly}, columns=HOURLY_COLUMNS)


def hourly_pnl(frame: pd.DataFrame, held: np.ndarray, fee_per_fill: float, *, marks: str = "premium",
               borrow_8h: float = 0.0, short_spot_earns_r: bool = False) -> pd.DataFrame:
    """hourly_arrays of one coin's frame as a HOURLY_COLUMNS frame (ValueError as market_arrays and hourly_arrays)."""
    market = market_arrays(frame, marks)
    return hourly_frame(market, hourly_arrays(market, held, fee_per_fill, borrow_8h=borrow_8h,
                                              short_spot_earns_r=short_spot_earns_r))


def trade_arrays(hourly: dict[str, np.ndarray], time_ms: np.ndarray) -> dict[str, np.ndarray]:
    """Trades of one coin as arrays, one entry per trade in time order (hourly: hourly_arrays, time_ms: its rows).
    Row h's funding, rate, borrow and opening fill go to the trade held at h; its convergence and closing fill go to
    the trade held at h-1 (a flip row splits its two fills one each). A trade runs from entry_row to last_row
    inclusive (hours = last - entry): its exit row, or for one still open at the last row (open_at_end True) the
    last row, with no exit fill charged.

    Keys: perp_side (int8), entry_row and last_row (int32), hours (float), the COMPONENTS and total (float),
    open_at_end and closed_at_gap (bool).
    """
    held = hourly["held"]
    q = held
    q_prev = _previous(q, 0)
    fills = np.abs(q - q_prev)
    opening = (q != 0) & (q != q_prev)
    closing = (q_prev != 0) & (q != q_prev)
    entry_row = np.flatnonzero(opening).astype(np.int32)
    n_trades = len(entry_row)
    trade_id = np.cumsum(opening, dtype=np.int32) - 1
    own = q != 0
    held_before = q_prev != 0
    prev_id = _previous(trade_id, 0)
    per_fill = np.divide(1.0, fills, out=np.zeros(len(q)), where=fills > 0)

    def to_trades(values: np.ndarray, mask: np.ndarray, ids: np.ndarray) -> np.ndarray:
        return np.bincount(ids[mask], weights=values[mask], minlength=n_trades)

    sums = {}
    for name in COMPONENTS:
        values = hourly[name]
        if name in ("fee_pnl", "spread_pnl"):
            sums[name] = (to_trades(values * per_fill, opening, trade_id)
                          + to_trades(values * per_fill, closing, prev_id))
        elif name == "convergence_pnl":
            sums[name] = to_trades(values, held_before, prev_id)
        else:
            sums[name] = to_trades(values, own, trade_id)
    total = sums[COMPONENTS[0]].copy()
    for name in COMPONENTS[1:]:
        total += sums[name]

    closing_rows = np.flatnonzero(closing)
    exit_row = np.full(n_trades, -1, dtype=np.int32)
    exit_row[prev_id[closing_rows]] = closing_rows
    closed_at_gap = np.zeros(n_trades, dtype=bool)
    closed_at_gap[prev_id[closing_rows]] = hourly["gap"][closing_rows]
    open_at_end = exit_row < 0
    last_row = np.where(open_at_end, len(q) - 1, exit_row).astype(np.int32)
    return {"perp_side": q[entry_row], "entry_row": entry_row, "last_row": last_row,
            "hours": (time_ms[last_row] - time_ms[entry_row]) / HOUR_MS, **sums, "total": total,
            "open_at_end": open_at_end, "closed_at_gap": closed_at_gap}


def trades_frame(times: pd.DatetimeIndex, coin: str, trades: dict[str, np.ndarray]) -> pd.DataFrame:
    """The TRADE_COLUMNS frame of trade_arrays (report cells only; times: the rows' times); empty without trades."""
    if not len(trades["entry_row"]):
        return pd.DataFrame(columns=TRADE_COLUMNS)
    return pd.DataFrame({
        "coin": coin, "perp_side": trades["perp_side"].astype(np.int64), "entry_time": times[trades["entry_row"]],
        "exit_time": times[trades["last_row"]].where(~trades["open_at_end"]),      # NaT for an open trade
        **{name: trades[name] for name in ("hours", *COMPONENTS, "total", "open_at_end", "closed_at_gap")},
    }, columns=TRADE_COLUMNS)


def trades_from_hourly(hourly: pd.DataFrame) -> pd.DataFrame:
    """trade_arrays of a one-coin HOURLY_COLUMNS frame, as a TRADE_COLUMNS frame (ValueError for several coins)."""
    if hourly["coin"].nunique() != 1:
        raise ValueError("trades_from_hourly takes one coin's frame")
    times = pd.DatetimeIndex(hourly["time"])
    arrays = {name: hourly[name].to_numpy() for name in ("held", "gap", *COMPONENTS)}
    return trades_frame(times, str(hourly["coin"].iloc[0]), trade_arrays(arrays, times.as_unit("ms").asi8))
