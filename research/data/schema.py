"""New tables (FundingRateHistory, Candle) plus a read/write ORM model for
`assets`, a table this package does NOT own or migrate -- it is created
and managed by the reference database's own, separate Alembic chain
(market_making_hyperliquid's). `Asset` exists here so `research/` code can
query, join, and write through it via the ORM (ensure_asset, and future
multi-leg ideas that will need to look up multiple assets' metadata at
once) -- it is a mapping onto an existing table, not a migration target.
See docs/superpowers/specs/2026-09-10-research-platform-design.md §10.1,
and alembic_research/env.py's include_object filter (an ALLOWLIST of the
two tables this chain owns), which is what actually keeps this chain from
ever creating/altering/dropping `assets`, its `asset_type` enum type, or
any other table in the shared reference database, during autogenerate --
and the fact that no migration file in this chain writes an `op.` call
naming `assets` as anything but an FK referent, which is what protects it
at upgrade time (include_object has no effect there)."""

from __future__ import annotations

from sqlalchemy import BigInteger, Boolean, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Asset(Base):
    """Maps onto the reference database's existing `assets` table --
    column-for-column verified live against REFERENCE_DATABASE_URL
    (2026-09-10/11), not assumed from spec prose (which got this wrong
    twice before, per the design spec's own §10.1 history)."""

    __tablename__ = "assets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False)
    asset_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sz_decimals: Mapped[int] = mapped_column(Integer, nullable=False)
    max_leverage: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_delisted: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    # MUST be postgresql.ENUM, not the generic sqlalchemy.Enum -- create_type=False
    # is a real, DDL-suppressing guardrail only on the dialect-specific type.
    # This migration chain never owns or creates the asset_type enum type --
    # it must already exist wherever this runs (the real reference DB has it
    # via its own chain; research_test gets it from
    # scripts/bootstrap_research_test_assets.py).
    asset_type: Mapped[str] = mapped_column(
        ENUM("perpetual", "spot", "hip3", "hip4", name="asset_type", create_type=False),
        nullable=False,
    )
    synced_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    only_isolated: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    full_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=True)
    first_seen_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    delisted_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        UniqueConstraint("asset_index", name="uq_assets_asset_index"),
        UniqueConstraint("asset_type", "name", name="uq_assets_asset_type_name"),
    )


class FundingRateHistory(Base):
    __tablename__ = "funding_rate_history"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # deferrable=True + an explicit name must match the live migration's FK
    # constraint exactly (Task 4) -- otherwise Alembic's connection-vs-metadata
    # comparison disagrees on every future autogenerate and proposes a
    # spurious drop/recreate of a constraint that hasn't actually changed.
    # deferrable=True itself is a convention-matching choice, not a
    # behavior-changing one: it matches the convention already used by every
    # other FK to assets.id in the reference database (verified live across
    # 14+ existing tables during this plan's design), and without an explicit
    # initially="DEFERRED" it behaves identically to a non-deferrable
    # constraint unless a caller issues SET CONSTRAINTS ... DEFERRED.
    coin_id: Mapped[int] = mapped_column(
        ForeignKey("assets.id", name="funding_rate_history_coin_id_fkey", deferrable=True),
        nullable=False,
    )
    server_time: Mapped[int] = mapped_column(BigInteger, nullable=False)  # epoch ms
    funding_rate: Mapped[float] = mapped_column(Float, nullable=False)

    __table_args__ = (UniqueConstraint("coin_id", "server_time"),)


class Candle(Base):
    __tablename__ = "candles"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # See the matching coin_id comment on FundingRateHistory above:
    # deferrable=True here matches the convention used by every other FK to
    # assets.id in the reference database, and is not behavior-changing on
    # its own without an explicit initially="DEFERRED" or a caller issuing
    # SET CONSTRAINTS ... DEFERRED.
    coin_id: Mapped[int] = mapped_column(
        ForeignKey("assets.id", name="candles_coin_id_fkey", deferrable=True),
        nullable=False,
    )
    server_time: Mapped[int] = mapped_column(BigInteger, nullable=False)  # bar OPEN time, epoch ms (close = open + interval)
    interval: Mapped[str] = mapped_column(String(8), nullable=False)  # "1h" for Phase 1
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    volume: Mapped[float] = mapped_column(Float, nullable=False)

    __table_args__ = (UniqueConstraint("coin_id", "interval", "server_time"),)
