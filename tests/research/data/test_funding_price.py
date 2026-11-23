import pandas as pd
import pytest

from research.data import funding_price
from research.data.funding_price import hourly_funding_and_price, resolve_perp
from research.marketdata.stablecoins import StableMap
from research.marketdata.universe import CoinVolume

H = 3_600_000
STABLES = StableMap({"": "USDC", "xyz": "USDC", "io": "USDH"}, {"USDH": "@230"})


@pytest.fixture
def live_perps(monkeypatch):
    perps = [CoinVolume("xyz:NVDA", "hip3", 2_000.0), CoinVolume("io:NVDA", "hip3", 9_000.0),
             CoinVolume("km:NVDA", "hip3", 5_000.0), CoinVolume("BTC", "native", 1e9)]
    monkeypatch.setattr(funding_price, "list_perp_volumes", lambda client: perps)


def test_a_wire_name_passes_through_and_spot_is_refused(live_perps):
    assert resolve_perp(None, "xyz:NVDA", STABLES) == "xyz:NVDA"
    assert resolve_perp(None, "BTC", STABLES) == "BTC"
    with pytest.raises(ValueError, match="spot"):
        resolve_perp(None, "@230", STABLES)


def test_ticker_quote_picks_the_most_traded_perp_with_that_collateral(live_perps):
    assert resolve_perp(None, "nvda-usdh", STABLES) == "io:NVDA"
    # io:NVDA trades more but is priced in USDH; km's dex is unknown to the map ("?"), never a match
    assert resolve_perp(None, "NVDA-USDC", STABLES) == "xyz:NVDA"
    with pytest.raises(ValueError, match="no live perp"):
        resolve_perp(None, "NVDA-USDT", STABLES)


class FakeClient:
    def __init__(self, funding, candles):
        self.funding, self.candles = funding, candles

    def fetch_funding_history(self, dex, ticker, start_ms, end_ms):
        return [r for r in self.funding if start_ms <= r["time"] <= end_ms]

    def fetch_candles(self, dex, ticker, start_ms, end_ms, interval="1h"):
        return [c for c in self.candles if start_ms <= c["t"] < end_ms]


def test_hourly_frame_floors_funding_onto_bar_opens_and_annualises():
    client = FakeClient(funding=[{"time": 0 * H + 7, "fundingRate": "0.0001"},
                                 {"time": 1 * H + 3, "fundingRate": "-0.00005"}],
                        candles=[{"t": 0, "c": "100.5"}, {"t": H, "c": "101"}, {"t": 2 * H, "c": "99"}])
    df = hourly_funding_and_price(client, "xyz:NVDA", 0, 3 * H)
    assert list(df.columns) == ["funding_apr_pct", "close"]
    assert list(df.index) == list(pd.to_datetime([0, H, 2 * H], unit="ms", utc=True))
    assert df["funding_apr_pct"].iloc[0] == pytest.approx(0.0001 * 24 * 365 * 100)
    assert df["funding_apr_pct"].iloc[1] == pytest.approx(-0.00005 * 24 * 365 * 100)
    assert pd.isna(df["funding_apr_pct"].iloc[2]) and df["close"].tolist() == [100.5, 101.0, 99.0]


def test_an_empty_series_is_an_error_not_an_empty_plot():
    with pytest.raises(ValueError, match="no data for BTC"):
        hourly_funding_and_price(FakeClient([], [{"t": 0, "c": "1"}]), "BTC", 0, H)
