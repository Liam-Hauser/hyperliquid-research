from unittest.mock import MagicMock

import pytest

from research.data.repository import (bar_series, candle_series, ensure_asset,
                                       funding_series, resolve_asset_id)
from research.data.schema import Asset, Candle, FundingRateHistory


def _fake_client():
    client = MagicMock()
    client.get_universe_asset.return_value = {"name": "para:BIRD", "szDecimals": 1}
    client.get_perp_dex_index.return_value = 8
    client.get_index_in_meta.return_value = 63
    return client


def test_ensure_asset_creates_row_with_verified_fields(db_session):
    from sqlalchemy import text
    client = _fake_client()  # get_perp_dex_index=8, get_index_in_meta=63
    coin_id = ensure_asset(db_session, client, "para", "BIRD")
    db_session.commit()

    found = resolve_asset_id(db_session, "para", "BIRD")
    assert found == coin_id
    row = db_session.execute(
        text("SELECT asset_index FROM assets WHERE id = :id"), {"id": coin_id}
    ).first()
    assert row[0] == 100_000 + 8 * 10_000 + 63


def test_ensure_asset_is_idempotent(db_session):
    client = _fake_client()
    first_id = ensure_asset(db_session, client, "para", "BIRD")
    db_session.commit()
    second_id = ensure_asset(db_session, client, "para", "BIRD")
    db_session.commit()
    assert first_id == second_id


def test_resolve_asset_id_returns_none_when_absent(db_session):
    assert resolve_asset_id(db_session, "para", "NOPE") is None


def test_ensure_asset_rejects_unsupported_asset_type(db_session):
    client = _fake_client()
    with pytest.raises(NotImplementedError):
        ensure_asset(db_session, client, "main", "BTC", asset_type="perpetual")


def test_funding_series_returns_rows_in_range(db_session):
    client = _fake_client()
    coin_id = ensure_asset(db_session, client, "para", "BIRD")
    db_session.add(FundingRateHistory(coin_id=coin_id, server_time=1000, funding_rate=0.0001))
    db_session.add(FundingRateHistory(coin_id=coin_id, server_time=2000, funding_rate=0.0002))
    db_session.commit()

    rows = funding_series(db_session, coin_id, start_ms=0, end_ms=1500)
    assert rows == [(1000, 0.0001)]


def test_candle_series_returns_rows_for_interval(db_session):
    client = _fake_client()
    coin_id = ensure_asset(db_session, client, "para", "BIRD")
    db_session.add(Candle(coin_id=coin_id, server_time=1000, interval="1h",
                           open=1.0, high=1.1, low=0.9, close=1.05, volume=10.0))
    db_session.add(Candle(coin_id=coin_id, server_time=1000, interval="4h",
                           open=1.0, high=1.2, low=0.8, close=1.1, volume=40.0))
    db_session.commit()

    rows = candle_series(db_session, coin_id, start_ms=0, end_ms=2000, interval="1h")
    assert len(rows) == 1
    assert rows[0]["close"] == 1.05


def test_bar_series_joins_candles_and_funding(db_session):
    HOUR_MS = 3_600_000
    client = _fake_client()
    coin_id = ensure_asset(db_session, client, "para", "BIRD")
    db_session.add(Candle(coin_id=coin_id, server_time=HOUR_MS, interval="1h",
                           open=1.0, high=1.1, low=0.9, close=1.05, volume=10.0))
    db_session.add(Candle(coin_id=coin_id, server_time=2 * HOUR_MS, interval="1h",
                           open=1.05, high=1.15, low=0.95, close=1.1, volume=12.0))
    # Jittered a few tens of ms past the hour boundary, as real Hyperliquid
    # funding prints do -- this is exactly the case flooring exists for.
    db_session.add(FundingRateHistory(coin_id=coin_id, server_time=HOUR_MS + 58,
                                       funding_rate=0.0001))
    # No funding row for the second hour -- funding_rate should be None there.
    db_session.commit()

    bars = bar_series(db_session, "para", "BIRD", coin_id, start_ms=0,
                       end_ms=3 * HOUR_MS, interval="1h")
    assert len(bars) == 2
    assert bars[0].t_ms == HOUR_MS and bars[0].funding_rate == 0.0001
    assert bars[1].t_ms == 2 * HOUR_MS and bars[1].funding_rate is None


def test_fk_constraint_rejects_invalid_coin_id(db_session):
    # No ensure_asset call here on purpose -- coin_id=999999 was never
    # created, so this must be rejected at the database level once the
    # FK constraint is real.
    from sqlalchemy.exc import IntegrityError
    db_session.add(Candle(coin_id=999_999, server_time=1000, interval="1h",
                           open=1.0, high=1.1, low=0.9, close=1.05, volume=10.0))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_ensure_asset_round_trips_through_the_orm(db_session):
    client = _fake_client()  # already defined earlier in this file
    coin_id = ensure_asset(db_session, client, "para", "BIRD")
    db_session.commit()

    # expire_all() clears the session's identity map so the db_session.get()
    # below issues a real SELECT instead of returning the same in-memory
    # Asset object ensure_asset() already attached to the session. Without
    # this, expire_on_commit=False (set by the research_test_engine/
    # db_session fixtures) means commit() never expires that object, so
    # .get() would just hand back the identity-mapped instance -- no query,
    # and no exercise of ENUM result-processing on read.
    db_session.expire_all()

    asset = db_session.get(Asset, coin_id)
    assert asset.name == "para:BIRD"
    assert asset.asset_type == "hip3"       # exercises the ENUM read path end-to-end
    assert asset.sz_decimals == 1
    assert asset.first_seen_at > 0
    assert asset.asset_index == 100_000 + 8 * 10_000 + 63  # matches _fake_client()'s configured values
