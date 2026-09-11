"""New tables only -- `assets` is reused as-is from the reference database's
existing schema (no model needed here for a table this package doesn't
migrate). See docs/superpowers/specs/2026-09-10-research-platform-design.md
§10.3."""

from __future__ import annotations

from sqlalchemy import BigInteger, Float, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class FundingRateHistory(Base):
    __tablename__ = "funding_rate_history"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    coin_id: Mapped[int] = mapped_column(ForeignKey("assets.id"), nullable=False)
    server_time: Mapped[int] = mapped_column(BigInteger, nullable=False)  # epoch ms
    funding_rate: Mapped[float] = mapped_column(Float, nullable=False)

    __table_args__ = (UniqueConstraint("coin_id", "server_time"),)


class Candle(Base):
    __tablename__ = "candles"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    coin_id: Mapped[int] = mapped_column(ForeignKey("assets.id"), nullable=False)
    server_time: Mapped[int] = mapped_column(BigInteger, nullable=False)  # bar close, epoch ms
    interval: Mapped[str] = mapped_column(String(8), nullable=False)  # "1h" for Phase 1
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    volume: Mapped[float] = mapped_column(Float, nullable=False)

    __table_args__ = (UniqueConstraint("coin_id", "interval", "server_time"),)
