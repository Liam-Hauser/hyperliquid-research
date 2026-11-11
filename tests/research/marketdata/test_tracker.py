from sqlalchemy import select

from research.marketdata.schema import (
    Asset,
    Connection,
    ConnectionSubscription,
    Run,
    RunAssetActivity,
)
from research.marketdata.tracker import CollectionTracker
from research.marketdata.ws_client import DisconnectInfo


def _make_asset(session) -> int:
    asset = Asset(
        name="BTC",
        asset_type="perpetual",
        asset_index=0,
        sz_decimals=5,
        first_seen_at=0,
    )
    session.add(asset)
    session.commit()
    return asset.id


def test_full_lifecycle(md_session, md_session_factory):
    coin_id = _make_asset(md_session)
    tracker = CollectionTracker(md_session_factory)

    run_id = tracker.start_run(1_000, "note", "abc123")
    tracker.start_activity(run_id, coin_id, 1_100)
    conn_id = tracker.open_connection(run_id, 1_200)
    tracker.add_subscription(conn_id, coin_id, "bbo", 1_300)
    tracker.add_subscription(conn_id, coin_id, "trades", 1_301)
    info = DisconnectInfo(
        reason="timeout", initiator="network", detail="no data", last_packet_ms=5_000
    )
    tracker.close_connection(conn_id, info, 5_000, num_packets=42, num_trades=7)
    tracker.end_activities(run_id, 5_100)
    tracker.end_run(run_id, 5_200, "shutdown")

    with md_session_factory() as s:
        run = s.get(Run, run_id)
        assert (run.kind, run.init_time, run.git_hash, run.notes) == (
            "collector",
            1_000,
            "abc123",
            "note",
        )
        assert (run.ended_time, run.end_reason) == (5_200, "shutdown")

        act = s.execute(select(RunAssetActivity)).scalar_one()
        assert (act.run_id, act.coin_id, act.activity) == (run_id, coin_id, "collecting")
        assert (act.started_at, act.ended_at) == (1_100, 5_100)

        conn = s.get(Connection, conn_id)
        assert (conn.run_id, conn.init_time) == (run_id, 1_200)
        assert (conn.ended_time, conn.end_reason, conn.ended_by) == (5_000, "timeout", "network")
        assert conn.end_detail == "no data"
        assert (conn.num_packets, conn.num_trades) == (42, 7)

        subs = s.execute(
            select(ConnectionSubscription).order_by(ConnectionSubscription.subscribed_at)
        ).scalars().all()
        assert [(x.channel, x.subscribed_at, x.unsubscribed_at) for x in subs] == [
            ("bbo", 1_300, 5_000),
            ("trades", 1_301, 5_000),
        ]
        assert all(x.connection_id == conn_id and x.coin_id == coin_id for x in subs)


def test_notes_truncated(md_session, md_session_factory):
    tracker = CollectionTracker(md_session_factory)
    run_id = tracker.start_run(1, "x" * 300, None)
    with md_session_factory() as s:
        run = s.get(Run, run_id)
        assert run.notes == "x" * 256
        assert run.git_hash is None


def test_git_hash_returns_sha_or_none(tmp_path):
    from research.marketdata.tracker import git_hash

    assert git_hash(str(tmp_path)) is None
    sha = git_hash()
    assert sha is None or len(sha) == 40


def test_double_close_keeps_first_values(md_session, md_session_factory, caplog):
    coin_id = _make_asset(md_session)
    tracker = CollectionTracker(md_session_factory)
    run_id = tracker.start_run(1_000, None, None)
    conn_id = tracker.open_connection(run_id, 1_200)
    tracker.add_subscription(conn_id, coin_id, "bbo", 1_300)
    first = DisconnectInfo("timeout", "network", "first", 5_000)
    second = DisconnectInfo("shutdown", "us", "second", 9_000)

    assert tracker.close_connection(conn_id, first, 5_000, 3, 1) is True
    assert tracker.end_run(run_id, 6_000, "shutdown") is True
    with caplog.at_level("WARNING", logger="research.marketdata.tracker"):
        assert tracker.close_connection(conn_id, second, 9_000, 99, 99) is False
        assert tracker.end_run(run_id, 9_500, "error") is False

    with md_session_factory() as s:
        conn = s.get(Connection, conn_id)
        assert (conn.ended_time, conn.end_reason, conn.end_detail) == (5_000, "timeout", "first")
        assert (conn.num_packets, conn.num_trades) == (3, 1)
        sub = s.execute(select(ConnectionSubscription)).scalar_one()
        assert sub.unsubscribed_at == 5_000
        run = s.get(Run, run_id)
        assert (run.ended_time, run.end_reason) == (6_000, "shutdown")
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(f"connection {conn_id}" in m for m in warnings)
    assert any(f"run {run_id}" in m for m in warnings)
