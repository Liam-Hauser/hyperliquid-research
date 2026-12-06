import pytest
from sqlalchemy import func, select

from research.marketdata.assets import UnavailableCoins
from research.marketdata.funding_sync import fetch_funding_rows, funding_rows, insert_funding_rows, sync_funding
from research.marketdata.schema import Asset, FundingRate

HOUR_MS = 3_600_000
T0 = 1764118800048


def record(coin="BTC", hour=0, rate="0.0000125", premium="-0.0003"):
    return {"coin": coin, "fundingRate": rate, "premium": premium, "time": T0 + hour * HOUR_MS}


class FakeClient:
    """meta/perp_dexs for the asset sync, fundingHistory records for the funding fetch."""

    def __init__(self, records_by_coin=None):
        self.records_by_coin = records_by_coin or {}
        self.funding_calls = []

    def meta(self, dex=None):
        if dex is None:
            return {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
                                 {"name": "ETH", "szDecimals": 4, "maxLeverage": 25}]}
        return {"universe": [{"name": "xyz:NVDA", "szDecimals": 3, "maxLeverage": 10}]}

    def perp_dexs(self):
        return [None, {"name": "xyz"}]

    def fetch_funding_history(self, dex, ticker, start_ms, end_ms):
        self.funding_calls.append((dex, ticker, start_ms, end_ms))
        coin = f"{dex}:{ticker}" if dex else ticker
        return [r for r in self.records_by_coin.get(coin, []) if start_ms <= r["time"] <= end_ms]


def test_funding_rows_exact():
    assert funding_rows([record()], "BTC", 7) == [
        {"coin_id": 7, "server_time": 1764118800048, "funding_rate": 12_500_000, "premium": -300_000_000}]


def test_funding_rows_snap_float_noise_and_reject_beyond_it():
    [row] = funding_rows([record(rate="0.0000125000000000001", premium="-0.00029999999999999997")], "BTC", 7)
    assert (row["funding_rate"], row["premium"]) == (12_500_000, -300_000_000)
    with pytest.raises(ValueError):
        funding_rows([record(rate="0.0000125000005")], "BTC", 7)


def test_fetch_funding_rows_hip3_uses_dex_and_ticker():
    client = FakeClient({"xyz:NVDA": [record("xyz:NVDA")]})
    rows = fetch_funding_rows(client, "xyz:NVDA", 9, T0, T0 + HOUR_MS)
    assert [call[:2] for call in client.funding_calls] == [("xyz", "NVDA")]
    assert [r["coin_id"] for r in rows] == [9]


def test_insert_funding_rows_counts_only_new_rows(md_session, md_session_factory):
    coin_id = _asset_id(md_session, "BTC")
    rows = funding_rows([record(hour=h) for h in range(3)], "BTC", coin_id)
    assert insert_funding_rows(md_session_factory, rows) == 3
    assert insert_funding_rows(md_session_factory, rows + funding_rows([record(hour=3)], "BTC", coin_id)) == 1
    assert insert_funding_rows(md_session_factory, []) == 0


def test_sync_funding_idempotent(md_session, md_session_factory):
    client = FakeClient({"BTC": [record("BTC", h) for h in range(5)],
                         "xyz:NVDA": [record("xyz:NVDA", h) for h in range(5)]})
    coins = ["BTC", "xyz:NVDA"]
    assert sync_funding(md_session_factory, client, coins, T0, T0 + 5 * HOUR_MS) == 10
    assert sync_funding(md_session_factory, client, coins, T0, T0 + 5 * HOUR_MS) == 0
    assert md_session.execute(select(func.count()).select_from(FundingRate)).scalar_one() == 10
    assert sync_funding(md_session_factory, client, ["BTC"], T0, T0 + 5 * HOUR_MS) == 0


def test_sync_funding_unknown_coin_fails_before_any_fetch(md_session, md_session_factory):
    client = FakeClient()
    with pytest.raises(UnavailableCoins, match="unknown coins: NOPE"):
        sync_funding(md_session_factory, client, ["BTC", "NOPE"], T0, T0 + HOUR_MS)
    assert client.funding_calls == []


def _asset_id(session, name):
    asset = Asset(name=name, asset_type="perpetual", asset_index=0, sz_decimals=5, max_leverage=40,
                  only_isolated=False, is_delisted=False, is_active=True, first_seen_at=1, synced_at=1)
    session.add(asset)
    session.commit()
    return asset.id
