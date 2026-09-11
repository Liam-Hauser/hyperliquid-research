from research.domain.market_state import AssetState, Bar, Side


def test_bar_is_frozen():
    bar = Bar(dex="para", ticker="BIRD", t_ms=1000, open=1.0, high=1.1,
              low=0.9, close=1.05, volume=100.0, funding_rate=0.0001)
    assert bar.close == 1.05
    try:
        bar.close = 2.0
        assert False, "Bar should be frozen"
    except AttributeError:
        pass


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
