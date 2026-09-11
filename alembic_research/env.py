"""Scoped ONLY to research's own new tables (FundingRateHistory, Candle) --
must never autogenerate against the reference database's full existing
schema, which is owned by market_making_hyperliquid's own Alembic chain."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool, MetaData, Table, Column, Integer, String

from research.data.schema import Base

load_dotenv()

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Create a target metadata that includes a minimal assets table to satisfy FK resolution
target_metadata = MetaData()
# Copy all tables from research schema's Base
for table in Base.metadata.tables.values():
    table.to_metadata(target_metadata)

# Add minimal assets table for FK resolution (won't be migrated)
if "assets" not in target_metadata.tables:
    Table(
        "assets",
        target_metadata,
        Column("id", Integer, primary_key=True),
        Column("coin", String(20), nullable=False, unique=True),
    )


def include_object(obj, name, type_, reflected, compare_to):
    """Filter for autogenerate: include only research tables (exclude assets stub and its FKs)."""
    # Exclude the assets stub table from migration (it's only for FK resolution)
    if type_ == "table" and name == "assets":
        return False
    # Exclude foreign key constraints that reference external tables (like assets).
    # The FK to assets.id is intentionally omitted from this migration chain's DDL.
    # Assets is owned by a different Alembic chain (the reference database's own),
    # and this chain is deliberately scoped to only funding_rate_history/candles,
    # never assuming anything about tables it doesn't own. Referential integrity for
    # coin_id is enforced at the ORM/application level (research.data.schema's
    # ForeignKey("assets.id")) rather than as a live DB constraint in this chain.
    if type_ == "foreign_key_constraint":
        if hasattr(obj, "elements") and obj.elements:
            for elem in obj.elements:
                if hasattr(elem, "column") and hasattr(elem.column, "table"):
                    if elem.column.table.name == "assets":
                        return False
    return True


def get_url() -> str:
    # -x db_url=... overrides REFERENCE_DATABASE_URL -- this is how the test-DB
    # setup step (Task 12) actually targets research_test instead of silently
    # migrating the shared reference database (two independent review rounds
    # caught this being missing: the -x flag was previously accepted on the
    # command line but never read here, so it did nothing).
    x_args = context.get_x_argument(as_dictionary=True)
    return x_args.get("db_url") or os.environ["REFERENCE_DATABASE_URL"]


def run_migrations_offline() -> None:
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        include_object=include_object,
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
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
