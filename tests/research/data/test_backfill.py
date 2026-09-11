from unittest.mock import MagicMock

from sqlalchemy import select

from research.data.backfill import backfill_candles, backfill_funding
from research.data.schema import Candle, FundingRateHistory


def _fake_client():
    # Must match ensure_asset's full call surface (get_universe_asset,
    # get_perp_dex_index, get_index_in_meta) -- an earlier draft of this
    # helper only set get_universe_asset, which worked until ensure_asset
    # (Task 12) started calling the other two to compute asset_index.
    # MagicMock auto-creates unconfigured attributes as fresh MagicMocks,
    # so `100_000 + MagicMock()*10_000 + MagicMock()` doesn't raise --
    # it silently produces a MagicMock that fails only much later, at the
    # INSERT, with a confusing "can't adapt type 'MagicMock'" error. Caught
    # by independent review tracing every call site of ensure_asset, not
    # by running this file's own tests in isolation.
    client = MagicMock()
    client.get_universe_asset.return_value = {"name": "para:BIRD", "szDecimals": 1}
    client.get_perp_dex_index.return_value = 8
    client.get_index_in_meta.return_value = 63
    return client


def test_backfill_funding_inserts_rows(db_session):
    client = _fake_client()
    client.fetch_funding_history.return_value = [
        {"time": 1000, "fundingRate": "0.0001"},
        {"time": 2000, "fundingRate": "0.0002"},
    ]
    rows_written = backfill_funding(db_session, client, "para", "BIRD", 0, 3000)
    db_session.commit()

    assert rows_written == 2
    stored = db_session.execute(select(FundingRateHistory)).scalars().all()
    assert len(stored) == 2


def test_backfill_funding_is_idempotent_over_overlapping_range(db_session):
    client = _fake_client()
    client.fetch_funding_history.return_value = [{"time": 1000, "fundingRate": "0.0001"}]
    backfill_funding(db_session, client, "para", "BIRD", 0, 3000)
    db_session.commit()
    backfill_funding(db_session, client, "para", "BIRD", 0, 3000)
    db_session.commit()

    stored = db_session.execute(select(FundingRateHistory)).scalars().all()
    assert len(stored) == 1


def test_backfill_candles_inserts_rows_with_interval(db_session):
    client = _fake_client()
    client.fetch_candles.return_value = [
        {"t": 1000, "o": "1.0", "h": "1.1", "l": "0.9", "c": "1.05", "v": "10"},
    ]
    rows_written = backfill_candles(db_session, client, "para", "BIRD", 0, 2000, interval="1h")
    db_session.commit()

    assert rows_written == 1
    stored = db_session.execute(select(Candle)).scalars().all()
    assert len(stored) == 1
    assert stored[0].interval == "1h"
    assert stored[0].close == 1.05
