import logging
import os
import sys
import types
from unittest.mock import patch

import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from research.marketdata import writer as writer_module

load_dotenv()

DB_URL = "postgresql://u:p@localhost:5432/hl_general"   # CLI tests only: never connected to
TEST_DB_NAME = "hl_general_test"
SCRATCH_DB = "hl_general_test_restore"   # created and always dropped by scratch_url
REQUIRED_TABLES = {
    "assets",
    "runs",
    "run_asset_activity",
    "connections",
    "connection_subscriptions",
    "bbo",
    "trades",
    "asset_ctx",
    "funding_rate",
}
# FK dependents first, FK targets last.
_DELETE_ORDER = [
    "funding_rate",
    "asset_ctx",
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
            f"{TEST_DB_NAME} is missing {sorted(missing)}. Create it and build the tables:\n"
            f"  createdb {TEST_DB_NAME}\n"
            "  python -m alembic -c alembic_marketdata/alembic_marketdata.ini "
            "-x db_url=$env:MARKET_DATA_TEST_DATABASE_URL upgrade head  (PowerShell)",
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


@pytest.fixture
def patch_writer(monkeypatch):
    """``patch_writer(MAX_BATCH_ROWS=5, sleep=...)``: replace the writer module's tuning constants or sleep."""
    def patch(**names):
        for name, value in names.items():
            monkeypatch.setattr(writer_module, name, value)
    return patch


@pytest.fixture(autouse=True)
def _all_usdc(monkeypatch):
    """CLI tests: every coin is USDC-priced unless a test overrides it (no API calls)."""
    from research.marketdata.stablecoins import StableMap
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes",
                        lambda client, coins: StableMap({"": "USDC"}, {}))


@pytest.fixture
def db_url(monkeypatch):
    """MARKET_DATA_DATABASE_URL for the CLI tests (a name the deny-list accepts; no connection is made)."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    return DB_URL


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """Run in a temp cwd (logs/ lands there) and leave the root logger as found."""
    monkeypatch.chdir(tmp_path)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for h in list(root.handlers):
        if h not in handlers:
            root.removeHandler(h)
            h.close()
    root.setLevel(level)


@pytest.fixture
def market_client():
    with patch("research.marketdata.collect_cli.default_client") as client_cls:
        yield client_cls


@pytest.fixture
def patched(market_client):
    """collect_cli with the collector (and the market client) patched out; yields the collector class."""
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls:
        collector_cls.return_value.run.return_value = 5
        yield collector_cls


@pytest.fixture
def keyboard(monkeypatch):
    """Fake msvcrt: ``keyboard(chars)`` queues the characters ``terminal.read_key`` reads."""
    def feed(chars):
        pending = list(chars)
        fake = types.SimpleNamespace(kbhit=lambda: bool(pending), getwch=lambda: pending.pop(0))
        monkeypatch.setitem(sys.modules, "msvcrt", fake)
    return feed


@pytest.fixture
def scratch_url(md_engine):
    """A freshly created empty database on the same server; dropped afterwards. Skips when the role cannot create one."""
    admin = create_engine(md_engine.url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{SCRATCH_DB}"'))
    except DBAPIError as exc:
        admin.dispose()
        pytest.skip(f"CREATE DATABASE is not permitted here: {exc.orig}")
    try:
        yield md_engine.url.set(database=SCRATCH_DB).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
        admin.dispose()
