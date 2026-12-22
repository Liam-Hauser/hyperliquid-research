# tests/research/test_golden_path.py
from unittest.mock import MagicMock

import pandas as pd

from research.config import SimpleQuoterConfig
from research.data.backfill import backfill_candles
from research.data.repository import bar_series, resolve_asset_id
from research.engine.execution_models import TouchFillExecutionModel
from research.engine.ledger import PortfolioLedger
from research.engine.metrics import compute_summary
from research.engine.simulation import SimulationEngine
from research.ideas.simple_quoter import SimpleQuoterIdea


def _fake_client_with_history():
    # See Task 13's _fake_client for why get_perp_dex_index/get_index_in_meta
    # must be set here too -- ensure_asset (called via backfill_candles
    # below) needs both to compute asset_index.
    client = MagicMock()
    client.get_universe_asset.return_value = {"name": "para:BIRD", "szDecimals": 1}
    client.get_perp_dex_index.return_value = 8
    client.get_index_in_meta.return_value = 63
    client.fetch_candles.return_value = [
        {"t": t, "o": "100", "h": "101", "l": "99", "c": "100.5", "v": "10"}
        for t in range(0, 5 * 3_600_000, 3_600_000)
    ]
    return client


def _fake_load_funding(coins, start, end):
    times = list(range(0, 5 * 3_600_000, 3_600_000))
    return pd.DataFrame({"time": pd.to_datetime(times, unit="ms", utc=True), "coin": "para:BIRD",
                         "funding_rate": 0.0001, "premium": 0.0})


def test_golden_path_end_to_end_pnl_invariant(db_session, monkeypatch):
    monkeypatch.setattr("research.data.repository.load_funding", _fake_load_funding)
    client = _fake_client_with_history()
    backfill_candles(db_session, client, "para", "BIRD", 0, 5 * 3_600_000)
    db_session.commit()

    coin_id = resolve_asset_id(db_session, "para", "BIRD")
    bars = bar_series(db_session, "para", "BIRD", coin_id, 0, 5 * 3_600_000, "1h")
    assert len(bars) == 5

    config = SimpleQuoterConfig(half_spread_bps=5.0, quote_size=1.0,
                                 inventory_skew_bps_per_unit=0.5,
                                 funding_skew_weight=0.5,
                                 funding_skew_bps_per_ann_pct=1.0,
                                 max_inventory=10.0, fee_bps=2.0)
    ledger = PortfolioLedger()
    engine = SimulationEngine({"para:BIRD": bars}, SimpleQuoterIdea(),
                               TouchFillExecutionModel(fee_bps=2.0), ledger, config)
    engine.run()

    snapshot = ledger.snapshot("para:BIRD")
    summary = compute_summary(snapshot)

    position_qty, position_avg_px, _ = ledger.position_snapshot("para:BIRD")
    unrealized = 0.0 if position_qty == 0.0 else (bars[-1].close - position_avg_px) * position_qty
    expected_net = (snapshot.cum_realized_pnl_usd + snapshot.cum_funding_usd
                    - snapshot.cum_fee_usd + unrealized)

    assert summary["net_pnl_usd"] == round(expected_net, 4)
    # By hand: the funding skew of 0.5 x 87.6 = 43.8 bp centres the quotes on 100.5 x (1 - 0.00438) = 100.05981. Both
    # sides fill in each of the four bars after the first, so the position is flat at every funding print. A bar earns
    # 2 x 5 bp x 100.05981 = 0.10006 and pays 2 bp x 200.11962 = 0.040024.
    assert (summary["fill_count"], summary["cum_funding_usd"], summary["cum_realized_pnl_usd"], summary["cum_fee_usd"],
            summary["net_pnl_usd"]) == (8, 0.0, 0.4002, 0.1601, 0.2401)
    assert summary["both_sides_fill_fraction"] == 1.0
