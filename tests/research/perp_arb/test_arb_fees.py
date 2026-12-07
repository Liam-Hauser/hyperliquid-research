import pytest

from research.perp_arb.fees import FEE_TABLE_RETRIEVED, FEE_TIERS, LEG_COMBOS, FeeTier, round_trip_cost
from research.timeutil import parse_time

TIER = FeeTier("t", perp_taker=0.00045, perp_maker=0.00015, spot_taker=0.0007, spot_maker=0.0004)


def test_round_trip_cost_leg_combos():
    assert round_trip_cost(TIER, "taker/taker") == pytest.approx(0.0023)
    assert round_trip_cost(TIER, "maker-perp/taker-spot") == pytest.approx(0.0017)
    assert round_trip_cost(TIER, "maker/maker") == pytest.approx(0.0011)
    assert round_trip_cost(TIER, "taker-perp/maker-spot") == pytest.approx(0.0017)
    assert round_trip_cost(TIER, "taker/taker", spot_half_spread=0.0001, perp_half_spread=0.00005) == pytest.approx(0.0026)


def test_round_trip_cost_rebate_lowers_cost():
    rebate = FeeTier("r", perp_taker=0.00045, perp_maker=-0.00002, spot_taker=0.0007, spot_maker=0.0004)
    assert round_trip_cost(rebate, "maker-perp/taker-spot") == pytest.approx(2 * (0.0007 - 0.00002))
    with pytest.raises(ValueError, match="legs"):
        round_trip_cost(TIER, "maker/market")


def test_round_trip_cost_takes_arrays_of_half_spreads():
    import numpy as np
    cost = round_trip_cost(TIER, "taker/taker", spot_half_spread=np.array([0.0, 0.0001]))
    assert cost == pytest.approx([0.0023, 0.0025])


def test_fee_table_is_sane():
    names = [tier.name for tier in FEE_TIERS]
    assert len(set(names)) == len(names)
    for tier in FEE_TIERS:
        for fee in (tier.perp_taker, tier.perp_maker, tier.spot_taker, tier.spot_maker):
            assert -0.001 < fee < 0.002
        assert tier.perp_taker >= tier.perp_maker and tier.spot_taker >= tier.spot_maker
    assert set(LEG_COMBOS) == {"taker/taker", "maker/maker", "maker-perp/taker-spot", "taker-perp/maker-spot"}
    parse_time(FEE_TABLE_RETRIEVED)


def test_fee_table_has_volume_and_rebate_tiers():
    by_name = {tier.name: tier for tier in FEE_TIERS}
    assert by_name["vol0"].perp_taker == 0.00045 and by_name["vol0"].spot_maker == 0.0004
    assert [t.name for t in FEE_TIERS if t.perp_maker < 0] == ["rebate1", "rebate2", "rebate3"]
