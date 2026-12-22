import json
import os

from research.domain.market_state import Side
from research.engine.execution_models import Fill
from research.engine.ledger import LedgerSnapshot
from research.reporting.report import write_report


def test_write_report_creates_expected_files(tmp_path, monkeypatch):
    drawn = []
    monkeypatch.setattr("matplotlib.axes.Axes.plot", lambda ax, x, y, **style: drawn.append(y))
    snapshot = LedgerSnapshot(
        cum_realized_pnl_usd=5.0, cum_fee_usd=0.5, cum_funding_usd=1.0,
        fills=[Fill(Side.LONG, 100.0, 1.0, 0.1, 1000)],
        equity_curve=[(1000, 0.0), (2000, 5.5)],
    )
    output_dir = str(tmp_path / "run_output")

    summary = write_report(snapshot, output_dir)

    assert os.path.exists(os.path.join(output_dir, "fills.csv"))
    assert os.path.exists(os.path.join(output_dir, "summary.json"))
    assert os.path.exists(os.path.join(output_dir, "equity_curve.png"))
    assert drawn == [(0.0, 5.5)]

    with open(os.path.join(output_dir, "summary.json")) as f:
        written_summary = json.load(f)
    assert written_summary["net_pnl_usd"] == 5.5
    assert summary["net_pnl_usd"] == 5.5
    assert "disclaimer" in written_summary
    # The RETURNED value, not just the on-disk JSON -- cli.py's sweep
    # command builds sweep_comparison.csv rows straight from this return
    # value, so a disclaimer missing here (an earlier draft's bug) would
    # silently propagate into every sweep run's output.
    assert "disclaimer" in summary


def test_fills_csv_has_header_and_one_row_per_fill(tmp_path):
    snapshot = LedgerSnapshot(
        cum_realized_pnl_usd=0.0, cum_fee_usd=0.0, cum_funding_usd=0.0,
        fills=[
            Fill(Side.LONG, 100.0, 1.0, 0.1, 1000),
            Fill(Side.SHORT, 101.0, 1.0, 0.1, 1000),
        ],
        equity_curve=[],
    )
    output_dir = str(tmp_path / "run_output")
    write_report(snapshot, output_dir)

    with open(os.path.join(output_dir, "fills.csv")) as f:
        lines = f.readlines()
    assert lines[0].strip() == "side,price,qty,fee_usd,t_ms"
    assert len(lines) == 3  # header + 2 fills
