import os

import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

load_dotenv()

TEST_DB_NAME = "hl_general_test"
REQUIRED_TABLES = {
    "assets",
    "runs",
    "run_asset_activity",
    "connections",
    "connection_subscriptions",
    "bbo",
    "trades",
}
# FK dependents first, FK targets last.
_DELETE_ORDER = [
    "trades",
    "bbo",
    "connection_subscriptions",
    "run_asset_activity",
    "connections",
    "runs",
    "assets",
]


@pytest.fixture(scope="session")
def md_engine():
    """Schema is NOT managed here -- hl_general_test is migrated once, outside
    pytest, by market_making_hyperliquid's own Alembic chain (see
    .env.example). This fixture only opens the connection.

    Every test using md_session DELETES ALL ROWS from the market-data tables
    after each test, so the guards below ensure a misconfigured
    MARKET_DATA_TEST_DATABASE_URL can never point this at the real
    collection database or any other database."""
    url = os.environ.get("MARKET_DATA_TEST_DATABASE_URL")
    if url is None:
        pytest.skip("MARKET_DATA_TEST_DATABASE_URL not configured — see .env.example")

    main_url = os.environ.get("MARKET_DATA_DATABASE_URL")
    if main_url is not None and url == main_url:
        pytest.exit(
            "REFUSING TO RUN: MARKET_DATA_TEST_DATABASE_URL is identical to "
            "MARKET_DATA_DATABASE_URL. These fixtures DELETE every row in the "
            "market-data tables after each test -- this must never point at "
            "the real collection database.",
            returncode=1,
        )
    if make_url(url).database != TEST_DB_NAME:
        pytest.exit(
            f"REFUSING TO RUN: MARKET_DATA_TEST_DATABASE_URL must point at a "
            f"database literally named {TEST_DB_NAME!r}, got "
            f"{make_url(url).database!r}. These fixtures DELETE every row in "
            f"the market-data tables after each test.",
            returncode=1,
        )

    engine = create_engine(url)
    missing = REQUIRED_TABLES - set(inspect(engine).get_table_names())
    if missing:
        pytest.exit(
            f"{TEST_DB_NAME} is missing {sorted(missing)}. Create it and run "
            "market_making_hyperliquid's Alembic chain against it:\n"
            f"  createdb {TEST_DB_NAME}\n"
            "  cd market_making_hyperliquid/python_src/database && "
            'python -m alembic -x db_url="$MARKET_DATA_TEST_DATABASE_URL" upgrade head',
            returncode=1,
        )

    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def md_session_factory(md_engine):
    return sessionmaker(bind=md_engine, expire_on_commit=False)


@pytest.fixture
def md_session(md_session_factory):
    session = md_session_factory()
    yield session
    session.rollback()
    for table in _DELETE_ORDER:
        session.execute(text(f"DELETE FROM {table}"))
    session.commit()
    session.close()


@pytest.fixture(autouse=True)
def _all_usdc(monkeypatch):
    """CLI tests: every coin is USDC-priced unless a test overrides it (no API calls)."""
    from research.marketdata.stablecoins import QuoteInfo
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes",
                        lambda client, coins: QuoteInfo({c: "USDC" for c in coins}, {}))
