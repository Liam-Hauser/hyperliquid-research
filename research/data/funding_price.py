"""Hourly funding and price of one perp, straight from Hyperliquid's /info API (no database).

`resolve_perp` turns "NVDA-USDC" into the most-traded live perp's wire name; `hourly_funding_and_price`
returns its funding (annualised %) and hourly close on one UTC hourly index."""

from __future__ import annotations

import pandas as pd

from research.data.candle_fetch import fetch_candles_chunked
from research.data.funding_fetch import fetch_funding_paged
from research.marketdata.coins import dex_of, is_spot, ticker_of
from research.marketdata.stablecoins import StableMap
from research.marketdata.universe import CoinVolume, list_perp_volumes

HOURS_PER_YEAR = 24 * 365


def perp_matches(client, market: str, stables: StableMap) -> list[CoinVolume]:
    """Live perps (native and every HIP-3 dex) matching "TICKER-QUOTE", most-traded first."""
    ticker, quote = (part.upper() for part in market.rsplit("-", 1))
    matches = [c for c in list_perp_volumes(client)
               if ticker_of(c.name).upper() == ticker and stables.stable_of(c.name) == quote]
    return sorted(matches, key=lambda c: -c.day_ntl_vlm)


def resolve_perp(client, market: str, stables: StableMap) -> str:
    """Wire name for `market`: a wire name ("xyz:NVDA", "BTC") passes through; "TICKER-QUOTE" picks the
    most-traded live perp with that ticker and collateral. Raises ValueError for spot or no match."""
    if is_spot(market):
        raise ValueError(f"{market} is a spot pair: spot has no funding")
    if ":" in market or "-" not in market:
        return market
    matches = perp_matches(client, market, stables)
    if not matches:
        raise ValueError(f"no live perp matches {market}")
    return matches[0].name


def hourly_funding_and_price(client, coin: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    """UTC-hour-indexed frame with `funding_apr_pct` (hourly rate x 24 x 365 x 100, at each funding time)
    and `close` (the hourly bar's close, at its open time). Raises ValueError when either series is empty."""
    dex, ticker = dex_of(coin), ticker_of(coin)
    funding = pd.DataFrame(fetch_funding_paged(client, dex, ticker, start_ms, end_ms))
    candles = pd.DataFrame(fetch_candles_chunked(client, dex, ticker, start_ms, end_ms))
    if funding.empty or candles.empty:
        raise ValueError(f"no data for {coin} in range (funding {len(funding)}, candles {len(candles)})")
    # Funding times carry a few ms of jitter past the hour: floor them onto the bar open times.
    funding_apr_pct = pd.Series(
        funding["fundingRate"].astype(float).to_numpy() * HOURS_PER_YEAR * 100,
        index=pd.to_datetime(funding["time"], unit="ms", utc=True).dt.floor("h"), name="funding_apr_pct")
    close = pd.Series(candles["c"].astype(float).to_numpy(),
                      index=pd.to_datetime(candles["t"], unit="ms", utc=True), name="close")
    return pd.concat([funding_apr_pct, close], axis=1, sort=True)
