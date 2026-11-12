"""Run/connection bookkeeping for the market-data collector.

Single responsibility: write the lifecycle rows (runs, connections,
connection_subscriptions, run_asset_activity) following market_making_hyperliquid's
"Collection Guide" -- start outermost to innermost, close innermost to outermost.
Each method opens its own short session and commits.

Closing is idempotent: every close/end UPDATE only touches rows whose end
column is still NULL, so a second close never overwrites the first one's
values. ``close_connection`` / ``end_run`` return False (and log a WARNING)
when there was nothing left to close.
"""

from __future__ import annotations

import logging
import subprocess

from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from research.marketdata.schema import (
    Bbo,
    Connection,
    ConnectionSubscription,
    Run,
    RunAssetActivity,
    Trade,
)
from research.marketdata.ws_client import DisconnectInfo

NOTES_MAX_CHARS = 256
DETAIL_MAX_CHARS = 128
GIT_TIMEOUT_S = 5
STALE_DETAIL = "not closed (process ended abruptly); closed at next start"
# Rows can carry a server_time older than the connection (replayed trades); looking back this far keeps the
# per-table aggregate on the recent chunks only (the hypertables are partitioned by server_time).
ACTIVITY_LOOKBACK_MS = 24 * 3_600_000

logger = logging.getLogger(__name__)


def git_hash(repo_dir: str | None = None) -> str | None:
    """`git rev-parse HEAD` in repo_dir (default cwd); None on any failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=True,
        )
    except Exception:
        return None
    return result.stdout.strip() or None


def last_activity(session: Session, conns: list[Connection]) -> dict[int, int]:
    """connection id -> the latest of max(server_time) and max(local_recv_time) over its bbo and trades
    rows (fallback: the connection's init_time). Two aggregate queries, however many rows there are."""
    if not conns:
        return {}
    ids = [c.id for c in conns]
    lo = min(c.init_time for c in conns) - ACTIVITY_LOOKBACK_MS
    last = {c.id: c.init_time for c in conns}
    for table in (Bbo, Trade):
        rows = session.execute(
            select(table.connection_id, func.max(table.server_time), func.max(table.local_recv_time))
            .where(table.connection_id.in_(ids), table.server_time >= lo)
            .group_by(table.connection_id)
        )
        for conn_id, server, recv in rows:
            last[conn_id] = max(last[conn_id], server, recv)
    return last


class CollectionTracker:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def start_run(self, init_ms: int, notes: str | None, git_hash: str | None) -> int:
        run = Run(
            kind="collector",
            init_time=init_ms,
            git_hash=git_hash,
            notes=None if notes is None else notes[:NOTES_MAX_CHARS],
        )
        with self._session_factory() as session:
            session.add(run)
            session.commit()
            return run.id

    def open_connection(self, run_id: int, init_ms: int) -> int:
        conn = Connection(run_id=run_id, init_time=init_ms)
        with self._session_factory() as session:
            session.add(conn)
            session.commit()
            return conn.id

    def add_subscription(self, connection_id: int, coin_id: int, channel: str, at_ms: int) -> int:
        sub = ConnectionSubscription(
            connection_id=connection_id,
            coin_id=coin_id,
            channel=channel,
            subscribed_at=at_ms,
        )
        with self._session_factory() as session:
            session.add(sub)
            session.commit()
            return sub.id

    def close_connection(
        self,
        connection_id: int,
        info: DisconnectInfo,
        ended_ms: int,
        num_packets: int,
        num_trades: int,
    ) -> bool:
        """Close the connection and its open subscriptions; False if it was already closed."""
        detail = None if info.detail is None else info.detail[:DETAIL_MAX_CHARS]
        with self._session_factory() as session:
            session.execute(
                update(ConnectionSubscription)
                .where(
                    ConnectionSubscription.connection_id == connection_id,
                    ConnectionSubscription.unsubscribed_at.is_(None),
                )
                .values(unsubscribed_at=ended_ms)
            )
            result = session.execute(
                update(Connection)
                .where(Connection.id == connection_id, Connection.ended_time.is_(None))
                .values(
                    ended_time=ended_ms,
                    end_reason=info.reason,
                    ended_by=info.initiator,
                    end_detail=detail,
                    num_packets=num_packets,
                    num_trades=num_trades,
                )
            )
            session.commit()
        if result.rowcount == 0:
            logger.warning("connection %d was already closed (or does not exist); left as is", connection_id)
            return False
        return True

    def start_activity(self, run_id: int, coin_id: int, at_ms: int) -> None:
        with self._session_factory() as session:
            session.add(
                RunAssetActivity(
                    run_id=run_id, coin_id=coin_id, activity="collecting", started_at=at_ms
                )
            )
            session.commit()

    def end_activities(self, run_id: int, at_ms: int) -> None:
        with self._session_factory() as session:
            session.execute(
                update(RunAssetActivity)
                .where(RunAssetActivity.run_id == run_id, RunAssetActivity.ended_at.is_(None))
                .values(ended_at=at_ms)
            )
            session.commit()

    def end_run(self, run_id: int, ended_ms: int, reason: str) -> bool:
        """End the run; False if it was already ended."""
        with self._session_factory() as session:
            result = session.execute(
                update(Run)
                .where(Run.id == run_id, Run.ended_time.is_(None))
                .values(ended_time=ended_ms, end_reason=reason)
            )
            session.commit()
        if result.rowcount == 0:
            logger.warning("run %d was already ended (or does not exist); left as is", run_id)
            return False
        return True

    def close_stale(self, now_ms: int) -> list[int]:
        """Close every collector run a crashed process left open; returns their ids.

        The collector is the single writer (one per machine, under a lock), so a run still open when a
        collector starts is stale. Each open connection ends at its last stored row (never later than
        ``now_ms``; its init_time if it stored nothing), the run at its latest connection end. The next
        run's start time is deliberately not used: it would pretend the dead time was covered."""
        closed: list[int] = []
        with self._session_factory() as session:
            stale = list(session.scalars(
                select(Run).where(Run.kind == "collector", Run.ended_time.is_(None)).order_by(Run.id)))
            for run in stale:
                conns = list(session.scalars(select(Connection).where(Connection.run_id == run.id)))
                open_conns = [c for c in conns if c.ended_time is None]
                seen = last_activity(session, open_conns)
                ends = [c.ended_time for c in conns if c.ended_time is not None]
                for conn in open_conns:
                    end = min(max(seen[conn.id], conn.init_time), max(now_ms, conn.init_time))
                    ends.append(end)
                    session.execute(
                        update(ConnectionSubscription)
                        .where(ConnectionSubscription.connection_id == conn.id,
                               ConnectionSubscription.unsubscribed_at.is_(None))
                        .values(unsubscribed_at=end))
                    session.execute(
                        update(Connection).where(Connection.id == conn.id, Connection.ended_time.is_(None))
                        .values(ended_time=end, end_reason="error", ended_by="network",
                                end_detail=STALE_DETAIL))
                run_end = max([run.init_time, *ends])
                session.execute(
                    update(RunAssetActivity)
                    .where(RunAssetActivity.run_id == run.id, RunAssetActivity.ended_at.is_(None))
                    .values(ended_at=run_end))
                session.execute(
                    update(Run).where(Run.id == run.id, Run.ended_time.is_(None))
                    .values(ended_time=run_end, end_reason="error"))
                session.commit()
                closed.append(run.id)
                logger.warning("closed stale run %d (ended abruptly) at %s UTC", run.id,
                               datetime.fromtimestamp(run_end / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        return closed
