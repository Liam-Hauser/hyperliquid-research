"""Run/connection bookkeeping for the market-data collector.

Single responsibility: write the lifecycle rows (runs, connections,
connection_subscriptions, run_asset_activity) following market_making_hyperliquid's
"Collection Guide" -- start outermost to innermost, close innermost to outermost.
Each method opens its own short session and commits.

Closing is idempotent: every close/end UPDATE only touches rows whose end
column is still NULL, so a second close never overwrites the first one's
values. ``close_connection`` / ``end_run`` return False (and log a WARNING)
when there was nothing left to close. Free text is cut to its column here, once.
"""

from __future__ import annotations

import logging
import subprocess
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from research.marketdata.coverage import last_activity
from research.marketdata.schema import (
    Connection,
    ConnectionSubscription,
    Run,
    RunAssetActivity,
)
from research.timeutil import format_utc

if TYPE_CHECKING:    # the collector side (websocket) must not load with the research reads
    from research.marketdata.ws_client import DisconnectInfo

NOTES_MAX_CHARS = 256
DETAIL_MAX_CHARS = 128
GIT_TIMEOUT_S = 5
STALE_DETAIL = "not closed (process ended abruptly); closed at next start"

logger = logging.getLogger(__name__)


def git_hash() -> str | None:
    """`git rev-parse HEAD` in the current directory; None on any failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):   # no git, no repository, or too slow
        return None
    return result.stdout.strip() or None


class CollectionTracker:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def _insert(self, obj) -> int:
        with self._session_factory() as session:
            session.add(obj)
            session.commit()
            return obj.id

    def start_run(self, init_ms: int, notes: str | None, git_hash: str | None) -> int:
        if notes is not None and len(notes) > NOTES_MAX_CHARS:   # the full list is in the log
            notes = notes[: NOTES_MAX_CHARS - 3] + "..."
        return self._insert(Run(kind="collector", init_time=init_ms, git_hash=git_hash, notes=notes))

    def open_connection(self, run_id: int, init_ms: int) -> int:
        return self._insert(Connection(run_id=run_id, init_time=init_ms))

    def add_subscription(self, connection_id: int, coin_id: int, channel: str, at_ms: int) -> None:
        self._insert(ConnectionSubscription(
            connection_id=connection_id, coin_id=coin_id, channel=channel, subscribed_at=at_ms))

    def start_activity(self, run_id: int, coin_id: int, at_ms: int) -> None:
        self._insert(RunAssetActivity(run_id=run_id, coin_id=coin_id, activity="collecting", started_at=at_ms))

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
            result = self._close_conn(session, connection_id, ended_ms, end_reason=info.reason,
                                      ended_by=info.initiator, end_detail=detail,
                                      num_packets=num_packets, num_trades=num_trades)
            session.commit()
        if result.rowcount == 0:
            logger.warning("connection %d was already closed (or does not exist); left as is", connection_id)
            return False
        return True

    def end_activities(self, run_id: int, at_ms: int) -> None:
        with self._session_factory() as session:
            self._end_activities(session, run_id, at_ms)
            session.commit()

    def end_run(self, run_id: int, ended_ms: int, reason: str) -> bool:
        """End the run; False if it was already ended."""
        with self._session_factory() as session:
            result = self._end_run(session, run_id, ended_ms, reason)
            session.commit()
        if result.rowcount == 0:
            logger.warning("run %d was already ended (or does not exist); left as is", run_id)
            return False
        return True

    def close_stale(self, now_ms: int) -> None:
        """Close every collector run a crashed process left open (each is logged with its end).

        The collector is the single writer (one per machine, under a lock), so a run still open when a
        collector starts is stale. Each open connection ends at its last stored row (never later than
        ``now_ms``; its init_time if it stored nothing), the run at its latest connection end. The next
        run's start time is deliberately not used: it would pretend the dead time was covered."""
        with self._session_factory() as session:
            stale = list(session.scalars(
                select(Run).where(Run.kind == "collector", Run.ended_time.is_(None)).order_by(Run.id)))
            for run in stale:
                conns = list(session.scalars(select(Connection).where(Connection.run_id == run.id)))
                open_conns = [c for c in conns if c.ended_time is None]
                try:
                    seen = last_activity(session, open_conns, now_ms)
                except DBAPIError as exc:   # e.g. the statement timeout: leave this run open, try the others
                    session.rollback()
                    logger.error("could not close stale run %d (%s); it stays open until the next start",
                                 run.id, getattr(exc, "orig", exc))
                    continue
                ends = [c.ended_time for c in conns if c.ended_time is not None]
                for conn in open_conns:
                    end = seen[conn.id]
                    ends.append(end)
                    self._close_conn(session, conn.id, end, end_reason="error", ended_by="network",
                                     end_detail=STALE_DETAIL)
                run_end = max([run.init_time, *ends])
                self._end_activities(session, run.id, run_end)
                self._end_run(session, run.id, run_end, "error")
                session.commit()
                logger.warning("closed stale run %d (ended abruptly) at %s UTC", run.id,
                               format_utc(run_end))

    # The idempotent close/end statements shared by the normal paths and close_stale: each only touches
    # rows whose end column is still NULL.

    @staticmethod
    def _close_conn(session: Session, connection_id: int, ended_ms: int, **values):
        """Unsubscribe the connection's open subscriptions and close it if still open; the Connection result."""
        session.execute(
            update(ConnectionSubscription)
            .where(ConnectionSubscription.connection_id == connection_id,
                   ConnectionSubscription.unsubscribed_at.is_(None))
            .values(unsubscribed_at=ended_ms))
        return session.execute(
            update(Connection).where(Connection.id == connection_id, Connection.ended_time.is_(None))
            .values(ended_time=ended_ms, **values))

    @staticmethod
    def _end_activities(session: Session, run_id: int, at_ms: int) -> None:
        session.execute(
            update(RunAssetActivity)
            .where(RunAssetActivity.run_id == run_id, RunAssetActivity.ended_at.is_(None))
            .values(ended_at=at_ms))

    @staticmethod
    def _end_run(session: Session, run_id: int, ended_ms: int, reason: str):
        return session.execute(
            update(Run).where(Run.id == run_id, Run.ended_time.is_(None))
            .values(ended_time=ended_ms, end_reason=reason))
