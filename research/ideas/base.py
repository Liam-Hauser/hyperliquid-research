from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

from research.domain.market_state import AssetState


class Intent(ABC):
    """Marker base for a closed family: TargetInventory, Quote."""


@dataclass(frozen=True)
class TargetInventory(Intent):
    """Signal-style ideas: 'be long/short this much.'"""

    qty: float


@dataclass(frozen=True)
class Quote(Intent):
    """Market-making ideas: rest these two orders for one bar."""

    bid_px: float
    bid_sz: float
    ask_px: float
    ask_sz: float


class Idea(ABC):
    intent_type: ClassVar[type[Intent]]  # which Intent subclass on_bar() returns

    @abstractmethod
    def on_bar(self, state: AssetState, config: Any) -> Intent | None:
        """Called once per (asset, bar). Pure function of state and config."""
