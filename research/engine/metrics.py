from __future__ import annotations

from research.engine.ledger import LedgerSnapshot


def compute_summary(snapshot: LedgerSnapshot) -> dict:
    equity_values = [equity for _, equity in snapshot.equity_curve]
    net_pnl = equity_values[-1] if equity_values else 0.0

    peak = equity_values[0] if equity_values else 0.0
    max_drawdown_usd = 0.0
    for v in equity_values:
        peak = max(peak, v)
        max_drawdown_usd = max(max_drawdown_usd, peak - v)

    # Tracks which Sides filled per bar, not just a fill count -- a raw
    # count>=2 would misclassify two same-side fills (e.g. a future
    # execution model doing partial fills at different price levels) as
    # "both sides." TouchFillExecutionModel never emits two same-side
    # fills in one bar today, but this metric should stay correct
    # regardless of which execution model produced the fills it's fed.
    sides_per_bar: dict[int, set] = {}
    for f in snapshot.fills:
        sides_per_bar.setdefault(f.t_ms, set()).add(f.side)
    fill_bars = len(sides_per_bar)
    both_sides_bars = sum(1 for sides in sides_per_bar.values() if len(sides) >= 2)
    both_sides_fill_fraction = (both_sides_bars / fill_bars) if fill_bars else 0.0

    return {
        "net_pnl_usd": round(net_pnl, 4),
        "cum_realized_pnl_usd": round(snapshot.cum_realized_pnl_usd, 4),
        "cum_funding_usd": round(snapshot.cum_funding_usd, 4),
        "cum_fee_usd": round(snapshot.cum_fee_usd, 4),
        "fill_count": len(snapshot.fills),
        "both_sides_fill_fraction": round(both_sides_fill_fraction, 4),
        "max_drawdown_usd": round(max_drawdown_usd, 4),
    }
