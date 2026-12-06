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
# Databases that belong to other systems or are test databases: never collect or restore into these.
DENIED_DATABASES = frozenset({
    "mm_test", "mm_test_pytest", "research_test", "perp_pairs", "perp_pairs_test", "hl_general_test",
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


def market_database_url(action: str) -> str:
    """The market-data database URL for a command that writes to it (``action``: "collect into"), or
    SystemExit if it is malformed, names no database or names a denied one."""
    url = database_url()
    try:
        database = make_url(url).database
    except ArgumentError:
        raise SystemExit(f"{MARKET_DB_ENV} is not a valid database URL") from None
    if not database:
        raise SystemExit(f"{MARKET_DB_ENV} names no database; it must end in /hl_general (see README)")
    refuse_denied_database(database, action)
    return url


def make_engine(url: str, **kw) -> Engine:
    return create_engine(url, pool_pre_ping=True, **kw)


def session_factory(url: str | None = None, **kw) -> sessionmaker[Session]:
    """Sessions on ``url`` (default: the market-data database); ``kw`` go to the engine."""
    return sessionmaker(bind=make_engine(url or database_url(), **kw), expire_on_commit=False)
