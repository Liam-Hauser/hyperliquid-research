import pytest

from research.domain.market_state import AssetState, Bar, BarHistory, Side


def test_bar_is_frozen():
    bar = Bar(dex="para", ticker="BIRD", t_ms=1000, open=1.0, high=1.1,
              low=0.9, close=1.05, volume=100.0, funding_rate=0.0001)
    assert bar.close == 1.05
    with pytest.raises(AttributeError):
        bar.close = 2.0


def test_asset_state_bar_history_is_tuple():
    bar = Bar(dex="para", ticker="BIRD", t_ms=1000, open=1.0, high=1.1,
              low=0.9, close=1.05, volume=100.0, funding_rate=None)
    state = AssetState(bar_history=(bar,), position_qty=0.0,
                        position_avg_px=None, cum_funding_usd=0.0)
    assert isinstance(state.bar_history, tuple)
    assert state.bar_history[-1] is bar


def test_side_values():
    assert Side.LONG.value == "long"
    assert Side.SHORT.value == "short"


def test_bar_history_is_a_read_only_view_of_the_bars_so_far():
    bars = [Bar(dex="d", ticker="T", t_ms=t, open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0, funding_rate=None)
            for t in range(5)]
    history = BarHistory(bars, 3)
    assert [bar.t_ms for bar in history] == [0, 1, 2] and len(history) == 3
    assert history[-1] is bars[2] and [bar.t_ms for bar in history[-2:]] == [1, 2]
    with pytest.raises(IndexError):
        history[3]          # a later bar is the future: an idea must not reach it
    assert not hasattr(history, "append")
