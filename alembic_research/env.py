"""Scoped to research's own tables (FundingRateHistory, Candle) plus one
narrow exception: a foreign-key constraint pointing FROM those tables AT
`assets.id`. This chain still never creates, alters, or drops `assets`,
any OTHER table in the shared reference database, or the `asset_type`
enum type -- all owned elsewhere. `include_object` below enforces this as
an ALLOWLIST (name the two tables this chain owns; exclude everything
else) rather than a denylist naming only `assets` -- a denylist would
leave every other table in a shared reference database unprotected from
an accidentally-unscoped `revision --autogenerate` run. Note this filter
only governs autogenerate's proposals; at `upgrade`/`downgrade` time, the
only thing that runs is the `op.` calls actually written into checked-in
migration files -- the real invariant is that no migration in this chain
ever writes an `op.` call naming anything but funding_rate_history/candles
as a create/alter/drop target."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool

from research.data.schema import Base

load_dotenv()

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# This chain's own tables -- everything else (assets, any other table in
# whatever database this points at) is invisible to autogenerate.
# Add any new table this chain owns to this set -- omitting it means
# autogenerate silently produces an EMPTY migration for that table
# instead of erroring, not an obvious failure.
OWNED_TABLES = {"funding_rate_history", "candles"}

# The reference database already has its own `alembic_version` table,
# owned by a different (market_making_hyperliquid's) Alembic chain -- this
# chain must never share that name, or it would read/write a foreign
# chain's revision bookkeeping.
VERSION_TABLE = "alembic_research_version"


def include_object(obj, name, type_, reflected, compare_to):
    if type_ == "table":
        return name in OWNED_TABLES
    return True


def get_url() -> str:
    # -x db_url=... overrides REFERENCE_DATABASE_URL -- this is how test-DB
    # setup targets research_test instead of silently migrating the shared
    # reference database.
    x_args = context.get_x_argument(as_dictionary=True)
    return x_args.get("db_url") or os.environ["REFERENCE_DATABASE_URL"]


def run_migrations_offline() -> None:
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        include_object=include_object,
        version_table=VERSION_TABLE,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = get_url()
    connectable = engine_from_config(configuration, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_object=include_object,
            version_table=VERSION_TABLE,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
