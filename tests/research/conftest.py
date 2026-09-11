import os

import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from research.data.schema import Base

load_dotenv()

REQUIRED_TABLES = {"assets", "candles", "funding_rate_history", "alembic_research_version"}


@pytest.fixture(scope="session")
def research_test_engine():
    """Schema is NOT managed here -- `assets` comes from
    scripts/bootstrap_research_test_assets.py (run once, outside pytest,
    per the README's setup steps) and `funding_rate_history`/`candles`
    come from `alembic_research`'s own migration chain (also applied once,
    outside pytest). This fixture only opens the connection; it creates
    and drops nothing.

    Every test using this fixture (via db_session) DELETES ALL ROWS from
    assets/candles/funding_rate_history after each test -- the guards
    below exist so a misconfigured RESEARCH_TEST_DATABASE_URL can never
    point this at the shared reference database or any database other
    than a properly-named, properly-bootstrapped `research_test`."""
    url = os.environ.get("RESEARCH_TEST_DATABASE_URL")
    if url is None:
        pytest.skip("RESEARCH_TEST_DATABASE_URL not configured — see .env.example")

    reference_url = os.environ.get("REFERENCE_DATABASE_URL")
    if reference_url is not None and url == reference_url:
        pytest.exit(
            "REFUSING TO RUN: RESEARCH_TEST_DATABASE_URL is identical to "
            "REFERENCE_DATABASE_URL. These fixtures DELETE every row in "
            "assets/candles/funding_rate_history after each test — this "
            "must never point at the shared reference database.",
            returncode=1,
        )
    if make_url(url).database != "research_test":
        pytest.exit(
            f"REFUSING TO RUN: RESEARCH_TEST_DATABASE_URL must point at a "
            f"database literally named 'research_test', got "
            f"{make_url(url).database!r}. These fixtures DELETE every row "
            f"in assets/candles/funding_rate_history after each test.",
            returncode=1,
        )

    engine = create_engine(url)
    existing_tables = set(inspect(engine).get_table_names())
    missing = REQUIRED_TABLES - existing_tables
    if missing:
        pytest.exit(
            f"research_test is missing {sorted(missing)}. Run, in order:\n"
            "  1. python -m scripts.bootstrap_research_test_assets\n"
            "  2. alembic -c alembic_research/alembic_research.ini "
            '-x db_url="$RESEARCH_TEST_DATABASE_URL" upgrade head',
            returncode=1,
        )

    yield engine


@pytest.fixture
def db_session(research_test_engine):
    session_factory = sessionmaker(bind=research_test_engine, expire_on_commit=False)
    session = session_factory()
    yield session
    # sorted_tables puts FK targets first (e.g. ['assets', 'candles',
    # 'funding_rate_history']) -- reversed() deletes the dependents
    # (candles/funding_rate_history) before their FK target (assets).
    for table in reversed(Base.metadata.sorted_tables):
        session.execute(table.delete())
    session.commit()
    session.close()
