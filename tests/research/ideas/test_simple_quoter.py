from research.config import SimpleQuoterConfig
from research.domain.market_state import AssetState, Bar
from research.ideas.simple_quoter import SimpleQuoterIdea, annualize


def _bar(close, funding_rate=None):
    return Bar(dex="para", ticker="BIRD", t_ms=1000, open=close, high=close,
               low=close, close=close, volume=1.0, funding_rate=funding_rate)


def _state(close, position_qty=0.0, funding_rate=None):
    return AssetState(bar_history=(_bar(close, funding_rate),),
                       position_qty=position_qty, position_avg_px=None,
                       cum_funding_usd=0.0)


def test_annualize_none_is_none():
    assert annualize(None) is None


def test_annualize_matches_hourly_formula():
    HOURS_PER_YEAR = 24 * 365
    assert annualize(0.0001) == 0.0001 * HOURS_PER_YEAR * 100


def test_symmetric_quote_around_mid_when_flat_and_funding_blind():
    config = SimpleQuoterConfig(half_spread_bps=10.0, quote_size=5.0,
                                 inventory_skew_bps_per_unit=1.0,
                                 funding_skew_weight=0.0)
    idea = SimpleQuoterIdea()
    quote = idea.on_bar(_state(close=100.0, position_qty=0.0), config)
    assert quote.bid_px == 100.0 * (1 - 10.0 / 10_000)
    assert quote.ask_px == 100.0 * (1 + 10.0 / 10_000)
    assert quote.bid_sz == 5.0 and quote.ask_sz == 5.0


def test_funding_blind_when_weight_zero_even_with_funding_data():
    config = SimpleQuoterConfig(half_spread_bps=10.0, quote_size=5.0,
                                 inventory_skew_bps_per_unit=0.0,
                                 funding_skew_weight=0.0,
                                 funding_skew_bps_per_ann_pct=100.0)
    idea = SimpleQuoterIdea()
    quote = idea.on_bar(_state(close=100.0, funding_rate=0.001), config)
    assert quote.bid_px == 100.0 * (1 - 10.0 / 10_000)
    assert quote.ask_px == 100.0 * (1 + 10.0 / 10_000)


def test_funding_none_treated_as_zero_skew():
    config = SimpleQuoterConfig(half_spread_bps=10.0, quote_size=5.0,
                                 inventory_skew_bps_per_unit=0.0,
                                 funding_skew_weight=1.0,
                                 funding_skew_bps_per_ann_pct=100.0)
    idea = SimpleQuoterIdea()
    quote = idea.on_bar(_state(close=100.0, funding_rate=None), config)
    assert quote.bid_px == 100.0 * (1 - 10.0 / 10_000)


def test_positive_funding_lowers_center_biasing_toward_collecting_short():
    # Positive funding = longs pay shorts. A collecting quoter should bias
    # SHORT (lower center: cheaper ask sells more easily, cheaper bid buys
    # less easily) -- NOT long. This is the sign the spec's review caught.
    # Realistic magnitudes: funding_rate=0.0001 (~87.6% annualized, in the
    # range of a genuinely high-funding ticker like BIRD-USDC) with a modest
    # sensitivity -- NOT a magnitude so large it crosses the book, which
    # would let a sign+magnitude compound error slip past a directional-only
    # assertion.
    config = SimpleQuoterConfig(half_spread_bps=10.0, quote_size=5.0,
                                 inventory_skew_bps_per_unit=0.0,
                                 funding_skew_weight=1.0,
                                 funding_skew_bps_per_ann_pct=0.5)
    idea = SimpleQuoterIdea()
    quote = idea.on_bar(_state(close=100.0, funding_rate=0.0001), config)
    assert quote.bid_px < quote.ask_px  # sanity: still a valid, uncrossed book
    # Both quotes must sit BELOW where they'd be with funding_skew=0.
    ask_px_without_funding_skew = 100.0 * (1 + 10.0 / 10_000)
    assert quote.ask_px < ask_px_without_funding_skew
    bid_px_without_funding_skew = 100.0 * (1 - 10.0 / 10_000)
    assert quote.bid_px < bid_px_without_funding_skew


def test_max_inventory_clamps_bid_only_near_long_cap():
    config = SimpleQuoterConfig(half_spread_bps=10.0, quote_size=10.0,
                                 inventory_skew_bps_per_unit=0.0,
                                 max_inventory=50.0)
    idea = SimpleQuoterIdea()
    quote = idea.on_bar(_state(close=100.0, position_qty=45.0), config)
    assert quote.bid_sz == 5.0  # 50 - 45
    assert quote.ask_sz == 10.0  # untouched


def test_max_inventory_clamps_ask_only_near_short_cap():
    config = SimpleQuoterConfig(half_spread_bps=10.0, quote_size=10.0,
                                 inventory_skew_bps_per_unit=0.0,
                                 max_inventory=50.0)
    idea = SimpleQuoterIdea()
    quote = idea.on_bar(_state(close=100.0, position_qty=-45.0), config)
    assert quote.ask_sz == 5.0  # -45 + 50
    assert quote.bid_sz == 10.0


def test_returns_none_when_quote_size_is_zero():
    # bid_sz and ask_sz can only BOTH be zero if quote_size itself is zero --
    # the clamp keeps position_qty within [-max_inventory, max_inventory]
    # (proven in the spec's hard-cap invariant), so one side's headroom is
    # always >= 0 whenever quote_size > 0. An earlier draft of this test
    # tried to hit both-zero via position_qty == max_inventory with a
    # nonzero quote_size, which is unsatisfiable: ask_sz there is
    # min(quote_size, position_qty + max_inventory) = min(quote_size, 2*max_inventory),
    # never zero.
    config = SimpleQuoterConfig(half_spread_bps=10.0, quote_size=0.0,
                                 inventory_skew_bps_per_unit=0.0,
                                 max_inventory=50.0)
    idea = SimpleQuoterIdea()
    quote = idea.on_bar(_state(close=100.0, position_qty=0.0), config)
    assert quote is None


def test_bid_sz_zero_at_long_cap_ask_sz_unaffected():
    config = SimpleQuoterConfig(half_spread_bps=10.0, quote_size=10.0,
                                 inventory_skew_bps_per_unit=0.0,
                                 max_inventory=50.0)
    idea = SimpleQuoterIdea()
    quote = idea.on_bar(_state(close=100.0, position_qty=50.0), config)
    assert quote.bid_sz == 0.0
    assert quote.ask_sz == 10.0
