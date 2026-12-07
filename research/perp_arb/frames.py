"""The market frame contract (hourly, one row per coin and settlement hour) and the risk inputs around it.

Every backtest level produces these columns: time (UTC hour = settlement time floored), coin, premium,
funding_rate, fits, regime_id, r_8h, tradable. `tradable` is True only for an hour whose funding record is
present AND matches the current Phi (so x* and delta are defined); a missing hour or a Phi-mismatch hour is
never tradable, so the engine is forced flat there and no NaN reaches a P&L. executable_base (L2) adds the
hourly perp/spot marks and the measured half-spreads to the same frame.

Inputs are built once per coin: funding_base and executable_base hold everything that does not depend on the r
assumption or the assumed half-spread (so the candles are fetched once per leg); with_rate and
with_assumed_half_spread then make a frame of one grid point by cheap column assignment on a copy.
"""
from collections.abc import Sequence

import numpy as np
import pandas as pd

from research.data.candle_fetch import fetch_candles_chunked
from research.marketdata.coins import dex_of, ticker_of
from research.marketdata.data import load_funding, load_trades
from research.perp_arb.funding_function import check_funding_records, rate_8h_from_annual
from research.perp_arb.pairs import spot_pair_of
from research.perp_arb.spread import SPREAD_COLUMNS, daily_effective_spread

FRAME_COLUMNS = ["time", "coin", "premium", "funding_rate", "fits", "regime_id", "r_8h", "tradable"]
BASE_COLUMNS = [name for name in FRAME_COLUMNS if name != "r_8h"]
CANDLE_FIELDS = {"o": "open", "h": "high", "l": "low", "c": "close"}
HOUR = pd.Timedelta(hours=1)
PRICE_COLUMNS = ["perp_open", "perp_close", "perp_high", "perp_low", "spot_close", "exec_premium"]
MEASURED_COLUMNS = ["spot_measured_half_spread", "perp_measured_half_spread"]
UNKNOWN_COIN_PREFIX = "unknown coin(s)"


def load_rate_csv(path: str) -> pd.Series:
    """CSV with columns time, r_annual -> r_annual Series indexed by UTC time (sorted, unique, no gaps in values)."""
    table = pd.read_csv(path)
    rate = pd.Series(table["r_annual"].astype(float).to_numpy(),
                     index=pd.DatetimeIndex(pd.to_datetime(table["time"], utc=True), name="time")).sort_index()
    if rate.isna().any() or not rate.index.is_unique:
        raise ValueError(f"{path}: r_annual must be numeric and every time unique")
    return rate


def rate_on_grid(rate: pd.Series, times: pd.DatetimeIndex) -> np.ndarray:
    """r_8h at each hour: the last CSV value at or before it. ValueError if an hour precedes the first CSV row."""
    on_grid = rate.reindex(times, method="ffill")
    if on_grid.isna().any():
        raise ValueError(f"hour {times[on_grid.isna().to_numpy()][0]} precedes the first rate row {rate.index[0]}")
    return rate_8h_from_annual(on_grid.to_numpy())


def load_checked_funding(coins: Sequence[str], start, end, *, source=None) -> pd.DataFrame:
    """The funding records of coins in [start, end) (load_funding), time floored to the hour, checked against Phi
    (funding_function.check_funding_records: fits, fits_legacy, regime_id). Load and check once per run; every r
    assumption reuses them (funding_frame). ValueError if a coin has no record or two records share an hour."""
    records = load_funding(list(coins), start, end, source=source)
    present = set(records["coin"])
    absent = [coin for coin in coins if coin not in present]
    if absent:
        raise ValueError(f"no funding records for {', '.join(absent)} in [{start}, {end})")
    records = records.assign(time=records["time"].dt.floor("h"))
    if records.duplicated(["coin", "time"]).any():
        raise ValueError("two funding records fall in the same hour")
    return check_funding_records(records)


def funding_base(checked: pd.DataFrame) -> pd.DataFrame:
    """The L0/L1 market frame without r_8h (BASE_COLUMNS), from load_checked_funding records: full hourly grid per
    coin (coins sorted) from its first to its last funding record.

    Holes get NaN premium and funding, fits False, tradable False and the previous row's regime_id. Each coin's
    grid ends at its own last record (trailing gaps are not padded), so coins' grids are not aligned: later code
    must not assume they are. Nothing here depends on r: with_rate adds it.
    # shortcut: legacy-regime hours excluded, not re-priced; upgrade if the owner wants 2023 hours priced under
    LEGACY_OFFSET
    """
    per_coin = []
    for coin, group in checked.groupby("coin", sort=True):
        grid = pd.date_range(group["time"].min(), group["time"].max(), freq="h", name="time")
        hourly = group.set_index("time").reindex(grid)
        hourly["coin"] = coin
        hourly["fits"] = hourly["fits"].eq(True)
        hourly["regime_id"] = hourly["regime_id"].ffill().astype(int)
        per_coin.append(hourly.reset_index())
    frame = pd.concat(per_coin, ignore_index=True)
    frame["tradable"] = frame["fits"] & frame["premium"].notna() & frame["funding_rate"].notna()
    return frame[BASE_COLUMNS]


def with_rate(base: pd.DataFrame, r: float | pd.Series) -> pd.DataFrame:
    """A copy of a funding_base / executable_base frame with its r_8h column (FRAME_COLUMNS order).

    r is an annual constant or an hourly r_annual Series (load_rate_csv: the last value at or before each hour;
    ValueError if an hour precedes the first row).
    """
    frame = base.copy()
    r_8h = (rate_on_grid(r, pd.DatetimeIndex(frame["time"])) if isinstance(r, pd.Series)
            else rate_8h_from_annual(r))
    frame.insert(frame.columns.get_loc("regime_id") + 1, "r_8h", r_8h)
    return frame


def funding_frame(checked: pd.DataFrame, r: float | pd.Series) -> pd.DataFrame:
    """The L0/L1 market frame (FRAME_COLUMNS) of one r assumption: with_rate(funding_base(checked), r)."""
    return with_rate(funding_base(checked), r)


def excluded_hour_counts(frame: pd.DataFrame, checked: pd.DataFrame) -> pd.DataFrame:
    """Per coin, the hours that are not tradable and why: n_missing (a hole in the funding_frame grid), n_legacy
    (record fits the pre-current rate = premium + LEGACY_OFFSET), n_mismatch (a record fitting neither formula);
    checked: the load_checked_funding records the frame was built from."""
    legacy = ~checked["fits"] & checked["fits_legacy"]
    mismatch = ~checked["fits"] & ~checked["fits_legacy"]
    counts = pd.DataFrame({"coin": checked["coin"], "n_legacy": legacy, "n_mismatch": mismatch}).groupby("coin").sum()
    counts.insert(0, "n_missing", frame["premium"].isna().groupby(frame["coin"]).sum())
    return counts.reindex(sorted(frame["coin"].unique()), fill_value=0).astype(int).reset_index()


def candle_bars(client, coins: Sequence[str], start_ms: int, end_ms: int, interval: str) -> pd.DataFrame:
    """Candles: coin, time (bar open, UTC), open, high, low, close (floats). Spot pairs ("@142") work like perps."""
    rows = []
    for coin in coins:
        for bar in fetch_candles_chunked(client, dex_of(coin), ticker_of(coin), start_ms, end_ms, interval=interval):
            rows.append({"coin": coin, "time": pd.Timestamp(int(bar["t"]), unit="ms", tz="UTC"),
                         **{name: float(bar[key]) for key, name in CANDLE_FIELDS.items()}})
    return pd.DataFrame(rows, columns=["coin", "time", *CANDLE_FIELDS.values()])


def daily_extremes(client, coins: Sequence[str], start_ms: int, end_ms: int) -> pd.DataFrame:
    """Perp daily candles: coin, time (bar open, UTC), open, high, low, close (floats)."""
    return candle_bars(client, coins, start_ms, end_ms, "1d")


def measured_spreads(coins: Sequence[str], start, end, *, source=None) -> pd.DataFrame:
    """spread.daily_effective_spread over the collected trades of each coin and its Hyperliquid spot pair.
    A name the source does not know yields no rows (the arb coins are not collected yet).
    # shortcut: matches data.py's "unknown coin" ValueError text, upgrade to a data.py known-coins helper when a
    third caller needs it"""
    names = dict.fromkeys(name for coin in coins for name in (coin, spot_pair_of(coin).pair))
    collected = []
    for name in names:
        try:
            collected.append(load_trades(name, start, end, source=source))
        except ValueError as error:
            if not str(error).startswith(UNKNOWN_COIN_PREFIX):
                raise
    if not collected:
        return pd.DataFrame(columns=SPREAD_COLUMNS)
    return daily_effective_spread(pd.concat(collected, ignore_index=True))


def _measured_half_spread(spreads: pd.DataFrame, names: pd.Series, bar_open: pd.Series) -> np.ndarray:
    """Half of the measured eq. 22 spread of each row's coin on the UTC day BEFORE the day its bar opened (the
    estimate of a day uses all its trades, so it is only known once the day is complete); NaN where none."""
    known = spreads.dropna(subset=["spread"])
    # to_datetime: an empty table (nothing collected) has an object "day" column
    next_day = pd.to_datetime(known["day"], utc=True).dt.floor("D").dt.as_unit("ns") + pd.Timedelta(days=1)
    lookup = pd.Series(known["spread"].to_numpy(dtype=float) / 2,
                       index=pd.MultiIndex.from_arrays([known["coin"], next_day]))
    wanted = pd.MultiIndex.from_arrays([names, bar_open.dt.floor("D").dt.as_unit("ns")])
    return lookup.reindex(wanted).to_numpy()


def executable_base(funding: pd.DataFrame, client, spreads: pd.DataFrame) -> pd.DataFrame:
    """The L2 market frame before the assumed half-spread: a funding frame plus Hyperliquid hourly perp and spot bars
    (fetched once per coin and leg) and the measured half-spreads.

    Row h takes the bar that opens at h - 1h and closes at settlement h, so with the one-hour lag the entry mark is
    the close of the bar after the decision. Added columns: perp_open, perp_close, perp_high, perp_low (the
    adverse-move input), spot_close, exec_premium = perp_close / spot_close - 1 (the diagnostic decision signal),
    spot_measured_half_spread, perp_measured_half_spread (half the measured eq. 22 spread of the PREVIOUS complete UTC
    day before the bar's opening day, so no row uses trades from its own day; NaN where none) and spread_assumed
    (True when either leg has no measurement, so uses the assumption). A coin's rows are trimmed to the span of its
    perp bars; inside it a row lacking either close keeps NaN prices and is not tradable, so a spot pair listed
    after the perp has no tradable hours before its listing. with_assumed_half_spread finishes the frame.
    # shortcut: a window ending near now may join the still-open bar's non-final close; irrelevant for historical
    runs, upgrade (drop the last bar) when the frame is built live
    """
    per_coin = []
    for coin, rows in funding.groupby("coin", sort=True):
        pair = spot_pair_of(coin).pair
        start_ms = int((rows["time"].min() - HOUR).timestamp() * 1000)
        end_ms = int(rows["time"].max().timestamp() * 1000)
        bars = candle_bars(client, [coin, pair], start_ms, end_ms, "1h")
        perp, spot = (bars[bars["coin"] == name].set_index("time") for name in (coin, pair))
        if perp.empty:
            raise ValueError(f"no hourly perp candles for {coin} in the funding frame's span")
        rows = rows.assign(bar_open=rows["time"] - HOUR).set_index("bar_open")
        rows = rows.loc[perp.index.min():perp.index.max()]
        rows = rows.join(perp[["open", "high", "low", "close"]].add_prefix("perp_")).join(spot["close"].rename("spot_close"))
        per_coin.append(rows.reset_index())
    frame = pd.concat(per_coin, ignore_index=True)
    frame["exec_premium"] = frame["perp_close"] / frame["spot_close"] - 1
    frame["tradable"] = frame["tradable"] & frame["perp_close"].notna() & frame["spot_close"].notna()
    pairs = frame["coin"].map(lambda coin: spot_pair_of(coin).pair)
    for leg, names in (("spot", pairs), ("perp", frame["coin"])):
        frame[f"{leg}_measured_half_spread"] = _measured_half_spread(spreads, names, frame["bar_open"])
    frame["spread_assumed"] = frame[MEASURED_COLUMNS].isna().any(axis=1)
    return frame[[*funding.columns, *PRICE_COLUMNS, *MEASURED_COLUMNS, "spread_assumed"]]


def check_assumed_half_spread(assumed_half_spread: float) -> None:
    if not (np.isfinite(assumed_half_spread) and assumed_half_spread >= 0):
        raise ValueError(f"assumed_half_spread must be finite and >= 0, got {assumed_half_spread}")


def with_assumed_half_spread(base: pd.DataFrame, assumed_half_spread: float) -> pd.DataFrame:
    """The L2 market frame of an executable_base frame: a copy with spot_half_spread and perp_half_spread (per fill,
    fractions of price) = the measured half-spread, else assumed_half_spread (the first collected day is assumed). The
    measured columns are dropped."""
    check_assumed_half_spread(assumed_half_spread)
    frame = base.drop(columns=MEASURED_COLUMNS)
    at = frame.columns.get_loc("spread_assumed")
    for leg in ("perp", "spot"):         # perp first: spot then lands before it
        measured = base[f"{leg}_measured_half_spread"].to_numpy()
        frame.insert(at, f"{leg}_half_spread", np.where(np.isnan(measured), assumed_half_spread, measured))
    return frame


def executable_frame(funding: pd.DataFrame, client, spreads: pd.DataFrame, assumed_half_spread: float) -> pd.DataFrame:
    """The L2 market frame of one assumed half-spread: with_assumed_half_spread(executable_base(...)). A grid
    builds the base once instead (run_ladder)."""
    return with_assumed_half_spread(executable_base(funding, client, spreads), assumed_half_spread)


def max_leverages(client, coins: Sequence[str]) -> dict[str, float]:
    """maxLeverage per coin from meta(); ValueError naming the coins meta() does not list."""
    max_leverage = {asset["name"]: asset["maxLeverage"] for asset in client.meta()["universe"]}
    absent = [coin for coin in coins if coin not in max_leverage]
    if absent:
        raise ValueError(f"not in meta(): {', '.join(absent)}")
    return {coin: max_leverage[coin] for coin in coins}


def maintenance_margin(max_leverage: float) -> float:
    """1 / (2 * maxLeverage).
    # shortcut: first margin tier only (1k-10k is far below every tier bound), upgrade when position notional
    can reach a tier's lowerBound"""
    return 1 / (2 * max_leverage)
