"""Builds the market-data tables in an EMPTY database, for anyone without the private schema repository:

    python -m alembic -c alembic_marketdata/alembic_marketdata.ini -x db_url=<URL> upgrade head

The owner's databases are built and migrated by that repository's chain, which keeps its revision in
`alembic_version`. This chain keeps its own in VERSION_TABLE and refuses any database that has `alembic_version`,
whatever its name: it can never stack a second history onto a database another chain owns. (Names are not checked:
someone without the schema repository builds hl_general and hl_general_test with this chain.)
"""
from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, inspect, pool
from sqlalchemy.engine import make_url

VERSION_TABLE = "alembic_version_hl_research"
OTHER_CHAIN_VERSION_TABLE = "alembic_version"

if context.is_offline_mode():
    raise SystemExit("offline (--sql) mode is not supported: the guard needs to look at the database")

# No fallback to an environment variable: an empty -x db_url (an unset shell variable) must not reach the collection
# database.
url = make_url(context.get_x_argument(as_dictionary=True).get("db_url") or "postgresql://")
if not url.database:
    raise SystemExit("pass -x db_url=<URL of an empty database>")

engine = create_engine(url, poolclass=pool.NullPool)
# A connection of its own: the inspection autobegins a transaction, and alembic leaves a migration inside a
# transaction it did not open uncommitted (rolled back on close, without an error).
with engine.connect() as probe:
    if inspect(probe).has_table(OTHER_CHAIN_VERSION_TABLE):
        raise SystemExit(f"refusing to migrate {url.database!r}: it has {OTHER_CHAIN_VERSION_TABLE}, so another "
                         f"Alembic chain manages it; use an empty database")
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=None, version_table=VERSION_TABLE)
    with context.begin_transaction():
        context.run_migrations()
