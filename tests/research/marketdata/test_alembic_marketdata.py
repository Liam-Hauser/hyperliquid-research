"""alembic_marketdata builds, in an empty database, exactly the market-data schema the private schema repository's
chain gave hl_general_test; and it refuses databases another chain manages."""
import argparse
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import NullPool

from conftest import REQUIRED_TABLES

CHAIN = Path(__file__).resolve().parents[3] / "alembic_marketdata"

# Each query returns sorted rows describing REQUIRED_TABLES (bound as :tables) in one database.
FINGERPRINT_QUERIES = {
    # column order, not ordinal_position: a dropped column leaves a gap in ordinal_position
    "columns": """select table_name, rank() over (partition by table_name order by ordinal_position), column_name, data_type, udt_name, character_maximum_length,
                         is_nullable, column_default, is_identity, identity_generation
                  from information_schema.columns where table_schema = 'public' and table_name = any(:tables)""",
    "constraints": """select conrelid::regclass::text, conname, pg_get_constraintdef(oid) from pg_constraint
                      where connamespace = 'public'::regnamespace and conrelid::regclass::text = any(:tables)""",
    "indexes": """select tablename, indexname, indexdef from pg_indexes
                  where schemaname = 'public' and tablename = any(:tables)""",
    "enums": """select distinct t.typname, e.enumsortorder, e.enumlabel
                from pg_attribute a join pg_type t on t.oid = a.atttypid join pg_enum e on e.enumtypid = t.oid
                where a.attrelid::regclass::text = any(:tables)""",
    "dimensions": """select hypertable_name, column_name, integer_interval, integer_now_func
                     from timescaledb_information.dimensions where hypertable_name = any(:tables)""",
    "compression": """select hypertable_name, attname, segmentby_column_index, orderby_column_index, orderby_asc,
                             orderby_nullsfirst
                      from timescaledb_information.compression_settings where hypertable_name = any(:tables)""",
    "policies": """select hypertable_name, proc_name, config::jsonb - 'hypertable_id'
                   from timescaledb_information.jobs where hypertable_name = any(:tables)""",
}


def _fingerprint(url: str) -> dict[str, list[tuple]]:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return {name: sorted(tuple(map(str, row)) for row in conn.execute(text(sql), {"tables": sorted(REQUIRED_TABLES)}))
                    for name, sql in FINGERPRINT_QUERIES.items()}
    finally:
        engine.dispose()


def _alembic(url: str, *steps: tuple[str, str]) -> None:
    config = Config(str(CHAIN / "alembic_marketdata.ini"))
    config.set_main_option("script_location", str(CHAIN))
    config.cmd_opts = argparse.Namespace(x=[f"db_url={url}"])
    for action, revision in steps:
        getattr(command, action)(config, revision)


def test_baseline_rebuilds_the_schema_of_the_test_database_and_downgrades_to_nothing(md_engine, scratch_url):
    _alembic(scratch_url, ("upgrade", "head"))
    built, reference = _fingerprint(scratch_url), _fingerprint(md_engine.url.render_as_string(hide_password=False))
    assert all(reference.values()), "the reference fingerprint is empty: the queries match nothing"
    for name in FINGERPRINT_QUERIES:
        assert built[name] == reference[name], name

    _alembic(scratch_url, ("downgrade", "base"))
    assert not any(_fingerprint(scratch_url)[name] for name in ("columns", "enums", "dimensions"))
    _alembic(scratch_url, ("upgrade", "head"))  # the downgrade left nothing behind that blocks a rebuild


def test_refuses_a_database_another_chain_manages(scratch_url):
    engine = create_engine(scratch_url, poolclass=NullPool)
    with engine.begin() as conn:
        conn.execute(text("create table alembic_version (version_num varchar(32) primary key)"))
    engine.dispose()
    with pytest.raises(SystemExit, match="it has alembic_version, so another Alembic chain manages it"):
        _alembic(scratch_url, ("upgrade", "head"))


def test_refuses_the_owners_test_database_which_the_other_chain_built(md_engine):
    with md_engine.connect() as conn:
        if not inspect(conn).has_table("alembic_version"):
            pytest.skip("hl_general_test was built by this chain (no alembic_version): only the owner's is refused")
    with pytest.raises(SystemExit, match="'hl_general_test': it has alembic_version"):
        _alembic(md_engine.url.render_as_string(hide_password=False), ("upgrade", "head"))


def test_an_empty_db_url_is_refused_and_never_falls_back_to_the_collection_database(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", "postgresql://u:p@nowhere.invalid:1/hl_general")
    with pytest.raises(SystemExit, match="pass -x db_url"):
        _alembic("", ("upgrade", "head"))
