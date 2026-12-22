from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar

from research.domain.market_state import Bar, Side
from research.ideas.base import Intent, Quote


@dataclass(frozen=True)
class Fill:
    side: Side  # Side.LONG (bought) or Side.SHORT (sold)
    price: float
    qty: float
    fee_usd: float
    t_ms: int


class ExecutionModel[IntentT: Intent](ABC):
    SUPPORTED_INTENT: ClassVar[type[Intent]]  # which Intent subclass this model knows how to fill

    def accepts(self, intent_type: type[Intent]) -> bool:
        return intent_type is self.SUPPORTED_INTENT

    @abstractmethod
    def fill(self, intent: IntentT, bar: Bar) -> list[Fill]: ...


class TouchFillExecutionModel(ExecutionModel[Quote]):
    """Bar-resolution fill approximation: a resting Quote fills if the bar's
    high/low touches its price, at full size, with no queue priority. Not a
    queue-accurate simulation -- can't distinguish "touched once" from
    "touched and bounced ten times." Bid is always processed before ask,
    a documented convention (not a claim about intra-bar reality) that
    matters when both sides fill in the same bar, since the two orderings
    produce different realized P&L and cost basis.
    """

    SUPPORTED_INTENT = Quote

    def __init__(self, fee_bps: float):
        self.fee_bps = fee_bps

    def _fee(self, price: float, qty: float) -> float:
        return self.fee_bps * price * qty / 10_000

    def fill(self, intent: Quote, bar: Bar) -> list[Fill]:
        fills: list[Fill] = []
        if intent.bid_sz > 0 and bar.low <= intent.bid_px:
            fills.append(Fill(Side.LONG, intent.bid_px, intent.bid_sz,
                               self._fee(intent.bid_px, intent.bid_sz), bar.t_ms))
        if intent.ask_sz > 0 and bar.high >= intent.ask_px:
            fills.append(Fill(Side.SHORT, intent.ask_px, intent.ask_sz,
                               self._fee(intent.ask_px, intent.ask_sz), bar.t_ms))
        return fills
