import pytest

from research.domain.market_state import Bar, Side
from research.engine.execution_models import Fill
from research.engine.ledger import PortfolioLedger


def _bar(t_ms, close, funding_rate=None):
    return Bar(dex="para", ticker="BIRD", t_ms=t_ms, open=close, high=close,
               low=close, close=close, volume=1.0, funding_rate=funding_rate)


def test_position_snapshot_starts_flat():
    ledger = PortfolioLedger()
    assert ledger.position_snapshot("para:BIRD") == (0.0, None, 0.0)


def test_open_from_flat_sets_avg_px():
    ledger = PortfolioLedger()
    ledger.apply("para:BIRD", [Fill(Side.LONG, 100.0, 10.0, 0.0, 1000)])
    qty, avg_px, _ = ledger.position_snapshot("para:BIRD")
    assert qty == 10.0
    assert avg_px == 100.0


def test_extend_updates_weighted_average():
    ledger = PortfolioLedger()
    ledger.apply("para:BIRD", [Fill(Side.LONG, 100.0, 10.0, 0.0, 1000)])
    ledger.apply("para:BIRD", [Fill(Side.LONG, 110.0, 5.0, 0.0, 2000)])
    qty, avg_px, _ = ledger.position_snapshot("para:BIRD")
    assert qty == 15.0
    assert avg_px == (100.0 * 10.0 + 110.0 * 5.0) / 15.0


def test_reduce_without_flip_keeps_avg_px_and_realizes_pnl():
    ledger = PortfolioLedger()
    ledger.apply("para:BIRD", [Fill(Side.LONG, 100.0, 10.0, 0.0, 1000)])
    ledger.apply("para:BIRD", [Fill(Side.SHORT, 105.0, 4.0, 0.0, 2000)])
    qty, avg_px, _ = ledger.position_snapshot("para:BIRD")
    assert qty == 6.0
    assert avg_px == 100.0
    snap = ledger.snapshot("para:BIRD")
    assert snap.cum_realized_pnl_usd == (105.0 - 100.0) * 4.0


def test_reduce_to_exactly_flat_resets_avg_px_to_none():
    ledger = PortfolioLedger()
    ledger.apply("para:BIRD", [Fill(Side.LONG, 100.0, 10.0, 0.0, 1000)])
    ledger.apply("para:BIRD", [Fill(Side.SHORT, 105.0, 10.0, 0.0, 2000)])
    qty, avg_px, _ = ledger.position_snapshot("para:BIRD")
    assert qty == 0.0
    assert avg_px is None


def test_reverse_realizes_old_position_and_opens_new_one():
    ledger = PortfolioLedger()
    ledger.apply("para:BIRD", [Fill(Side.LONG, 100.0, 10.0, 0.0, 1000)])
    ledger.apply("para:BIRD", [Fill(Side.SHORT, 105.0, 15.0, 0.0, 2000)])
    qty, avg_px, _ = ledger.position_snapshot("para:BIRD")
    assert qty == -5.0
    assert avg_px == 105.0
    snap = ledger.snapshot("para:BIRD")
    assert snap.cum_realized_pnl_usd == (105.0 - 100.0) * 10.0


def test_fees_accumulate_separately_never_reduce_realized_pnl():
    ledger = PortfolioLedger()
    ledger.apply("para:BIRD", [Fill(Side.LONG, 100.0, 10.0, 1.5, 1000)])
    ledger.apply("para:BIRD", [Fill(Side.SHORT, 105.0, 10.0, 2.0, 2000)])
    snap = ledger.snapshot("para:BIRD")
    assert snap.cum_realized_pnl_usd == (105.0 - 100.0) * 10.0
    assert snap.cum_fee_usd == 3.5


def test_accrue_funding_short_receives_long_pays():
    ledger = PortfolioLedger()
    # short 10 @ whatever entry -- position_qty negative
    ledger.apply("para:BIRD", [Fill(Side.SHORT, 100.0, 10.0, 0.0, 1000)])
    ledger.accrue_funding("para:BIRD", _bar(2000, close=100.0, funding_rate=0.0001))
    snap = ledger.snapshot("para:BIRD")
    assert snap.cum_funding_usd == pytest.approx(0.0001 * 10.0 * 100.0)


def test_accrue_funding_none_rate_is_noop():
    ledger = PortfolioLedger()
    ledger.apply("para:BIRD", [Fill(Side.LONG, 100.0, 10.0, 0.0, 1000)])
    ledger.accrue_funding("para:BIRD", _bar(2000, close=100.0, funding_rate=None))
    assert ledger.snapshot("para:BIRD").cum_funding_usd == 0.0


def test_record_equity_matches_full_formula():
    ledger = PortfolioLedger()
    ledger.apply("para:BIRD", [Fill(Side.LONG, 100.0, 10.0, 1.0, 1000)])
    ledger.record_equity("para:BIRD", 1000, mark_price=103.0)
    snap = ledger.snapshot("para:BIRD")
    expected_unrealized = (103.0 - 100.0) * 10.0
    expected_equity = (snap.cum_realized_pnl_usd + snap.cum_funding_usd
                        - snap.cum_fee_usd + expected_unrealized)
    assert snap.equity_curve == [(1000, expected_equity)]
