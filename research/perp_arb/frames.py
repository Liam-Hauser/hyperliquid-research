"""The market frame contract (hourly, one row per coin and settlement hour) and the risk inputs around it.

Every backtest level produces these columns: time (UTC hour = settlement time floored), coin, premium,
funding_rate, fits, regime_id, r_8h, tradable. `tradable` is True only for an hour whose funding record is
present AND matches the current Phi (so x* and delta are defined); a missing hour or a Phi-mismatch hour is
never tradable, so the engine is forced flat there and no NaN reaches a P&L.
"""
from collections.abc import Sequence

import numpy as np
import pandas as pd

from research.data.candle_fetch import fetch_candles_chunked
from research.marketdata.coins import dex_of, ticker_of
from research.marketdata.data import load_funding
from research.perp_arb.funding_function import check_funding_records, rate_8h_from_annual

FRAME_COLUMNS = ["time", "coin", "premium", "funding_rate", "fits", "regime_id", "r_8h", "tradable"]
CANDLE_FIELDS = {"o": "open", "h": "high", "l": "low", "c": "close"}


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


def funding_frame(coins: Sequence[str], start, end, r: float | pd.Series, *, source=None) -> pd.DataFrame:
    """The L0/L1 market frame: full hourly grid per coin from its first to its last funding record.

    r is an annual constant or an hourly r_annual Series (load_rate_csv). Holes get NaN premium and funding,
    fits False, tradable False and the previous row's regime_id. Each coin's grid ends at its own last record
    (trailing gaps are not padded), so coins' grids are not aligned: later code must not assume they are.
    # shortcut: legacy-regime hours excluded, not re-priced; upgrade if the owner wants 2023 hours priced under LEGACY_OFFSET
    """
    records = load_funding(list(coins), start, end, source=source)
    present = set(records["coin"])
    absent = [coin for coin in coins if coin not in present]
    if absent:
        raise ValueError(f"no funding records for {', '.join(absent)} in [{start}, {end})")
    records = records.assign(time=records["time"].dt.floor("h"))
    if records.duplicated(["coin", "time"]).any():
        raise ValueError("two funding records fall in the same hour")
    checked = check_funding_records(records)
    per_coin = []
    for coin, group in checked.groupby("coin", sort=True):
        grid = pd.date_range(group["time"].min(), group["time"].max(), freq="h", name="time")
        hourly = group.set_index("time").reindex(grid)
        hourly["coin"] = coin
        hourly["fits"] = hourly["fits"].eq(True)
        hourly["regime_id"] = hourly["regime_id"].ffill().astype(int)
        hourly["r_8h"] = rate_on_grid(r, grid) if isinstance(r, pd.Series) else rate_8h_from_annual(r)
        per_coin.append(hourly.reset_index())
    frame = pd.concat(per_coin, ignore_index=True)
    frame["tradable"] = frame["fits"] & frame["premium"].notna() & frame["funding_rate"].notna()
    return frame[FRAME_COLUMNS]


def excluded_hour_counts(frame: pd.DataFrame) -> pd.DataFrame:
    """Per coin, the hours that are not tradable and why: n_missing (no record), n_legacy (record fits the
    pre-current rate = premium + LEGACY_OFFSET), n_mismatch (a record fitting neither formula)."""
    present = frame[frame["premium"].notna()]
    checked = check_funding_records(present[["time", "coin", "funding_rate", "premium"]])
    legacy = ~checked["fits"] & checked["fits_legacy"]
    mismatch = ~checked["fits"] & ~checked["fits_legacy"]
    counts = pd.DataFrame({"coin": checked["coin"], "n_legacy": legacy, "n_mismatch": mismatch}).groupby("coin").sum()
    counts.insert(0, "n_missing", frame["premium"].isna().groupby(frame["coin"]).sum())
    return counts.reindex(sorted(frame["coin"].unique()), fill_value=0).astype(int).reset_index()


def daily_extremes(client, coins: Sequence[str], start_ms: int, end_ms: int) -> pd.DataFrame:
    """Perp daily candles: coin, time (bar open, UTC), open, high, low, close (floats)."""
    rows = []
    for coin in coins:
        for bar in fetch_candles_chunked(client, dex_of(coin), ticker_of(coin), start_ms, end_ms, interval="1d"):
            rows.append({"coin": coin, "time": pd.Timestamp(int(bar["t"]), unit="ms", tz="UTC"),
                         **{name: float(bar[key]) for key, name in CANDLE_FIELDS.items()}})
    return pd.DataFrame(rows, columns=["coin", "time", *CANDLE_FIELDS.values()])


def maintenance_margins(client, coins: Sequence[str]) -> dict[str, float]:
    """1 / (2 * maxLeverage) per coin from meta().
    # shortcut: first margin tier only (1k-10k is far below every tier bound), upgrade when position notional
    can reach a tier's lowerBound"""
    max_leverage = {asset["name"]: asset["maxLeverage"] for asset in client.meta()["universe"]}
    absent = [coin for coin in coins if coin not in max_leverage]
    if absent:
        raise ValueError(f"not in meta(): {', '.join(absent)}")
    return {coin: 1 / (2 * max_leverage[coin]) for coin in coins}
