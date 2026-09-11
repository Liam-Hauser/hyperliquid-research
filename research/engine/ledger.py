from __future__ import annotations

from dataclasses import dataclass, field

from research.domain.market_state import Bar, Side
from research.engine.execution_models import Fill


@dataclass(frozen=True)
class LedgerSnapshot:
    cum_realized_pnl_usd: float
    cum_fee_usd: float
    cum_funding_usd: float
    fills: list[Fill]
    equity_curve: list[tuple[int, float]]  # (t_ms, equity) from every record_equity call


@dataclass
class _AssetLedgerState:
    position_qty: float = 0.0
    position_avg_px: float | None = None
    cum_funding_usd: float = 0.0
    cum_realized_pnl_usd: float = 0.0
    cum_fee_usd: float = 0.0
    fills: list[Fill] = field(default_factory=list)
    equity_curve: list[tuple[int, float]] = field(default_factory=list)


class PortfolioLedger:
    """Funding accrual + fill P&L bookkeeping, per asset. No knowledge of
    Idea or ExecutionModel. cum_realized_pnl_usd is always a GROSS,
    fee-exclusive figure -- fees accumulate only in cum_fee_usd, never
    netted into realized P&L, so there is exactly one place fees are
    subtracted (record_equity's net figure). Per SimulationEngine's loop,
    accrue_funding for a bar is called before that bar's fills are applied
    -- so it accrues on the position held through the prior bar -- but is
    valued using that same bar's close (the mark available at the moment
    the funding print lands); this mixing of "prior-bar position" with
    "current-bar mark" is a deliberate, documented choice, not an
    inconsistency."""

    def __init__(self) -> None:
        self._state: dict[str, _AssetLedgerState] = {}

    def _get(self, asset: str) -> _AssetLedgerState:
        return self._state.setdefault(asset, _AssetLedgerState())

    def accrue_funding(self, asset: str, bar: Bar) -> None:
        if bar.funding_rate is None:
            return
        s = self._get(asset)
        # short (negative position_qty) RECEIVES positive funding, long PAYS it.
        s.cum_funding_usd += -bar.funding_rate * s.position_qty * bar.close

    def apply(self, asset: str, fills: list[Fill]) -> None:
        s = self._get(asset)
        for f in fills:
            signed_fill_qty = f.qty if f.side == Side.LONG else -f.qty
            s.cum_fee_usd += f.fee_usd

            if s.position_qty == 0.0:
                # Open from flat: avg_px can't be computed against None.
                s.position_qty = signed_fill_qty
                s.position_avg_px = f.price
            elif (s.position_qty > 0) == (signed_fill_qty > 0):
                # Extends the position (same sign): weighted-average cost, no realized P&L.
                total_cost = s.position_avg_px * abs(s.position_qty) + f.price * abs(signed_fill_qty)
                s.position_qty += signed_fill_qty
                s.position_avg_px = total_cost / abs(s.position_qty)
            else:
                # Reduces or reverses: realize P&L on the closing portion.
                closing_qty = min(abs(signed_fill_qty), abs(s.position_qty))
                if s.position_qty > 0:
                    realized = (f.price - s.position_avg_px) * closing_qty
                else:
                    realized = (s.position_avg_px - f.price) * closing_qty
                s.cum_realized_pnl_usd += realized

                new_qty = s.position_qty + signed_fill_qty
                if abs(signed_fill_qty) > abs(s.position_qty):
                    # Reverse: excess opens a new position in the new direction.
                    s.position_qty = new_qty
                    s.position_avg_px = f.price
                else:
                    s.position_qty = new_qty
                    if s.position_qty == 0.0:
                        s.position_avg_px = None
                    # else: avg_px unchanged, only qty shrinks.

            s.fills.append(f)

    def position_snapshot(self, asset: str) -> tuple[float, float | None, float]:
        s = self._get(asset)
        return s.position_qty, s.position_avg_px, s.cum_funding_usd

    def record_equity(self, asset: str, t_ms: int, mark_price: float) -> None:
        s = self._get(asset)
        unrealized = 0.0 if s.position_qty == 0.0 else (mark_price - s.position_avg_px) * s.position_qty
        equity = s.cum_realized_pnl_usd + s.cum_funding_usd - s.cum_fee_usd + unrealized
        s.equity_curve.append((t_ms, equity))

    def snapshot(self, asset: str) -> LedgerSnapshot:
        s = self._get(asset)
        return LedgerSnapshot(
            cum_realized_pnl_usd=s.cum_realized_pnl_usd,
            cum_fee_usd=s.cum_fee_usd,
            cum_funding_usd=s.cum_funding_usd,
            fills=list(s.fills),
            equity_curve=list(s.equity_curve),
        )
