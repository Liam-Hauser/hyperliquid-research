"""When each coin was actually being collected: interval arithmetic, and which runs and connections a
range or a single run covers (with the end of a run that crashed derived from its last stored row).

A run that never recorded an end is either still collecting (it is the latest collector run and stored a
row in the last ``ACTIVE_WINDOW_MS``: ``RangeScope.live``) or crashed (``RangeScope.derived``: its end is
its last stored row, as `CollectionTracker.close_stale` would set it). Scoping never refuses a live run:
the caller decides, because an export must (a moving target) and a research read of the running
collection must not.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from research.marketdata.schema import Connection, ConnectionSubscription, Run
from research.marketdata.tracker import last_activity

ACTIVE_WINDOW_MS = 5 * 60_000     # a collector run with a row this recent is still running


def merge_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Union of [start, end) intervals, sorted; touching intervals merge, empty ones are dropped."""
    merged: list[list[int]] = []
    for start, end in sorted(i for i in intervals if i[1] > i[0]):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def gaps(intervals: Iterable[tuple[int, int]], lo: int, hi: int) -> list[tuple[int, int]]:
    """The parts of ``[lo, hi)`` that no interval covers."""
    out: list[tuple[int, int]] = []
    cursor = lo
    for start, end in merge_intervals(intervals):
        if start >= hi:
            break
        if start > cursor:
            out.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < hi:
        out.append((cursor, hi))
    return out


@dataclass(frozen=True)
class RangeScope:
    runs: dict[int, Run]            # ordered by start time
    conns: dict[int, Connection]
    run_end: dict[int, int]         # effective end of each run (a live run: its last stored row so far)
    conn_end: dict[int, int]        # effective end of each connection; absent for a live run's open ones
    derived: set[int]               # runs never closed whose end comes from their last stored row
    live: set[int]                  # runs still collecting


def _unclosed_ends(session, unclosed: list[Run], now_ms: int) -> tuple[dict[int, int], dict[int, int], set[int]]:
    """For runs never closed: run id -> end and connection id -> end, from the last stored row, and which
    of those runs are live (the latest collector run, last row recent). A live run's open connections get
    no end: they are still collecting."""
    if not unclosed:
        return {}, {}, set()
    latest = session.scalar(
        select(Run.id).where(Run.kind == "collector").order_by(Run.init_time.desc(), Run.id.desc()).limit(1))
    conns = list(session.scalars(select(Connection).where(Connection.run_id.in_([r.id for r in unclosed]))))
    try:
        seen = last_activity(session, [c for c in conns if c.ended_time is None], now_ms)
    except DBAPIError as exc:
        raise ValueError(f"could not find the last stored row of the unclosed run(s) "
                         f"{', '.join(str(r.id) for r in unclosed)} ({getattr(exc, 'orig', exc)}); start "
                         f"`collect` once to close them, then export again") from None
    conn_end = {c.id: (c.ended_time if c.ended_time is not None else seen[c.id]) for c in conns}
    run_end = {r.id: max([r.init_time, *(conn_end[c.id] for c in conns if c.run_id == r.id)]) for r in unclosed}
    live = {i for i, end in run_end.items() if i == latest and end > now_ms - ACTIVE_WINDOW_MS}
    for c in conns:
        if c.run_id in live and c.ended_time is None:
            del conn_end[c.id]
    return run_end, conn_end, live


def _effective_ends(runs: dict[int, Run], conns: dict[int, Connection], d_run: dict[int, int],
                    d_conn: dict[int, int], live: set[int]) -> tuple[dict[int, int], dict[int, int]]:
    run_end = {i: (r.ended_time if r.ended_time is not None else d_run[i]) for i, r in runs.items()}
    conn_end = {i: (c.ended_time if c.ended_time is not None else d_conn.get(i, run_end[c.run_id]))
                for i, c in conns.items() if not (c.ended_time is None and c.run_id in live)}
    return run_end, conn_end


def scope_run(session, run_id: int, now_ms: int) -> RangeScope:
    """One run with all its connections. ValueError if the run does not exist."""
    run = session.get(Run, run_id)
    if run is None:
        raise ValueError(f"run {run_id} does not exist")
    d_run, d_conn, live = _unclosed_ends(session, [run] if run.ended_time is None else [], now_ms)
    conns = {c.id: c for c in session.scalars(select(Connection).where(Connection.run_id == run_id))}
    run_end, conn_end = _effective_ends({run.id: run}, conns, d_run, d_conn, live)
    return RangeScope({run.id: run}, conns, run_end, conn_end, set(d_run) - live, live)


def scope_range(session, start_ms: int, end_ms: int, now_ms: int) -> RangeScope:
    """The runs and connections that overlap ``[start_ms, end_ms)``, in start order. Empty when none does."""
    candidates = list(session.scalars(select(Run).where(Run.init_time < end_ms).order_by(Run.init_time, Run.id)))
    d_run, d_conn, live = _unclosed_ends(session, [r for r in candidates if r.ended_time is None], now_ms)
    runs = {r.id: r for r in candidates if (r.ended_time if r.ended_time is not None else d_run[r.id]) > start_ms}
    live &= set(runs)
    all_conns = {c.id: c for c in session.scalars(
        select(Connection).where(Connection.run_id.in_(list(runs) or [-1])).order_by(Connection.id))}
    run_end, conn_end = _effective_ends(runs, all_conns, d_run, d_conn, live)
    conns = {i: c for i, c in all_conns.items() if c.init_time < end_ms and conn_end.get(i, now_ms) > start_ms}
    used = {c.run_id for c in conns.values()} | live
    runs = {i: r for i, r in runs.items() if i in used}
    return RangeScope(runs, conns, {i: run_end[i] for i in runs}, {i: e for i, e in conn_end.items() if i in conns},
                      {i for i in runs if i in d_run} - live, live)


def subscription_spans(session, scope: RangeScope, coin_ids: Collection[int] | None, now_ms: int,
                       clip: tuple[int, int] | None) -> list[tuple[int, str, int, int, int]]:
    """(coin_id, channel, connection_id, start, end) for each subscription on the scope's connections, by
    start time. An open subscription ends at its connection's end, else at ``now_ms`` (the connection is
    still collecting). With ``clip`` the span is cut to ``[lo, hi)`` and dropped if nothing remains."""
    query = (select(ConnectionSubscription.coin_id, ConnectionSubscription.channel,
                    ConnectionSubscription.connection_id, ConnectionSubscription.subscribed_at,
                    ConnectionSubscription.unsubscribed_at)
             .where(ConnectionSubscription.connection_id.in_(list(scope.conns) or [-1]))
             .order_by(ConnectionSubscription.subscribed_at, ConnectionSubscription.id))
    if coin_ids is not None:
        query = query.where(ConnectionSubscription.coin_id.in_(list(coin_ids) or [-1]))
    spans = []
    for coin_id, channel, conn_id, begin, unsub in session.execute(query):
        end = unsub if unsub is not None else scope.conn_end.get(conn_id, now_ms)
        if clip is not None:
            begin, end = max(begin, clip[0]), min(end, clip[1])
            if end <= begin:
                continue
        spans.append((coin_id, channel, conn_id, begin, end))
    return spans


def subscription_intervals(session, scope: RangeScope, coin_ids: Collection[int] | None, now_ms: int,
                           clip: tuple[int, int] | None) -> dict[tuple[int, str], list[tuple[int, int]]]:
    """(coin_id, channel) -> the merged intervals during which it was being collected."""
    raw: dict[tuple[int, str], list[tuple[int, int]]] = {}
    for coin_id, channel, _conn_id, begin, end in subscription_spans(session, scope, coin_ids, now_ms, clip):
        raw.setdefault((coin_id, channel), []).append((begin, end))
    return {key: merge_intervals(iv) for key, iv in raw.items()}
