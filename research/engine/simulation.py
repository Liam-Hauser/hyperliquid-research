from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass

from research.domain.market_state import AssetState, Bar, BarHistory
from research.engine.execution_models import ExecutionModel, Fill
from research.engine.ledger import PortfolioLedger
from research.ideas.base import Idea, Intent


@dataclass(frozen=True)
class Step:
    """One asset after one bar."""
    t_ms: int
    asset: str
    position_qty: float
    fills: tuple[Fill, ...]     # this bar's
    equity_usd: float           # marked at the bar's close


class SimulationEngine:
    """One generic chronological loop across every tracked asset. `bars` is
    dex:ticker -> chronological list[Bar] (gaps allowed -- a missing bar
    for one asset at a given t_ms just means that asset is skipped that
    tick; its resting intent carries over unfilled to its own next bar).

    The SAME `idea` instance is called once per asset per tick -- this is
    only safe if `idea` is stateless across assets (a pure function of the
    `AssetState` it's given each call, per Idea's own contract), which
    `SimpleQuoterIdea` is. A future idea that keeps mutable per-call state
    without keying it by asset (an EMA, a counter) would silently leak
    that state between different assets in the same `bars` dict if reused
    this way -- Phase 1's own CLI (research/cli.py) only ever constructs
    this with a single-entry `bars` dict, so this risk doesn't materialize
    in practice yet, but it's a real constraint on any future multi-ticker
    single-engine usage, not just a theoretical one."""

    def __init__(self, bars: dict[str, list[Bar]], idea: Idea,
                 execution_model: ExecutionModel, ledger: PortfolioLedger, config) -> None:
        if not execution_model.accepts(idea.intent_type):
            raise ValueError(
                f"{execution_model.__class__.__name__} does not accept "
                f"{idea.intent_type.__name__} intents from {idea.__class__.__name__}"
            )
        self.bars = bars
        self.idea = idea
        self.execution_model = execution_model
        self.ledger = ledger
        self.config = config
        self.resting: dict[str, list[Intent]] = {asset: [] for asset in bars}

    def run(self) -> None:
        """Simulate every bar; the results are in the ledger."""
        deque(self.steps(), maxlen=0)

    def steps(self) -> Iterator[Step]:
        """Simulate bar by bar, only as far as the caller iterates; the ledger is up to date at every step.
        Once per engine: a second call replays the bars on the same ledger."""
        index_by_asset = {
            asset: {bar.t_ms: i for i, bar in enumerate(asset_bars)}
            for asset, asset_bars in self.bars.items()
        }
        all_t_ms = sorted({bar.t_ms for asset_bars in self.bars.values() for bar in asset_bars})

        for t_ms in all_t_ms:
            for asset, asset_bars in self.bars.items():
                idx = index_by_asset[asset].get(t_ms)
                if idx is None:
                    continue  # this asset has no bar at this t_ms -- skip it this tick entirely
                bar = asset_bars[idx]

                self.ledger.accrue_funding(asset, bar)

                fills = [fill for resting in self.resting[asset] for fill in self.execution_model.fill(resting, bar)]
                self.ledger.apply(asset, fills)  # applied in fill()'s returned order

                history = BarHistory(asset_bars, idx + 1)  # through and including bar_k -- now fully realized
                position_qty, position_avg_px, cum_funding_usd = self.ledger.position_snapshot(asset)
                state = AssetState(bar_history=history, position_qty=position_qty,
                                    position_avg_px=position_avg_px, cum_funding_usd=cum_funding_usd)
                intent = self.idea.on_bar(state, self.config)  # rests through bar_{k+1}, not yet realized
                self.resting[asset] = [intent] if intent else []

                equity_usd = self.ledger.record_equity(asset, t_ms, bar.close)
                yield Step(t_ms, asset, position_qty, tuple(fills), equity_usd)
