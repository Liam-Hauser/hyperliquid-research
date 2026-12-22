"""The one place database URLs, engines and session factories are made."""

from __future__ import annotations

import os

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session, sessionmaker

load_dotenv()  # at import, so a test that unsets a variable it needs stays unset

MARKET_DB_ENV = "MARKET_DATA_DATABASE_URL"
MARKET_TEST_DB_ENV = "MARKET_DATA_TEST_DATABASE_URL"
MARKET_TEST_DB_NAME = "hl_general_test"      # its tests delete every row, so they accept no other name
# Databases that belong to other systems or are test databases: never collect or restore into these.
DENIED_DATABASES = frozenset({
    "mm_test", "mm_test_pytest", "research_test", "perp_pairs", "perp_pairs_test", MARKET_TEST_DB_NAME,
})
# Engine settings for every long-lived market-data connection: fail a connect within 10 s and notice a
# dead server through TCP keepalives (~60 s) instead of hanging on a half-open socket. No
# statement_timeout: a large batch insert must never be cut off.
DB_CONNECT_ARGS = {"connect_timeout": 10, "keepalives": 1, "keepalives_idle": 30,
                   "keepalives_interval": 10, "keepalives_count": 3}


def database_url(env: str = MARKET_DB_ENV) -> str:
    url = os.environ.get(env)
    if not url:
        raise SystemExit(f"{env} is not set; point it at the hl_general database (see README)")
    return url


def refuse_denied_database(database: str | None, action: str) -> None:
    """SystemExit if ``database`` is on the deny-list: the one place that rule is written (``action``: "collect
    into", "restore into")."""
    if database in DENIED_DATABASES:
        raise SystemExit(f"refusing to {action} database {database!r}: it is on the deny-list "
                         f"{sorted(DENIED_DATABASES)}")


def database_name(env: str) -> str:
    """The database the URL in ``env`` connects to; SystemExit if it is malformed or does not say so plainly."""
    try:
        url = make_url(database_url(env))
    except ArgumentError:
        raise SystemExit(f"{env} is not a valid database URL") from None
    if not url.database:
        raise SystemExit(f"{env} names no database; it must end in /hl_general (see README)")
    if "dbname" in url.query:
        raise SystemExit(f"{env} must not have a dbname parameter: it overrides the database named in the path")
    return url.database


def market_database_url(action: str) -> str:
    """The market-data database URL for a command that writes to it (``action``: "collect into"), or
    SystemExit if it is malformed, names no database or names a denied one."""
    refuse_denied_database(database_name(MARKET_DB_ENV), action)
    return database_url()


def make_engine(url: str, **kw) -> Engine:
    return create_engine(url, pool_pre_ping=True, **kw)


def session_factory(url: str | None = None, **kw) -> sessionmaker[Session]:
    """Sessions on ``url`` (default: the market-data database); ``kw`` go to the engine."""
    return sessionmaker(bind=make_engine(url or database_url(), **kw), expire_on_commit=False)
