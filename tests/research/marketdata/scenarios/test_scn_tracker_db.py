"""Scenario tests: CollectionTracker with unknown ids, repeated closes and an unreachable database."""

import os

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from research.marketdata.schema import Asset, RunAssetActivity
from research.marketdata.tracker import CollectionTracker
from research.marketdata.ws_client import DisconnectInfo

pytestmark = pytest.mark.integration


def test_close_unknown_connection_warns_and_returns_false(md_session, md_session_factory, caplog):
    """Closing a connection id that does not exist raises nothing: it returns False with a WARNING."""
    tracker = CollectionTracker(md_session_factory)
    with caplog.at_level("WARNING", logger="research.marketdata.tracker"):
        assert tracker.close_connection(987_654_321, DisconnectInfo("close", "exchange", None, 1), 1, 0, 0) is False
        assert tracker.end_run(987_654_321, 1, "shutdown") is False
    assert sum("987654321" in r.getMessage() for r in caplog.records) == 2


def test_end_activities_twice_keeps_first_end(md_session, md_session_factory):
    """end_activities called twice (e.g. a retried shutdown) keeps the first ended_at."""
    asset = Asset(name="BTC", asset_type="perpetual", asset_index=0, sz_decimals=5, first_seen_at=0)
    md_session.add(asset)
    md_session.commit()
    tracker = CollectionTracker(md_session_factory)
    run_id = tracker.start_run(1_000, None, None)
    tracker.start_activity(run_id, asset.id, 1_000)
    tracker.end_activities(run_id, 2_000)
    tracker.end_activities(run_id, 9_000)
    with md_session_factory() as s:
        assert s.scalars(select(RunAssetActivity.ended_at)).all() == [2_000]


def test_open_connection_while_db_down_raises(md_engine):
    """With the database unreachable, open_connection raises (so the collector's retry loop can
    retry it) instead of returning a bogus id. Uses the TEST url with a dead port -- never hl_general."""
    url = make_url(os.environ["MARKET_DATA_TEST_DATABASE_URL"])
    assert url.database == "hl_general_test"
    dead = url.set(host="127.0.0.1", port=1, query={**url.query, "connect_timeout": "1"})
    engine = create_engine(dead)
    try:
        tracker = CollectionTracker(sessionmaker(bind=engine))
        with pytest.raises(Exception) as exc:  # noqa: B017 - any DB error; must not return
            tracker.open_connection(1, 1_000)
        assert "OperationalError" in type(exc.value).__name__
    finally:
        engine.dispose()
