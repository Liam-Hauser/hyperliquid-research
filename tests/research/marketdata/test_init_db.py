"""`init-db` against real, disposable databases; and the schema revision this code expects."""
import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from research.cli import main
from research.marketdata.init_db import CHAIN, init_database
from research.marketdata.schema import SCHEMA_REVISIONS, schema_problem


def _execute(url: str, sql: str):
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            result = conn.execute(text(sql))
            return result.scalar() if result.returns_rows else None
    finally:
        engine.dispose()


def test_the_expected_revision_is_the_head_of_this_repos_chain():
    assert ScriptDirectory(str(CHAIN)).get_current_head() == SCHEMA_REVISIONS["alembic_version_hl_research"]


def test_the_test_database_is_at_the_expected_revision(md_engine):
    with md_engine.connect() as conn:
        assert schema_problem(conn) is None


def test_a_missing_database_is_created_and_a_finished_one_left_alone(scratch_url):
    admin = scratch_url.rpartition("/")[0] + "/postgres"
    engine = create_engine(admin, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.execute(text("DROP DATABASE hl_general_test_restore"))
    engine.dispose()
    assert init_database(scratch_url) == "created, tables built"
    _execute(scratch_url, "INSERT INTO runs (kind, init_time) VALUES ('collector', 7)")
    assert init_database(scratch_url) == "ready, nothing to do"
    assert _execute(scratch_url, "SELECT init_time FROM runs") == 7


def test_an_empty_database_is_filled(scratch_url):
    _execute(scratch_url, "CREATE EXTENSION IF NOT EXISTS timescaledb")      # its own tables and views do not count
    assert init_database(scratch_url) == "was empty, tables built"


@pytest.mark.parametrize("sql, problem", [
    ("CREATE TABLE notes (x int)", "it has no schema revision"),
    ("CREATE SCHEMA app; CREATE TABLE app.orders (x int)", "it has no schema revision"),
    ("CREATE MATERIALIZED VIEW totals AS SELECT 1 AS x", "it has no schema revision"),
    ("CREATE TABLE alembic_version AS SELECT 'a28ecbeae5a3' AS version_num",
     "at revision a28ecbeae5a3, this code expects cebb650c0520"),
])
def test_a_database_with_anything_else_in_it_is_never_changed(scratch_url, sql, problem):
    _execute(scratch_url, sql)
    with pytest.raises(SystemExit, match=f"{problem}.*nothing was changed"):
        init_database(scratch_url)
    assert _execute(scratch_url, "SELECT to_regclass('bbo') IS NULL AND to_regclass('alembic_version_hl_research') IS NULL")


@pytest.mark.parametrize("market, test, message", [
    ("hl_general_test", "hl_general_test", "deny-list"),
    ("hl_general", "hl_general", "must name hl_general_test"),
    ("hl_general", "hl_general_test?dbname=hl_general", "must not have a dbname parameter"),
    ("hl_general?dbname=perp_pairs", "hl_general_test", "must not have a dbname parameter"),
])
def test_the_databases_must_have_the_right_names(monkeypatch, market, test, message):
    monkeypatch.setattr("research.marketdata.init_db.init_database", lambda url: pytest.fail("touched a database"))
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", f"postgresql://u:p@nowhere.invalid/{market}")
    monkeypatch.setenv("MARKET_DATA_TEST_DATABASE_URL", f"postgresql://u:p@nowhere.invalid/{test}")
    with pytest.raises(SystemExit, match=message):
        main(["init-db"])
