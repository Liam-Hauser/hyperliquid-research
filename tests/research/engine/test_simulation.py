import pytest

from research.domain.market_state import Bar
from research.engine.execution_models import TouchFillExecutionModel
from research.engine.ledger import PortfolioLedger
from research.engine.simulation import SimulationEngine
from research.ideas.base import Idea, Quote, TargetInventory


def _bar(t_ms, close, low=None, high=None, funding_rate=None):
    return Bar(dex="para", ticker="BIRD", t_ms=t_ms, open=close,
               high=high if high is not None else close,
               low=low if low is not None else close,
               close=close, volume=1.0, funding_rate=funding_rate)


class AlwaysWideQuoter(Idea):
    """Quotes 1% below/above the last close -- never fills, so we can test
    the one-bar-rest/no-look-ahead property without fill noise."""

    intent_type = Quote

    def on_bar(self, state, config):
        mid = state.bar_history[-1].close
        return Quote(bid_px=mid * 0.99, bid_sz=1.0, ask_px=mid * 1.01, ask_sz=1.0)


class RecordingQuoter(Idea):
    """Records exactly what bar_history it was given each call, so the test
    can assert the one-bar-lag: decision at bar_k sees history through
    bar_k, and only rests through bar_{k+1}."""

    intent_type = Quote

    def __init__(self):
        self.seen_closes: list[tuple] = []

    def on_bar(self, state, config):
        self.seen_closes.append(tuple(b.close for b in state.bar_history))
        return None


def test_engine_rejects_mismatched_idea_and_execution_model():
    bars = {"para:BIRD": [_bar(1000, 100.0)]}
    idea = AlwaysWideQuoter()

    class FakeTargetInventoryExecutionModel:
        SUPPORTED_INTENT = TargetInventory

        def accepts(self, intent_type):
            return intent_type is TargetInventory

        def fill(self, intent, bar):
            return []

    with pytest.raises(ValueError):
        SimulationEngine(bars, idea, FakeTargetInventoryExecutionModel(), PortfolioLedger(), config=None)


def test_decision_sees_history_through_current_bar_not_future():
    bars = {"para:BIRD": [_bar(1000, 100.0), _bar(2000, 101.0), _bar(3000, 102.0)]}
    idea = RecordingQuoter()
    engine = SimulationEngine(bars, idea, TouchFillExecutionModel(fee_bps=0.0),
                               PortfolioLedger(), config=None)
    engine.run()
    assert idea.seen_closes == [(100.0,), (100.0, 101.0), (100.0, 101.0, 102.0)]


def test_intent_rests_exactly_one_bar_before_filling():
    # Idea quotes tight enough to fill on the very next bar's touch.
    class TightQuoter(Idea):
        intent_type = Quote

        def on_bar(self, state, config):
            mid = state.bar_history[-1].close
            return Quote(bid_px=mid, bid_sz=1.0, ask_px=mid * 1.5, ask_sz=1.0)

    bars = {"para:BIRD": [
        _bar(1000, close=100.0),                     # decided from: nothing before -> quotes bid=100
        _bar(2000, close=100.0, low=99.0),            # bar_1's resting quote (bid=100) fills here (low<=100)
        _bar(3000, close=100.0, low=100.5),           # low stays ABOVE 100 -- the new bid=100 quote must NOT refill here
    ]}
    ledger = PortfolioLedger()
    engine = SimulationEngine(bars, TightQuoter(), TouchFillExecutionModel(fee_bps=0.0),
                               ledger, config=None)
    engine.run()
    snap = ledger.snapshot("para:BIRD")
    assert len(snap.fills) == 1
    assert snap.fills[0].t_ms == 2000  # filled on bar_2, not bar_1 itself


def test_funding_accrues_on_position_carried_into_a_bar_with_a_nonzero_rate():
    # Idea quotes tight enough to fill (bid) on the very next bar's touch,
    # opening a long position, then stays out of the way -- the bid no
    # longer touches and the ask never does -- so the position is carried
    # unchanged into a later bar that prints a nonzero funding_rate.
    class TightQuoter(Idea):
        intent_type = Quote

        def on_bar(self, state, config):
            mid = state.bar_history[-1].close
            return Quote(bid_px=mid, bid_sz=1.0, ask_px=mid * 1.5, ask_sz=1.0)

    bars = {"para:BIRD": [
        _bar(1000, close=100.0),                                  # decided from nothing -> quotes bid=100
        _bar(2000, close=100.0, low=99.0),                         # bar_1's resting bid=100 fills here -> long 1.0 @ 100
        _bar(3000, close=100.0, low=100.5, funding_rate=0.001),    # position carried in; funding accrues on it here
    ]}
    ledger = PortfolioLedger()
    engine = SimulationEngine(bars, TightQuoter(), TouchFillExecutionModel(fee_bps=0.0),
                               ledger, config=None)
    engine.run()

    snap = ledger.snapshot("para:BIRD")
    assert len(snap.fills) == 1  # only bar_2's fill -- bar_3's low stays above the bid, and the ask never touches
    position_qty, _, cum_funding_usd = ledger.position_snapshot("para:BIRD")
    assert position_qty > 0  # long
    # Long position + positive funding_rate -> pays funding -> negative
    # cum_funding_usd, per PortfolioLedger's documented sign convention.
    assert cum_funding_usd != 0
    assert cum_funding_usd < 0


class MultiAssetRecordingQuoter(Idea):
    """Tags each recording by ticker (read off AssetState.bar_history,
    which carries it) so ONE shared instance can be used safely across
    multiple assets in a single engine run. This only works because it
    keys its own memory by the asset identity it can see -- it is NOT a
    demonstration that sharing state across assets is safe in general.
    A genuinely stateful idea (an EMA, a counter with no per-asset key)
    sharing one instance across SimulationEngine's tracked_assets WOULD
    leak state between them; see SimulationEngine's docstring."""

    intent_type = Quote

    def __init__(self):
        self.seen_closes_by_ticker: dict[str, list[tuple]] = {}

    def on_bar(self, state, config):
        ticker = state.bar_history[-1].ticker
        closes = tuple(b.close for b in state.bar_history)
        self.seen_closes_by_ticker.setdefault(ticker, []).append(closes)
        return None


def test_multi_asset_engine_gap_in_one_asset_does_not_affect_others():
    bars = {
        "para:X": [
            Bar(dex="para", ticker="X", t_ms=1000, open=100.0, high=100.0,
                low=100.0, close=100.0, volume=1.0, funding_rate=None),
            Bar(dex="para", ticker="X", t_ms=3000, open=102.0, high=102.0,
                low=102.0, close=102.0, volume=1.0, funding_rate=None),
        ],  # gap at t=2000
        "para:Y": [
            Bar(dex="para", ticker="Y", t_ms=1000, open=50.0, high=50.0,
                low=50.0, close=50.0, volume=1.0, funding_rate=None),
            Bar(dex="para", ticker="Y", t_ms=2000, open=51.0, high=51.0,
                low=51.0, close=51.0, volume=1.0, funding_rate=None),
            Bar(dex="para", ticker="Y", t_ms=3000, open=52.0, high=52.0,
                low=52.0, close=52.0, volume=1.0, funding_rate=None),
        ],
    }
    idea = MultiAssetRecordingQuoter()
    engine = SimulationEngine(bars, idea, TouchFillExecutionModel(fee_bps=0.0),
                               PortfolioLedger(), config=None)
    engine.run()
    # X's gap at t=2000 means X only ever sees 2 decisions, not 3 -- and Y's
    # own sequence is completely unaffected by X's gap.
    assert idea.seen_closes_by_ticker["X"] == [(100.0,), (100.0, 102.0)]
    assert idea.seen_closes_by_ticker["Y"] == [(50.0,), (50.0, 51.0), (50.0, 51.0, 52.0)]


def test_steps_yield_what_the_ledger_records_and_go_only_as_far_as_the_caller():
    """By hand: buy 1 at 100 on bar 2, funding of 0.001 x 101 paid on bar 3, marked at the closes 98 and 101."""
    class BidAtClose(Idea):
        intent_type = Quote

        def on_bar(self, state, config):
            return Quote(bid_px=state.bar_history[0].close, bid_sz=1.0, ask_px=1000.0, ask_sz=1.0)

    bars = {"para:BIRD": [_bar(1000, 100.0), _bar(2000, 98.0), _bar(3000, 101.0, funding_rate=0.001)]}
    ledger = PortfolioLedger()
    steps = SimulationEngine(bars, BidAtClose(), TouchFillExecutionModel(fee_bps=0.0), ledger, config=None).steps()

    first, second = next(steps), next(steps)
    assert (first.t_ms, first.asset, first.position_qty, first.fills, first.equity_usd) == (1000, "para:BIRD", 0.0, (), 0.0)
    assert (second.t_ms, second.position_qty, second.equity_usd) == (2000, 1.0, -2.0)
    assert [(f.price, f.qty, f.t_ms) for f in second.fills] == [(100.0, 1.0, 2000)]
    assert ledger.snapshot("para:BIRD").equity_curve == [(1000, 0.0), (2000, -2.0)]      # bar 3 is not simulated yet

    (third,) = steps
    assert third.fills == () and third.equity_usd == pytest.approx(1.0 - 0.101)


def test_a_bar_that_touches_both_quotes_fills_both():
    """By hand: buy at 99 and sell at 101 within bar 2, so flat again with 2 earned."""
    class Straddle(Idea):
        intent_type = Quote

        def on_bar(self, state, config):
            return Quote(bid_px=99.0, bid_sz=1.0, ask_px=101.0, ask_sz=1.0)

    bars = {"para:BIRD": [_bar(1000, 100.0), _bar(2000, 100.0, low=98.0, high=102.0)]}
    engine = SimulationEngine(bars, Straddle(), TouchFillExecutionModel(fee_bps=0.0), PortfolioLedger(), config=None)
    *_, last = engine.steps()
    assert [fill.price for fill in last.fills] == [99.0, 101.0]      # in the fill model's order
    assert (last.position_qty, last.equity_usd) == (0.0, 2.0)
