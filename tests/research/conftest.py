import os

import pytest
from dotenv import load_dotenv
from sqlalchemy import (BigInteger, Boolean, Column, Integer, MetaData, String,
                         Table, create_engine)
from sqlalchemy.orm import sessionmaker

from research.data.schema import Base

load_dotenv()


@pytest.fixture(scope="session")
def research_test_engine():
    url = os.environ["RESEARCH_TEST_DATABASE_URL"]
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
    yield engine
    Base.metadata.drop_all(engine)
    # Drop the assets table separately since it's no longer in Base.metadata
    assets_table.drop(engine)


@pytest.fixture
def db_session(research_test_engine):
    session_factory = sessionmaker(bind=research_test_engine, expire_on_commit=False)
    session = session_factory()
    yield session
    for table in reversed(Base.metadata.sorted_tables):
        session.execute(table.delete())
    session.commit()
    session.close()
