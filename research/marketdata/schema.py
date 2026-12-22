"""Read/write ORM mappings onto the market-data database's tables. The ORM never
creates or migrates them: alembic_marketdata/ builds them in an empty database
(see .env.example), tested equal to the owner's private schema repository
(market_making_hyperliquid), whose chain migrates `hl_general` / `hl_general_test`.
Same precedent as `Asset` in research/data/schema.py, but on its OWN declarative base (`MarketDataBase`): research.data.schema.Base's
metadata must never see these tables, because tests/research/conftest.py
deletes every row of every table on that Base and alembic_research
autogenerates against it.

Columns, PKs and nullability mirror the sibling models in
market_making_hyperliquid/python_src/database/models/ column-for-column;
tests/research/marketdata/test_schema_matches_db.py reflects the live test
database to catch drift. Enum columns map onto the existing native Postgres
types with create_type=False (the ORM never creates types) and plain
string values.

Prices/sizes are fixed-point integers; see research.marketdata.units.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Identity,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.engine import Connection as SqlConnection
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# The schema revision this code is written for, under each of the two chains that can have built a database: the table
# where the chain keeps its revision -> that revision. A schema change updates both.
SCHEMA_REVISIONS = {
    "alembic_version": "cebb650c0520",                          # market_making_hyperliquid's chain (the owner's databases)
    "alembic_version_hl_research": "market_data_baseline",      # alembic_marketdata/
}


def schema_problem(conn: SqlConnection) -> str | None:
    """Why this database is not at the revision this code expects; None if it is. Read-only."""
    tables = set(inspect(conn).get_table_names())
    for table, expected in SCHEMA_REVISIONS.items():
        if table in tables:
            found = sorted(conn.execute(text(f"SELECT version_num FROM {table}")).scalars())
            return None if found == [expected] else (
                f"its schema is at revision {', '.join(found) or 'none'}, this code expects {expected}")
    return "it has no schema revision, so neither known Alembic chain built it"


class MarketDataBase(DeclarativeBase):
    pass


def _enum(name: str, *values: str) -> ENUM:
    return ENUM(*values, name=name, create_type=False)


side_type = _enum("side_type", "B", "A")
run_kind = _enum("run_kind", "collector", "trader")
bot_end_reason = _enum("bot_end_reason", "error", "shutdown", "outage")
connection_end_reason = _enum("connection_end_reason", "close", "error", "timeout", "shutdown")
connection_end_initiator = _enum("connection_end_initiator", "us", "exchange", "network")
subscription_channel = _enum(
    "subscription_channel",
    "l2Book",
    "trades",
    "bbo",
    "orderUpdates",
    "userFills",
    "userEvents",
    "userFundings",
    "userNonFundingLedgerUpdates",
    "activeAssetCtx",
)
run_asset_activity_type = _enum("run_asset_activity_type", "quoting", "collecting")
asset_type = _enum("asset_type", "perpetual", "spot", "hip3", "hip4")


def _fk(target: str) -> ForeignKey:
    return ForeignKey(target, deferrable=True, initially="IMMEDIATE")


class Asset(MarketDataBase):
    __tablename__ = "assets"

    id: Mapped[int] = mapped_column(Integer, Identity(always=False), primary_key=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False)
    asset_type: Mapped[str] = mapped_column(asset_type, nullable=False)
    asset_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sz_decimals: Mapped[int] = mapped_column(Integer, nullable=False)
    max_leverage: Mapped[int | None] = mapped_column(Integer, nullable=True)
    only_isolated: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, server_default=text("false")
    )
    full_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, server_default=text("true")
    )
    is_delisted: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, server_default=text("false")
    )
    first_seen_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    delisted_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    synced_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        Index("uq_assets_asset_index", "asset_index", unique=True),
        Index("uq_assets_asset_type_name", "asset_type", "name", unique=True),
    )


class Run(MarketDataBase):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, Identity(always=False), primary_key=True)
    kind: Mapped[str] = mapped_column(run_kind, nullable=False)
    init_time: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ended_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    end_reason: Mapped[str | None] = mapped_column(bot_end_reason, nullable=True)
    git_hash: Mapped[str | None] = mapped_column(String(40), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(256), nullable=True)


class RunAssetActivity(MarketDataBase):
    __tablename__ = "run_asset_activity"

    id: Mapped[int] = mapped_column(Integer, Identity(always=False), primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, _fk("runs.id"), nullable=False)
    coin_id: Mapped[int] = mapped_column(Integer, _fk("assets.id"), nullable=False)
    activity: Mapped[str] = mapped_column(run_asset_activity_type, nullable=False)
    started_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ended_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        Index("ix_run_asset_activity_run_id_coin_id", "run_id", "coin_id"),
        Index(
            "uq_run_asset_activity_open_interval",
            "run_id",
            "coin_id",
            "activity",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
    )


class Connection(MarketDataBase):
    __tablename__ = "connections"

    id: Mapped[int] = mapped_column(Integer, Identity(always=False), primary_key=True)
    run_id: Mapped[int | None] = mapped_column(Integer, _fk("runs.id"), nullable=True)
    init_time: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ended_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    end_reason: Mapped[str | None] = mapped_column(connection_end_reason, nullable=True)
    ended_by: Mapped[str | None] = mapped_column(connection_end_initiator, nullable=True)
    end_detail: Mapped[str | None] = mapped_column(String(128), nullable=True)
    num_trades: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, server_default=text("0")
    )
    num_packets: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, server_default=text("0")
    )

    __table_args__ = (Index("ix_connections_init_time", "init_time"),)


class ConnectionSubscription(MarketDataBase):
    __tablename__ = "connection_subscriptions"

    id: Mapped[int] = mapped_column(Integer, Identity(always=False), primary_key=True)
    connection_id: Mapped[int] = mapped_column(Integer, _fk("connections.id"), nullable=False)
    coin_id: Mapped[int | None] = mapped_column(Integer, _fk("assets.id"), nullable=True)
    channel: Mapped[str] = mapped_column(subscription_channel, nullable=False)
    subscribed_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    unsubscribed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        Index("ix_connection_subscriptions_connection_id", "connection_id"),
        Index("ix_connection_subscriptions_coin_id", "coin_id"),
    )


class Bbo(MarketDataBase):
    """Hypertable: best bid/offer top-of-book updates. px/sz are fixed-point."""

    __tablename__ = "bbo"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    server_time: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    coin_id: Mapped[int] = mapped_column(Integer, _fk("assets.id"), nullable=False)
    connection_id: Mapped[int | None] = mapped_column(
        Integer, _fk("connections.id"), nullable=True
    )
    local_recv_time: Mapped[int] = mapped_column(BigInteger, nullable=False)
    bid_px: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    bid_sz: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    bid_n: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ask_px: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ask_sz: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ask_n: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (Index("ix_bbo_coin_id_server_time", "coin_id", "server_time"),)


class Trade(MarketDataBase):
    """Hypertable: public trade prints. px/sz/*_at_recv are fixed-point."""

    __tablename__ = "trades"

    coin_id: Mapped[int] = mapped_column(Integer, _fk("assets.id"), nullable=False)
    connection_id: Mapped[int | None] = mapped_column(
        Integer, _fk("connections.id"), nullable=True
    )
    tid: Mapped[int] = mapped_column(BigInteger, nullable=False)
    server_time: Mapped[int] = mapped_column(BigInteger, nullable=False)
    local_recv_time: Mapped[int] = mapped_column(BigInteger, nullable=False)
    side: Mapped[str] = mapped_column(side_type, nullable=False)
    px: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sz: Mapped[int] = mapped_column(BigInteger, nullable=False)
    hash: Mapped[str | None] = mapped_column(String(66), nullable=True)
    buyer: Mapped[str | None] = mapped_column(String(42), nullable=True)
    seller: Mapped[str | None] = mapped_column(String(42), nullable=True)
    mid_at_recv: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    best_bid_at_recv: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    best_ask_at_recv: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("server_time", "coin_id", "tid"),
        Index("ix_trades_coin_id_server_time", "coin_id", "server_time"),
    )


class AssetCtx(MarketDataBase):
    """Hypertable: per-asset oracle/mark/funding context samples (activeAssetCtx). px/open_interest are
    1e-8 fixed-point, premium/funding 1e-12; no exchange time on the stream, so local_recv_time partitions."""

    __tablename__ = "asset_ctx"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    local_recv_time: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    coin_id: Mapped[int] = mapped_column(Integer, _fk("assets.id"), nullable=False)
    connection_id: Mapped[int | None] = mapped_column(
        Integer, _fk("connections.id"), nullable=True
    )
    oracle_px: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mark_px: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mid_px: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    impact_bid_px: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    impact_ask_px: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    premium: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    funding: Mapped[int] = mapped_column(BigInteger, nullable=False)
    open_interest: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_asset_ctx_coin_id_local_recv_time", "coin_id", "local_recv_time"),
        Index(
            "uq_asset_ctx_coin_id_connection_id_local_recv_time",
            "coin_id",
            "connection_id",
            "local_recv_time",
            unique=True,
        ),
    )


class FundingRate(MarketDataBase):
    """Realised hourly funding rate per asset (fundingHistory). funding_rate/premium are 1e-12 fixed-point."""

    __tablename__ = "funding_rate"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    coin_id: Mapped[int] = mapped_column(Integer, _fk("assets.id"), nullable=False)
    server_time: Mapped[int] = mapped_column(BigInteger, nullable=False)
    funding_rate: Mapped[int] = mapped_column(BigInteger, nullable=False)
    premium: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("uq_funding_rate_coin_id_server_time", "coin_id", "server_time", unique=True),
    )
