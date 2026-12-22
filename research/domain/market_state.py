from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Side(StrEnum):
    LONG = "long"
    SHORT = "short"


@dataclass(frozen=True)
class Bar:
    dex: str
    ticker: str
    t_ms: int  # bar close time, epoch ms
    open: float
    high: float
    low: float
    close: float
    volume: float
    funding_rate: float | None  # this period's printed rate, if any


@dataclass(frozen=True)
class AssetState:
    """Everything an Idea needs to decide, immediately after a bar has closed."""

    bar_history: tuple[Bar, ...]  # chronological, most recent last -- INCLUDES the bar that just closed
    position_qty: float  # signed: + long, - short
    position_avg_px: float | None
    cum_funding_usd: float
