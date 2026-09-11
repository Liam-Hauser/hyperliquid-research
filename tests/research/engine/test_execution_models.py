from research.domain.market_state import Bar, Side
from research.ideas.base import Quote
from research.engine.execution_models import Fill, TouchFillExecutionModel


def _bar(low, high, close=None):
    return Bar(dex="para", ticker="BIRD", t_ms=2000, open=close or 100.0,
               high=high, low=low, close=close or 100.0, volume=1.0,
               funding_rate=None)


def test_accepts_only_quote():
    model = TouchFillExecutionModel(fee_bps=5.0)
    assert model.accepts(Quote) is True
    from research.ideas.base import TargetInventory
    assert model.accepts(TargetInventory) is False


def test_bid_fills_when_low_touches_it():
    model = TouchFillExecutionModel(fee_bps=10.0)
    quote = Quote(bid_px=99.0, bid_sz=2.0, ask_px=101.0, ask_sz=2.0)
    bar = _bar(low=98.0, high=100.0)  # low touches bid, high does not touch ask
    fills = model.fill(quote, bar)
    assert len(fills) == 1
    f = fills[0]
    assert f.side == Side.LONG
    assert f.price == 99.0
    assert f.qty == 2.0
    assert f.fee_usd == 10.0 * 99.0 * 2.0 / 10_000
    assert f.t_ms == 2000


def test_ask_fills_when_high_touches_it():
    model = TouchFillExecutionModel(fee_bps=10.0)
    quote = Quote(bid_px=99.0, bid_sz=2.0, ask_px=101.0, ask_sz=2.0)
    bar = _bar(low=100.0, high=102.0)
    fills = model.fill(quote, bar)
    assert len(fills) == 1
    assert fills[0].side == Side.SHORT
    assert fills[0].price == 101.0


def test_both_sides_can_fill_bid_before_ask():
    model = TouchFillExecutionModel(fee_bps=0.0)
    quote = Quote(bid_px=99.0, bid_sz=1.0, ask_px=101.0, ask_sz=1.0)
    bar = _bar(low=98.0, high=102.0)
    fills = model.fill(quote, bar)
    assert len(fills) == 2
    assert fills[0].side == Side.LONG  # bid processed first
    assert fills[1].side == Side.SHORT


def test_zero_size_side_never_fills_even_if_touched():
    model = TouchFillExecutionModel(fee_bps=0.0)
    quote = Quote(bid_px=99.0, bid_sz=0.0, ask_px=101.0, ask_sz=2.0)
    bar = _bar(low=98.0, high=102.0)
    fills = model.fill(quote, bar)
    assert len(fills) == 1
    assert fills[0].side == Side.SHORT


def test_no_touch_no_fill():
    model = TouchFillExecutionModel(fee_bps=0.0)
    quote = Quote(bid_px=99.0, bid_sz=1.0, ask_px=101.0, ask_sz=1.0)
    bar = _bar(low=99.5, high=100.5)
    assert model.fill(quote, bar) == []
