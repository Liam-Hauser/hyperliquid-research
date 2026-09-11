from research.config import SimpleQuoterConfig


def test_funding_skew_weight_defaults_to_zero():
    config = SimpleQuoterConfig(half_spread_bps=5.0, quote_size=10.0,
                                 inventory_skew_bps_per_unit=0.5)
    assert config.funding_skew_weight == 0.0


def test_all_fields_settable():
    config = SimpleQuoterConfig(
        half_spread_bps=5.0, quote_size=10.0, inventory_skew_bps_per_unit=0.5,
        funding_skew_weight=0.5, funding_skew_bps_per_ann_pct=2.0,
        max_inventory=50.0, fee_bps=2.5,
    )
    assert config.max_inventory == 50.0
    assert config.fee_bps == 2.5
