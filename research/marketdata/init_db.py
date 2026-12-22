"""`research.cli init-db`: create the two market-data databases named in .env and build their tables.

Only ever fills an empty database: one that already has tables is checked, never changed. The URLs come from the
environment, so no password is typed on a command line."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from research import db
from research.marketdata.schema import schema_problem

CHAIN = Path(__file__).resolve().parents[2] / "alembic_marketdata"


# Tables, views and the like outside PostgreSQL's and TimescaleDB's own schemas that no extension owns.
_USER_RELATIONS = text("""
    SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname !~ '^(pg_|information_schema$|_timescaledb)'
      AND NOT EXISTS (SELECT 1 FROM pg_depend d
                      WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')""")


def _create_if_missing(url: str) -> bool:
    """Create the database ``url`` names, through the server's `postgres` database; False if it exists."""
    target = make_url(url)
    engine = db.make_engine(url, connect_args=db.DB_CONNECT_ARGS, poolclass=NullPool)
    server = db.make_engine(target.set(database="postgres").render_as_string(hide_password=False),
                            connect_args=db.DB_CONNECT_ARGS, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        engine.connect().close()
        return False
    except OperationalError as refused:
        with server.connect() as conn:
            if conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": target.database}).scalar():
                raise refused
            conn.execute(text(f"CREATE DATABASE {server.dialect.identifier_preparer.quote(target.database or '')}"))
            return True
    finally:
        engine.dispose()
        server.dispose()


def init_database(url: str) -> str:
    """Make sure the database ``url`` names exists and has the market-data tables; what was done, in a few words.
    SystemExit if it holds anything else than the schema this code expects."""
    created = _create_if_missing(url)
    engine = db.make_engine(url, connect_args=db.DB_CONNECT_ARGS, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            if conn.execute(_USER_RELATIONS).scalar():
                if problem := schema_problem(conn):
                    raise SystemExit(f"{make_url(url).database} is not empty and {problem}; nothing was changed")
                return "ready, nothing to do"
        config = Config(str(CHAIN / "alembic_marketdata.ini"))
        config.set_main_option("script_location", str(CHAIN).replace("%", "%%"))
        config.cmd_opts = argparse.Namespace(x=[f"db_url={url}"])
        command.upgrade(config, "head")
    finally:
        engine.dispose()
    return "created, tables built" if created else "was empty, tables built"


def add_init_db_parser(subparsers) -> None:
    p = subparsers.add_parser("init-db", help="create the databases named in .env if they are missing and build the "
                                              "market-data tables in an empty one; never changes one with tables")
    p.set_defaults(func=run_init_db)


def run_init_db(args) -> None:
    urls = [db.market_database_url("build the collection tables in")]
    if os.environ.get(db.MARKET_TEST_DB_ENV):
        if db.database_name(db.MARKET_TEST_DB_ENV) != db.MARKET_TEST_DB_NAME:
            raise SystemExit(f"{db.MARKET_TEST_DB_ENV} must name {db.MARKET_TEST_DB_NAME}: tests delete every row of it")
        urls.append(db.database_url(db.MARKET_TEST_DB_ENV))
    for url in urls:
        print(f"{make_url(url).database}: {init_database(url)}")
