"""Stablecoin per coin and the USDC spot pair that converts it; no network."""
import pytest

from research.marketdata.stablecoins import NO_QUOTES, StableMap, load_stablecoins, resolve_quotes

SPOT = {
    "tokens": [{"index": 0, "name": "USDC", "szDecimals": 8}, {"index": 360, "name": "USDH", "szDecimals": 2},
               {"index": 235, "name": "USDE", "szDecimals": 2}, {"index": 1, "name": "PURR", "szDecimals": 0},
               {"index": 268, "name": "USDT0", "szDecimals": 2}],
    "universe": [{"tokens": [1, 0], "name": "PURR/USDC", "index": 0},
                 {"tokens": [360, 0], "name": "@230", "index": 230},
                 {"tokens": [1, 360], "name": "@232", "index": 232},     # PURR/USDH: not the one we want
                 {"tokens": [235, 0], "name": "@150", "index": 150},
                 {"tokens": [268, 0], "name": "@166", "index": 166},
                 {"tokens": [1, 268], "name": "@300", "index": 300}],    # USDT0: no perp dex settles in it
}
COLLATERAL = {None: 0, "xyz": 0, "flx": 360, "hyna": 235, "odd": 999}


class Client:
    def __init__(self):
        self.calls = []

    def spot_meta(self):
        self.calls.append("spotMeta")
        return SPOT

    def perp_dexs(self):
        self.calls.append("perpDexs")
        return [None, *({"name": d} for d in COLLATERAL if d is not None)]

    def meta(self, dex=None):
        self.calls.append(("meta", dex))
        return {"universe": [], "collateralToken": COLLATERAL[dex]}


def test_one_lookup_maps_every_dex_and_pair():
    client = Client()
    m = load_stablecoins(client)
    assert m.dex_stable == {"": "USDC", "xyz": "USDC", "flx": "USDH", "hyna": "USDE", "odd": "?"}
    assert m.pair_of == {"USDE": "@150", "USDH": "@230", "USDT0": "@166"}
    assert sorted(client.calls, key=str) == sorted(
        ["spotMeta", "perpDexs", ("meta", None), ("meta", "xyz"), ("meta", "flx"), ("meta", "hyna"),
         ("meta", "odd")], key=str)
    assert [m.stable_of(c) for c in ("BTC", "xyz:NVDA", "flx:GOLD", "@230", "PURR/USDC", "new:X",
                                      "@232", "@999")] == [
        "USDC", "USDC", "USDH", "USDC", "USDC", "?", "USDH", "?"]
    assert (m.label("@230"), m.label("@150"), m.label("@1")) == ("USDH/USDC", "USDE/USDC", "@1")


def test_resolve_quotes_keeps_only_what_the_requested_coins_need():
    q = resolve_quotes(Client(), ["BTC", "ETH", "xyz:NVDA", "flx:GOLD", "flx:OIL", "@230"])
    assert q == StableMap({"": "USDC", "xyz": "USDC", "flx": "USDH"}, {"USDH": "@230"}, {"@230": "USDC"})      # not hyna's USDE
    assert q.pair_for("flx:GOLD") == "@230" and q.pair_for("BTC") is None
    assert resolve_quotes(Client(), ["BTC", "@230"]) == StableMap({"": "USDC"}, {}, {"@230": "USDC"})
    # a spot pair quoted in USDH needs USDH/USDC just as a perp priced in USDH does
    assert resolve_quotes(Client(), ["@232"]) == StableMap({}, {"USDH": "@230"}, {"@232": "USDH"})


def test_unknown_collateral_without_a_usdc_pair_fails_clearly():
    with pytest.raises(ValueError, match="no USDC spot pair"):
        resolve_quotes(Client(), ["odd:X"])
    with pytest.raises(ValueError, match="no USDC spot pair"):
        resolve_quotes(Client(), ["unlisted:X"])


def test_nothing_looked_up_means_unknown_not_usdc():
    assert (NO_QUOTES.stable_of("BTC"), NO_QUOTES.pair_for("BTC"), NO_QUOTES.label("BTC")) == ("?", None, "BTC")
