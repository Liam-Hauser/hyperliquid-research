"""Coverage intervals, gaps and run/range scoping (unit tests, plus hl_general_test for the scoping)."""
import pytest
from sqlalchemy import text
from test_export import PX, T0, _seed_with_crashed_middle_run

from research.marketdata.coverage import (
    gaps,
    last_activity,
    merge_intervals,
    scope_range,
    scope_run,
    subscription_intervals,
)
from research.marketdata.schema import Asset, AssetCtx, Bbo, Connection, ConnectionSubscription, Run

MIN = 60_000


def test_merge_intervals_unions_overlaps_touching_and_drops_empty():
    assert merge_intervals([(0, 5), (5, 7), (9, 10)]) == [(0, 7), (9, 10)]
    assert merge_intervals([(5, 9), (1, 3), (2, 4), (9, 12), (20, 20)]) == [(1, 4), (5, 12)]
    assert merge_intervals([]) == []


def test_gaps_is_the_complement_inside_the_window():
    assert gaps([(2, 4), (6, 8)], 0, 10) == [(0, 2), (4, 6), (8, 10)]
    assert gaps([], 0, 10) == [(0, 10)]
    assert gaps([(0, 10)], 0, 10) == []
    assert gaps([(-5, 3), (3, 4), (8, 20)], 0, 10) == [(4, 8)]          # intervals poking out are clipped
    assert gaps([(20, 30)], 0, 10) == [(0, 10)]


def _two_runs_five_minutes_apart(s):
    w = Asset(name="W", asset_type="perpetual", asset_index=200, sz_decimals=1, first_seen_at=0)
    s.add(w)
    s.flush()
    ids = []
    for init in (T0, T0 + 15 * MIN):
        run = Run(kind="collector", init_time=init, ended_time=init + 10 * MIN, end_reason="shutdown")
        s.add(run)
        s.flush()
        conn = Connection(run_id=run.id, init_time=init, ended_time=init + 10 * MIN)
        s.add(conn)
        s.flush()
        for ch in ("bbo", "trades"):
            s.add(ConnectionSubscription(connection_id=conn.id, coin_id=w.id, channel=ch, subscribed_at=init))
        ids.append(run.id)
    s.commit()
    return w.id, ids


def test_two_runs_five_minutes_apart_show_one_five_minute_gap_per_channel(md_session):
    w_id, (r1, r2) = _two_runs_five_minutes_apart(md_session)
    now = T0 + 3_600_000
    scope = scope_range(md_session, T0, T0 + 25 * MIN, now)
    assert list(scope.runs) == [r1, r2] and scope.derived == set() and scope.live == set()
    merged = {k: merge_intervals(v) for k, v in subscription_intervals(md_session, scope, None, now, None).items()}
    expected = [(T0, T0 + 10 * MIN), (T0 + 15 * MIN, T0 + 25 * MIN)]
    assert merged == {(w_id, "bbo"): expected, (w_id, "trades"): expected}
    for intervals in merged.values():
        assert gaps(intervals, T0, T0 + 25 * MIN) == [(T0 + 10 * MIN, T0 + 15 * MIN)]


def test_subscription_intervals_filters_coins_and_clips_to_the_range(md_session):
    w_id, _ = _two_runs_five_minutes_apart(md_session)
    now = T0 + 3_600_000
    scope = scope_range(md_session, T0 + 5 * MIN, T0 + 20 * MIN, now)
    clip = (T0 + 5 * MIN, T0 + 20 * MIN)
    got = subscription_intervals(md_session, scope, [w_id], now, clip)
    assert got[(w_id, "bbo")] == [(T0 + 5 * MIN, T0 + 10 * MIN), (T0 + 15 * MIN, T0 + 20 * MIN)]
    assert subscription_intervals(md_session, scope, [w_id + 1000], now, clip) == {}


def test_range_with_no_overlapping_connection_is_empty_not_an_error(md_session):
    _two_runs_five_minutes_apart(md_session)
    scope = scope_range(md_session, T0 + 11 * MIN, T0 + 14 * MIN, T0 + 3_600_000)
    assert scope.runs == {} and scope.conns == {}


def test_a_crashed_run_ends_at_its_last_stored_row_and_is_listed_as_derived(md_session):
    r1, r2, r3 = _seed_with_crashed_middle_run(md_session)
    now = T0 + 10 * 3_600_000
    scope = scope_range(md_session, T0, T0 + 3_000_000, now)
    assert list(scope.runs) == [r1, r2, r3] and scope.derived == {r2} and scope.live == set()
    assert scope.run_end[r2] == T0 + 1_200_050
    (c2,) = (i for i, c in scope.conns.items() if c.run_id == r2)
    assert scope.conn_end[c2] == T0 + 1_200_050
    only = scope_run(md_session, r2, now)
    assert list(only.runs) == [r2] and only.derived == {r2} and only.run_end == {r2: T0 + 1_200_050}


def test_a_run_with_an_open_connection_and_fresh_data_is_live_and_its_subscription_runs_to_now(md_session):
    w = Asset(name="W", asset_type="perpetual", asset_index=200, sz_decimals=1, first_seen_at=0)
    run = Run(kind="collector", init_time=T0)
    md_session.add_all([w, run])
    md_session.flush()
    conn = Connection(run_id=run.id, init_time=T0)
    md_session.add(conn)
    md_session.flush()
    md_session.add_all([
        ConnectionSubscription(connection_id=conn.id, coin_id=w.id, channel="bbo", subscribed_at=T0),
        Bbo(coin_id=w.id, connection_id=conn.id, server_time=T0 + 58 * MIN, local_recv_time=T0 + 58 * MIN + 1,
            bid_px=PX, bid_sz=PX, bid_n=1, ask_px=PX, ask_sz=PX, ask_n=1)])
    md_session.commit()
    now = T0 + 60 * MIN
    for scope in (scope_run(md_session, run.id, now), scope_range(md_session, T0, now + MIN, now)):
        assert scope.live == {run.id} and scope.derived == set() and conn.id not in scope.conn_end
        assert subscription_intervals(md_session, scope, None, now, None) == {(w.id, "bbo"): [(T0, now)]}
    stale = scope_run(md_session, run.id, T0 + 70 * MIN)                      # last row 12 min old: crashed
    assert stale.live == set() and stale.derived == {run.id} and stale.run_end[run.id] == T0 + 58 * MIN + 1


def test_scoping_a_missing_run_is_a_clear_error(md_session):
    with pytest.raises(ValueError, match="run 999999 does not exist"):
        scope_run(md_session, 999_999, T0)


def test_a_crashed_ctx_only_connection_ends_at_its_last_ctx_row(md_session):
    w = Asset(name="W", asset_type="perpetual", asset_index=200, sz_decimals=1, first_seen_at=0)
    run = Run(kind="collector", init_time=T0)
    md_session.add_all([w, run])
    md_session.flush()
    conn = Connection(run_id=run.id, init_time=T0)
    md_session.add(conn)
    md_session.flush()
    md_session.add(ConnectionSubscription(connection_id=conn.id, coin_id=w.id, channel="activeAssetCtx",
                                          subscribed_at=T0))
    for t in (T0 + MIN, T0 + 3 * MIN):
        md_session.add(AssetCtx(coin_id=w.id, connection_id=conn.id, local_recv_time=t, oracle_px=PX, mark_px=PX,
                                funding=1, open_interest=PX))
    md_session.commit()
    assert last_activity(md_session, [conn], T0 + 10 * MIN) == {conn.id: T0 + 3 * MIN}


def test_looking_up_last_rows_does_not_leave_its_statement_timeout_on_the_session(md_session):
    """last_activity bounds its own lookups; a later read in the same transaction must not inherit that limit."""
    run = Run(kind="collector", init_time=T0)
    md_session.add(run)
    md_session.flush()
    conn = Connection(run_id=run.id, init_time=T0)
    md_session.add(conn)
    md_session.commit()
    before = md_session.scalar(text("SHOW statement_timeout"))
    assert last_activity(md_session, [conn], T0 + MIN) == {conn.id: T0}
    assert md_session.scalar(text("SHOW statement_timeout")) == before
    scope_range(md_session, T0, T0 + MIN, T0 + MIN)                         # the same through the public scoping
    assert md_session.scalar(text("SHOW statement_timeout")) == before
