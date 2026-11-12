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


def _crashed_campaign(session):
    """Run 1 closed properly; run 2 crashed (everything left open, last rows at 1_200_050); an
    unrelated collector run would start after."""
    from research.marketdata.schema import Bbo, Trade
    coin_id = _make_asset(session)
    ok = Run(kind="collector", init_time=1_000, ended_time=5_000, end_reason="shutdown")
    bad = Run(kind="collector", init_time=1_000_000)
    bad2 = Run(kind="collector", init_time=1_300_000)                  # also crashed, started later
    session.add_all([ok, bad, bad2])
    session.flush()
    c_ok = Connection(run_id=ok.id, init_time=1_000, ended_time=5_000, end_reason="close", ended_by="us")
    c_bad1 = Connection(run_id=bad.id, init_time=1_000_000, ended_time=1_050_000, end_reason="timeout",
                        ended_by="network")
    c_bad2 = Connection(run_id=bad.id, init_time=1_060_000)           # left open
    c_empty = Connection(run_id=bad2.id, init_time=1_300_000)         # left open, stored nothing
    session.add_all([c_ok, c_bad1, c_bad2, c_empty])
    session.flush()
    for conn, unsub in ((c_ok, 5_000), (c_bad1, 1_050_000), (c_bad2, None), (c_empty, None)):
        session.add(ConnectionSubscription(connection_id=conn.id, coin_id=coin_id, channel="bbo",
                                           subscribed_at=conn.init_time, unsubscribed_at=unsub))
    session.add(RunAssetActivity(run_id=ok.id, coin_id=coin_id, activity="collecting", started_at=1_000,
                                 ended_at=5_000))
    session.add(RunAssetActivity(run_id=bad.id, coin_id=coin_id, activity="collecting", started_at=1_000_000))
    session.add_all([
        Bbo(coin_id=coin_id, connection_id=c_bad2.id, server_time=1_100_000, local_recv_time=1_100_001,
            bid_px=1, bid_sz=1, bid_n=1, ask_px=2, ask_sz=1, ask_n=1),
        Trade(coin_id=coin_id, connection_id=c_bad2.id, tid=1, server_time=1_200_000,
              local_recv_time=1_200_050, side="B", px=1, sz=1),
    ])
    session.commit()
    return ok.id, bad.id, c_ok.id, c_bad1.id, c_bad2.id, c_empty.id, bad2.id


def test_close_stale_closes_a_crashed_run_at_its_last_stored_row_exactly_once(md_session, md_session_factory,
                                                                              caplog):
    import logging
    ok, bad, c_ok, c_bad1, c_bad2, c_empty, bad2 = _crashed_campaign(md_session)
    tracker = CollectionTracker(md_session_factory)
    with caplog.at_level(logging.WARNING):
        assert tracker.close_stale(9_999_999) == [bad, bad2]        # several stale runs: all closed
    assert [r.getMessage() for r in caplog.records if "stale" in r.getMessage()] == [
        f"closed stale run {bad} (ended abruptly) at 1970-01-01 00:20:00 UTC",
        f"closed stale run {bad2} (ended abruptly) at 1970-01-01 00:21:40 UTC"]

    with md_session_factory() as s:
        run = s.get(Run, bad)
        assert (run.ended_time, run.end_reason) == (1_200_050, "error")
        c2, c3, c1 = s.get(Connection, c_bad2), s.get(Connection, c_empty), s.get(Connection, c_bad1)
        assert (c2.ended_time, c2.end_reason, c2.ended_by) == (1_200_050, "error", "network")
        assert c2.end_detail == "not closed (process ended abruptly); closed at next start"
        assert c3.ended_time == 1_300_000                           # nothing stored: its own init_time
        assert s.get(Run, bad2).ended_time == 1_300_000
        assert (c1.ended_time, c1.end_reason) == (1_050_000, "timeout")   # already closed: untouched
        subs = {x.connection_id: x.unsubscribed_at for x in s.scalars(select(ConnectionSubscription))}
        assert subs[c_bad2] == 1_200_050 and subs[c_empty] == 1_300_000 and subs[c_bad1] == 1_050_000
        activity = {a.run_id: a.ended_at for a in s.scalars(select(RunAssetActivity))}
        assert activity == {ok: 5_000, bad: 1_200_050}      # (bad2 had no activity row)
        closed_run = s.get(Run, ok)
        assert (closed_run.ended_time, closed_run.end_reason) == (5_000, "shutdown")
    assert tracker.close_stale(9_999_999) == []                       # idempotent
    with md_session_factory() as s:
        assert s.get(Run, bad).ended_time == 1_200_050


def test_close_stale_never_ends_a_connection_after_now(md_session, md_session_factory):
    ok, bad, *_ = _crashed_campaign(md_session)
    CollectionTracker(md_session_factory).close_stale(1_150_000)      # the clock says the rows are in the future
    with md_session_factory() as s:
        assert s.get(Run, bad).ended_time == 1_150_000


def test_a_later_connections_rows_do_not_extend_a_crashed_connections_end(md_session, md_session_factory):
    """Both connections store rows for the same coin; the crashed one ends at its own last row, not at the
    later run's (the lookup window stops where the next connection starts)."""
    from research.marketdata.schema import Bbo
    ok, bad, c_ok, c_bad1, c_bad2, c_empty, bad2 = _crashed_campaign(md_session)
    coin_id = md_session.scalar(select(Asset.id))
    md_session.add(Bbo(coin_id=coin_id, connection_id=c_empty, server_time=1_400_000, local_recv_time=1_400_001,
                       bid_px=1, bid_sz=1, bid_n=1, ask_px=2, ask_sz=1, ask_n=1))
    md_session.add(ConnectionSubscription(connection_id=c_empty, coin_id=coin_id, channel="bbo",
                                          subscribed_at=1_300_000))
    md_session.commit()
    CollectionTracker(md_session_factory).close_stale(9_999_999)
    with md_session_factory() as s:
        assert s.get(Connection, c_bad2).ended_time == 1_200_050       # not 1_400_001
        assert s.get(Run, bad).ended_time == 1_200_050
        assert s.get(Run, bad2).ended_time == 1_400_001


def test_a_timeout_leaves_that_run_open_and_closes_the_others(md_session, md_session_factory, monkeypatch, caplog):
    import research.marketdata.tracker as tr
    from sqlalchemy.exc import OperationalError
    ok, bad, c_ok, c_bad1, c_bad2, c_empty, bad2 = _crashed_campaign(md_session)
    real = tr.last_activity

    def flaky(session, conns, now_ms):
        if any(c.id == c_bad2 for c in conns):
            raise OperationalError("SELECT", {}, Exception("canceling statement due to statement timeout"))
        return real(session, conns, now_ms)

    monkeypatch.setattr(tr, "last_activity", flaky)
    assert CollectionTracker(md_session_factory).close_stale(9_999_999) == [bad2]
    assert "could not close stale run" in caplog.text
    with md_session_factory() as s:
        assert s.get(Run, bad).ended_time is None
