"""Aave stablecoin borrow rates as the arbitrageur's interest rate (He et al., Fundamentals of Perpetual Futures, 4.1).

The paper's r is the daily average Aave rate over USDC, USDT and DAI. The borrow rate is used here: the trade is nearly
always long spot / short perp, so it borrows cash. Source: DefiLlama's public API (no key), Aave v3 on Ethereum, one
snapshot a day since 2023-02. HyperLend (the Aave v3 fork on HyperEVM) starts only in 2025-03, so it cannot cover the
funding history.
"""
import pandas as pd
import requests

COINS = ("USDC", "USDT", "DAI")
POOLS_URL = "https://yields.llama.fi/pools"
CHART_URL = "https://yields.llama.fi/chartLendBorrow/{pool}"
COMPOUNDING_PER_YEAR = 365
MAX_GAP = pd.Timedelta(days=3)


def simple_rate(apy_percent: pd.Series) -> pd.Series:
    """DefiLlama's compounded yearly yield (APY, %) -> simple yearly rate as a fraction (daily compounding)."""
    return COMPOUNDING_PER_YEAR * ((1 + apy_percent / 100) ** (1 / COMPOUNDING_PER_YEAR) - 1)


def find_pools(pools: list[dict]) -> dict[str, str]:
    """DefiLlama pool id per coin: the largest Aave v3 Ethereum pool of that symbol. ValueError if one is missing."""
    found = {}
    for coin in COINS:
        matches = [pool for pool in pools
                   if (pool["project"], pool["chain"], pool["symbol"].upper()) == ("aave-v3", "Ethereum", coin)]
        if not matches:
            raise ValueError(f"DefiLlama lists no Aave v3 Ethereum pool for {coin}")
        found[coin] = max(matches, key=lambda pool: pool.get("tvlUsd") or 0)["pool"]
    return found


def rate_table(charts: dict[str, list[dict]]) -> pd.DataFrame:
    """Simple yearly borrow rate per coin and their mean r_annual (over the coins listed that day), indexed by the UTC
    midnight after each snapshot's day: the moment it is certainly known, so no hour uses a later snapshot. ValueError
    if the days have a gap above MAX_GAP (the backtest would carry one old rate over it)."""
    columns = {}
    for coin, rows in charts.items():
        frame = pd.DataFrame(rows)
        rate = pd.Series(simple_rate(frame["apyBaseBorrow"].astype(float)).to_numpy(),
                         index=pd.DatetimeIndex(pd.to_datetime(frame["timestamp"], utc=True))).dropna().sort_index()
        columns[coin] = rate.groupby(rate.index.floor("D")).last()
    table = pd.DataFrame(columns)
    table["r_annual"] = table.mean(axis=1)
    table.index = pd.DatetimeIndex(table.index + pd.Timedelta(days=1), name="time")
    gaps = table.index.to_series().diff()
    if (gaps > MAX_GAP).any():
        raise ValueError(f"no Aave rate for {gaps.max()} before {gaps.idxmax()}")
    return table


def fetch_borrow_rates(session: requests.Session | None = None) -> pd.DataFrame:
    """rate_table of the whole history DefiLlama has (4 requests). HTTP errors are raised."""
    session = session or requests.Session()

    def get(url: str) -> list[dict]:
        response = session.get(url, timeout=60)
        response.raise_for_status()
        return response.json()["data"]

    return rate_table({coin: get(CHART_URL.format(pool=pool)) for coin, pool in find_pools(get(POOLS_URL)).items()})
