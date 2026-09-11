from research.domain.market_state import Side
from research.engine.execution_models import Fill
from research.engine.ledger import LedgerSnapshot
from research.engine.metrics import compute_summary


def test_net_pnl_is_last_equity_value():
    snap = LedgerSnapshot(cum_realized_pnl_usd=10.0, cum_fee_usd=1.0,
                           cum_funding_usd=2.0, fills=[],
                           equity_curve=[(1000, 5.0), (2000, 11.0)])
    summary = compute_summary(snap)
    assert summary["net_pnl_usd"] == 11.0


def test_empty_run_has_zero_net_pnl():
    snap = LedgerSnapshot(cum_realized_pnl_usd=0.0, cum_fee_usd=0.0,
                           cum_funding_usd=0.0, fills=[], equity_curve=[])
    summary = compute_summary(snap)
    assert summary["net_pnl_usd"] == 0.0
    assert summary["fill_count"] == 0
    assert summary["both_sides_fill_fraction"] == 0.0


def test_both_sides_fill_fraction():
    fills = [
        Fill(Side.LONG, 100.0, 1.0, 0.0, 1000),
        Fill(Side.SHORT, 101.0, 1.0, 0.0, 1000),  # same bar -> both sides
        Fill(Side.LONG, 100.0, 1.0, 0.0, 2000),   # only one side this bar
    ]
    snap = LedgerSnapshot(cum_realized_pnl_usd=0.0, cum_fee_usd=0.0,
                           cum_funding_usd=0.0, fills=fills,
                           equity_curve=[(1000, 0.0), (2000, 0.0)])
    summary = compute_summary(snap)
    assert summary["fill_count"] == 3
    assert summary["both_sides_fill_fraction"] == 0.5  # 1 of 2 fill-bars had both sides


def test_max_drawdown_from_peak():
    snap = LedgerSnapshot(cum_realized_pnl_usd=0.0, cum_fee_usd=0.0,
                           cum_funding_usd=0.0, fills=[],
                           equity_curve=[(1000, 10.0), (2000, 4.0), (3000, 8.0)])
    summary = compute_summary(snap)
    assert summary["max_drawdown_usd"] == 6.0
