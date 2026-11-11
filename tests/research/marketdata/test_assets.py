import pytest
from sqlalchemy import func, select

from research.marketdata.assets import sync_perp_assets
from research.marketdata.schema import Asset

META = {
    "universe": [
        {"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
        {"name": "ETH", "szDecimals": 4, "maxLeverage": 25},
        {"name": "MATIC", "szDecimals": 1, "maxLeverage": 20, "isDelisted": True},
    ]
}


class FakeClient:
    def meta(self, dex=None):
        assert dex is None
        return META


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
