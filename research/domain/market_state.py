from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import overload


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


class BarHistory(Sequence[Bar]):
    """The first ``length`` of ``bars``, read-only and without copying them, so a step costs the same however long the run."""

    def __init__(self, bars: list[Bar], length: int) -> None:
        self._bars = bars
        self._length = length

    def __len__(self) -> int:
        return self._length

    @overload
    def __getitem__(self, index: int) -> Bar: ...
    @overload
    def __getitem__(self, index: slice) -> tuple[Bar, ...]: ...
    def __getitem__(self, index: int | slice) -> Bar | tuple[Bar, ...]:
        found = range(self._length)[index]
        return self._bars[found] if isinstance(found, int) else tuple(self._bars[i] for i in found)


@dataclass(frozen=True)
class AssetState:
    """Everything an Idea needs to decide, immediately after a bar has closed."""

    bar_history: Sequence[Bar]  # chronological, most recent last -- INCLUDES the bar that just closed
    position_qty: float  # signed: + long, - short
    position_avg_px: float | None
    cum_funding_usd: float
