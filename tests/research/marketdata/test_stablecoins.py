"""Stablecoin per coin and the USDC spot pair that converts it; no network."""
import pytest

from research.marketdata.stablecoins import QuoteInfo, is_spot, resolve_quotes

SPOT = {
    "tokens": [{"index": 0, "name": "USDC", "szDecimals": 8}, {"index": 360, "name": "USDH", "szDecimals": 2},
               {"index": 235, "name": "USDE", "szDecimals": 2}, {"index": 1, "name": "PURR", "szDecimals": 0}],
    "universe": [{"tokens": [1, 0], "name": "PURR/USDC", "index": 0},
                 {"tokens": [360, 0], "name": "@230", "index": 230},
                 {"tokens": [1, 360], "name": "@232", "index": 232},     # PURR/USDH: not the one we want
                 {"tokens": [235, 0], "name": "@150", "index": 150}],
}
COLLATERAL = {None: 0, "xyz": 0, "flx": 360, "hyna": 235, "odd": 999}


class Client:
    def __init__(self):
        self.meta_calls = []

    def spot_meta(self):
        return SPOT

    def meta(self, dex=None):
        self.meta_calls.append(dex)
        return {"universe": [], "collateralToken": COLLATERAL[dex]}


def test_resolves_stablecoins_and_pairs_with_one_meta_call_per_dex():
    client = Client()
    q = resolve_quotes(client, ["BTC", "ETH", "xyz:NVDA", "flx:GOLD", "flx:OIL", "hyna:X"])
    assert q.stable_of == {"BTC": "USDC", "ETH": "USDC", "xyz:NVDA": "USDC", "flx:GOLD": "USDH",
                           "flx:OIL": "USDH", "hyna:X": "USDE"}
    assert q.pair_of == {"USDE": "@150", "USDH": "@230"}
    assert q.labels == {"@150": "USDE/USDC", "@230": "USDH/USDC"}
    assert sorted(q.pair_coins) == ["@150", "@230"]
    assert q.pair_for("flx:GOLD") == "@230" and q.pair_for("BTC") is None
    assert sorted(client.meta_calls, key=str) == sorted([None, "xyz", "flx", "hyna"], key=str)


def test_all_usdc_needs_no_pairs_and_spot_coins_are_skipped():
    q = resolve_quotes(Client(), ["BTC", "@230"])
    assert q.pair_of == {} and q.stable_of == {"BTC": "USDC"}


def test_unknown_collateral_without_a_usdc_pair_fails_clearly():
    with pytest.raises(ValueError, match="no USDC spot pair"):
        resolve_quotes(Client(), ["odd:X"])


def test_is_spot():
    assert is_spot("@230") and is_spot("PURR/USDC")
    assert not is_spot("BTC") and not is_spot("xyz:NVDA")
