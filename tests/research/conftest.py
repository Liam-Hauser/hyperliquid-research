import os

import pytest
from dotenv import load_dotenv
from sqlalchemy import (BigInteger, Boolean, Column, Integer, MetaData, String,
                         Table, create_engine, text)
from sqlalchemy.orm import sessionmaker

from research.data.schema import Base

load_dotenv()


@pytest.fixture(scope="session")
def research_test_engine():
    url = os.environ.get("RESEARCH_TEST_DATABASE_URL")
    if url is None:
        pytest.skip("RESEARCH_TEST_DATABASE_URL not configured — see .env.example")
    engine = create_engine(url)
    # `assets` shape for FK targets, matching the reference DB's real
    # column set (spec §10.1) -- research_test doesn't carry
    # market_making_hyperliquid's own schema/enum, just a plain-typed
    # stand-in with every column ensure_asset's INSERT and the reference
    # schema's NOT NULL constraints actually need, so a fixture gap
    # doesn't hide an INSERT failure that would only show up against the
    # real reference DB.
    # Add assets to Base.metadata so FK resolution works when ORM persists
    # Candle/FundingRateHistory objects.
    assets_table = Table(
        "assets", Base.metadata,
        Column("id", Integer, primary_key=True),
        Column("name", String(32), nullable=False),
        Column("asset_type", String(9), nullable=False),
        Column("sz_decimals", Integer, nullable=False),
        Column("first_seen_at", BigInteger, nullable=False),
        Column("asset_index", Integer, nullable=True, unique=True),
        Column("max_leverage", Integer, nullable=True),
        Column("only_isolated", Boolean, nullable=True, default=False),
        Column("full_name", String(128), nullable=True),
        Column("is_active", Boolean, nullable=True, default=True),
        Column("is_delisted", Boolean, nullable=True, default=False),
        Column("delisted_at", BigInteger, nullable=True),
        Column("synced_at", BigInteger, nullable=True),
    )
    Base.metadata.create_all(engine)
    # Un-register assets from Base.metadata after create_all() succeeds, keeping
    # Base.metadata scoped to exactly the 2 tables this package owns
    # (funding_rate_history, candles). The table still exists in the database.
    Base.metadata.remove(assets_table)
    # Stash the table reference on the engine so db_session's teardown can
    # clean up assets rows per-test even though it's no longer in
    # Base.metadata.sorted_tables.
    engine.assets_table = assets_table
    yield engine
    # Only drop assets_table here -- it's a test-local FK-resolution stub,
    # not Alembic-managed. Do NOT drop_all() the Base.metadata tables
    # (funding_rate_history, candles): those are the real, migration-owned
    # tables, and dropping them here would desync alembic_version bookkeeping
    # (it would still say "at head" while the tables no longer exist, turning
    # a future `alembic upgrade head` into a silent no-op). create_all() above
    # is idempotent (checkfirst), so leaving them in place between sessions
    # is safe and simpler.
    # CASCADE is required here: this research_test instance's
    # funding_rate_history/candles tables carry a live coin_id -> assets.id
    # FK constraint (added when this fixture's own create_all() first built
    # them, before alembic tracking existed for this DB -- the checked-in
    # migration itself doesn't declare the FK). A plain DROP TABLE assets
    # fails with DependentObjectsStillExist. CASCADE only drops that FK
    # constraint object, not the funding_rate_history/candles tables or
    # their rows -- next session's create_all() recreates a fresh assets
    # stub either way.
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS assets CASCADE"))


@pytest.fixture
def db_session(research_test_engine):
    session_factory = sessionmaker(bind=research_test_engine, expire_on_commit=False)
    session = session_factory()
    yield session
    # Delete FK-referencing tables (funding_rate_history, candles) first,
    # then assets -- assets rows are referenced by coin_id FKs on both, so
    # deleting assets first would violate those constraints.
    for table in reversed(Base.metadata.sorted_tables):
        session.execute(table.delete())
    session.execute(research_test_engine.assets_table.delete())
    session.commit()
    session.close()
