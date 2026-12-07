import requests_mock

from research.data.hl_market_client import HyperliquidMarketClient

BASE_URL = "https://api.hyperliquid.xyz/info"


def test_get_universe_asset_finds_ticker_in_dex_meta():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(BASE_URL, json={"universe": [
            {"name": "para:TOTAL2", "szDecimals": 3, "maxLeverage": 20},
            {"name": "para:BIRD", "szDecimals": 1, "maxLeverage": 10},
        ]})
        asset = client.get_universe_asset("para", "BIRD")
    assert asset["name"] == "para:BIRD"
    assert asset["szDecimals"] == 1


def test_get_universe_asset_returns_none_when_absent():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(BASE_URL, json={"universe": [{"name": "para:TOTAL2", "szDecimals": 3}]})
        assert client.get_universe_asset("para", "NOPE") is None


def test_get_perp_dex_index_skips_native_null_entry():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(BASE_URL, json=[None, {"name": "xyz"}, {"name": "flx"}, {"name": "para"}])
        assert client.get_perp_dex_index("xyz") == 1
        assert client.get_perp_dex_index("para") == 3


def test_get_index_in_meta():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(BASE_URL, json={"universe": [
            {"name": "xyz:XYZ100"}, {"name": "xyz:BIRD"},
        ]})
        assert client.get_index_in_meta("xyz", "BIRD") == 1


def test_fetch_funding_history_posts_correct_payload():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(BASE_URL, json=[{"time": 1000, "fundingRate": "0.0001"}])
        result = client.fetch_funding_history("para", "BIRD", 0, 2000)
    assert result == [{"time": 1000, "fundingRate": "0.0001"}]
    request_body = m.request_history[0].json()
    assert request_body["type"] == "fundingHistory"
    assert request_body["coin"] == "para:BIRD"
    assert request_body["startTime"] == 0
    assert request_body["endTime"] == 2000


def test_fetch_candles_posts_correct_payload():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(BASE_URL, json=[{"t": 1000, "o": "1.0", "c": "1.05", "v": "10"}])
        result = client.fetch_candles("para", "BIRD", 0, 2000, interval="1h")
    assert result == [{"t": 1000, "o": "1.0", "c": "1.05", "v": "10"}]
    request_body = m.request_history[0].json()
    assert request_body["type"] == "candleSnapshot"
    assert request_body["req"]["coin"] == "para:BIRD"
    assert request_body["req"]["interval"] == "1h"


def test_meta_payload():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(BASE_URL, json={"universe": []})
        assert client.meta() == {"universe": []}
        client.meta("xyz")
    assert m.request_history[0].json() == {"type": "meta"}
    assert m.request_history[1].json() == {"type": "meta", "dex": "xyz"}


def test_meta_and_asset_ctxs_omits_dex_for_native():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(BASE_URL, json=[{"universe": []}, []])
        client.meta_and_asset_ctxs()
        client.meta_and_asset_ctxs("xyz")
    assert m.request_history[0].json() == {"type": "metaAndAssetCtxs"}
    assert m.request_history[1].json() == {"type": "metaAndAssetCtxs", "dex": "xyz"}


def test_spot_meta_and_asset_ctxs_posts_type():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(BASE_URL, json=[{"tokens": [], "universe": []}, []])
        result = client.spot_meta_and_asset_ctxs()
    assert result == [{"tokens": [], "universe": []}, []]
    assert m.request_history[0].json() == {"type": "spotMetaAndAssetCtxs"}
