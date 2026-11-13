"""The one place database URLs, engines and session factories are made."""

from __future__ import annotations

import os

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

load_dotenv()  # at import, so a test that unsets a variable it needs stays unset

MARKET_DB_ENV = "MARKET_DATA_DATABASE_URL"


def database_url(env: str = MARKET_DB_ENV) -> str:
    url = os.environ.get(env)
    if not url:
        raise SystemExit(f"{env} is not set; point it at the hl_general database (see README)")
    return url


def make_engine(url: str, **kw) -> Engine:
    return create_engine(url, pool_pre_ping=True, **kw)


def session_factory(url: str | None = None, **kw) -> sessionmaker[Session]:
    """Sessions on ``url`` (default: the market-data database); ``kw`` go to the engine."""
    return sessionmaker(bind=make_engine(url or database_url(), **kw), expire_on_commit=False)
