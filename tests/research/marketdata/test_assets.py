import pytest
from sqlalchemy import func, select

from research.marketdata.assets import describe_unavailable, sync_perp_assets
from research.marketdata.schema import Asset

META = {
    "universe": [
        {"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
        {"name": "ETH", "szDecimals": 4, "maxLeverage": 25},
        {"name": "MATIC", "szDecimals": 1, "maxLeverage": 20, "isDelisted": True},
    ]
}


DEX_META = {
    "xyz": {"universe": [{"name": "xyz:SP500", "szDecimals": 3, "maxLeverage": 20},
                         {"name": "xyz:NVDA", "szDecimals": 3, "maxLeverage": 10, "onlyIsolated": True}]},
    "para": {"universe": [{"name": "para:OLD", "szDecimals": 1, "maxLeverage": 3, "isDelisted": True}]},
}


class FakeClient:
    def __init__(self):
        self.meta_calls = []
        self.perp_dexs_calls = 0

    def meta(self, dex=None):
        self.meta_calls.append(dex)
        return META if dex is None else DEX_META[dex]

    def perp_dexs(self):
        self.perp_dexs_calls += 1
        return [None, {"name": "flx"}, {"name": "xyz"}, {"name": "para"}]


def _count(session) -> int:
    return session.execute(select(func.count()).select_from(Asset)).scalar_one()


def test_creates_rows(md_session):
    ids = sync_perp_assets(md_session, FakeClient(), ["BTC", "ETH"], 1000)
    assert set(ids) == {"BTC", "ETH"}
    assert _count(md_session) == 2
    btc = md_session.get(Asset, ids["BTC"])
    assert btc.name == "BTC"
    assert btc.asset_type == "perpetual"
    assert btc.asset_index == 0
    assert btc.sz_decimals == 5
    assert btc.max_leverage == 40
    assert btc.only_isolated is False
    assert btc.is_delisted is False
    assert btc.is_active is True
    assert btc.first_seen_at == 1000
    assert btc.synced_at == 1000
    assert md_session.get(Asset, ids["ETH"]).asset_index == 1


def test_idempotent(md_session):
    first = sync_perp_assets(md_session, FakeClient(), ["BTC", "ETH"], 1000)
    second = sync_perp_assets(md_session, FakeClient(), ["BTC", "ETH"], 2000)
    assert second == first
    assert _count(md_session) == 2
    btc = md_session.get(Asset, first["BTC"])
    assert btc.synced_at == 2000
    assert btc.first_seen_at == 1000


def test_rejects_unknown_and_delisted(md_session):
    with pytest.raises(ValueError) as excinfo:
        sync_perp_assets(md_session, FakeClient(), ["BTC", "NOPE", "MATIC"], 1000)
    assert "NOPE" in str(excinfo.value)
    assert "MATIC" in str(excinfo.value)
    assert _count(md_session) == 0


def test_hip3_rows_use_prefixed_name_and_offset_index(md_session):
    ids = sync_perp_assets(md_session, FakeClient(), ["BTC", "xyz:NVDA"], 1000)
    nvda = md_session.get(Asset, ids["xyz:NVDA"])
    assert nvda.name == "xyz:NVDA"
    assert nvda.asset_type == "hip3"
    assert nvda.asset_index == 100000 + 2 * 10000 + 1     # xyz is perpDexs[2], NVDA is its universe[1]
    assert nvda.sz_decimals == 3
    assert nvda.max_leverage == 10
    assert nvda.only_isolated is True
    assert md_session.get(Asset, ids["BTC"]).asset_type == "perpetual"
    again = sync_perp_assets(md_session, FakeClient(), ["xyz:NVDA"], 2000)
    assert again["xyz:NVDA"] == ids["xyz:NVDA"]
    assert _count(md_session) == 2


def test_native_only_never_calls_builder_endpoints(md_session):
    client = FakeClient()
    sync_perp_assets(md_session, client, ["BTC"], 1000)
    assert client.perp_dexs_calls == 0
    assert client.meta_calls == [None]


def test_hip3_rejects_unknown_dex_unknown_coin_and_delisted(md_session):
    with pytest.raises(ValueError) as excinfo:
        sync_perp_assets(md_session, FakeClient(), ["nope:X", "xyz:MISSING", "para:OLD", "BTC"], 1000)
    message = str(excinfo.value)
    assert "nope:X" in message and "xyz:MISSING" in message and "para:OLD" in message
    assert _count(md_session) == 0


def test_hip3_dex_meta_fetched_once_per_dex(md_session):
    client = FakeClient()
    sync_perp_assets(md_session, client, ["xyz:NVDA", "xyz:SP500"], 1000)
    assert client.meta_calls.count("xyz") == 1


def test_spot_pairs_sync_as_spot_with_offset_index(md_session):
    class SpotClient(FakeClient):
        def spot_meta(self):
            return {"tokens": [{"index": 0, "name": "USDC", "szDecimals": 8},
                               {"index": 360, "name": "USDH", "szDecimals": 2}],
                    "universe": [{"tokens": [360, 0], "name": "@230", "index": 230}]}

    client = SpotClient()
    ids = sync_perp_assets(md_session, client, ["BTC", "@230"], 1000)
    pair = md_session.get(Asset, ids["@230"])
    assert (pair.asset_type, pair.asset_index, pair.sz_decimals, pair.max_leverage) == ("spot", 10_230, 2, None)
    assert md_session.get(Asset, ids["BTC"]).asset_type == "perpetual"
    assert sync_perp_assets(md_session, client, ["@230"], 2000) == {"@230": ids["@230"]}
    with pytest.raises(ValueError, match="@999"):
        sync_perp_assets(md_session, client, ["@999"], 3000)


def test_delisted_coin_in_selection_is_skipped_not_fatal(md_session):
    """Skipped coins are simply absent from the result; the collector names them (once) and raises
    NoAvailableCoins when none is left."""
    ids = sync_perp_assets(md_session, FakeClient(), ["BTC", "MATIC", "NOPE"], 0, skip_unavailable=True)
    assert list(ids) == ["BTC"]
    assert sync_perp_assets(md_session, FakeClient(), ["MATIC", "NOPE"], 0, skip_unavailable=True) == {}


def test_describe_unavailable():
    assert describe_unavailable(["X"], ["Y"]) == "unknown coins: X; delisted coins: Y"
    assert describe_unavailable(["X", "Z"], []) == "unknown coins: X, Z"
    assert describe_unavailable([], ["Y"]) == "delisted coins: Y"


def test_default_still_raises_on_unavailable(md_session):
    with pytest.raises(ValueError, match="delisted coins: MATIC"):
        sync_perp_assets(md_session, FakeClient(), ["BTC", "MATIC"], 0)
