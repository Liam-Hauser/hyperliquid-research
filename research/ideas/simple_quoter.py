from __future__ import annotations

from research.config import SimpleQuoterConfig
from research.domain.market_state import AssetState
from research.ideas.base import Idea, Quote

HOURS_PER_YEAR = 24 * 365
FUNDING_INTERVAL_HOURS = 1.0  # Hyperliquid funding is hourly on every venue checked


def annualize(rate: float | None) -> float | None:
    if rate is None:
        return None
    return rate * (HOURS_PER_YEAR / FUNDING_INTERVAL_HOURS) * 100


class SimpleQuoterIdea(Idea):
    intent_type = Quote

    def on_bar(self, state: AssetState, config: SimpleQuoterConfig) -> Quote | None:
        mid = state.bar_history[-1].close
        current_funding_ann_pct = annualize(state.bar_history[-1].funding_rate)

        inventory_skew = -config.inventory_skew_bps_per_unit * state.position_qty
        # Positive funding means longs pay shorts -- shorts collect. A quoter that
        # wants to COLLECT funding should bias toward a short position when funding
        # is positive, which means LOWERING center (cheaper ask -> more likely to
        # sell/go short; cheaper bid -> less likely to buy). Hence the leading '-':
        # positive funding_ann_pct * positive funding_skew_bps_per_ann_pct produces
        # a NEGATIVE funding_skew. funding_skew_bps_per_ann_pct is meant to be a
        # positive sensitivity magnitude; the collection-direction sign is built
        # into this formula, not left for a CLI user to get right by guessing.
        funding_skew = (
            0.0 if current_funding_ann_pct is None
            else -config.funding_skew_weight * config.funding_skew_bps_per_ann_pct * current_funding_ann_pct
        )
        center = mid * (1 + (inventory_skew + funding_skew) / 10_000)
        bid_px = center * (1 - config.half_spread_bps / 10_000)
        ask_px = center * (1 + config.half_spread_bps / 10_000)

        bid_sz = max(0.0, min(config.quote_size, config.max_inventory - state.position_qty))
        ask_sz = max(0.0, min(config.quote_size, state.position_qty + config.max_inventory))

        if bid_sz == 0.0 and ask_sz == 0.0:
            return None
        return Quote(bid_px, bid_sz, ask_px, ask_sz)
