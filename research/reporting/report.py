from __future__ import annotations

import csv
import json
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from research.engine.ledger import LedgerSnapshot
from research.engine.metrics import compute_summary

RESEARCH_DISCLAIMER = (
    "Absolute P&L is not predictive of live performance -- the execution "
    "model (TouchFillExecutionModel) assumes zero slippage, no queue "
    "priority, and full size filled at the touch. These numbers are for "
    "relative comparison across a swept parameter within one run's fixed "
    "assumptions, not a forecast of live quoting performance. A sweep "
    "result from a single (dex, ticker, window) is a methodology check, "
    "not a conclusion, until repeated on a second ticker and a "
    "non-overlapping window."
)


def write_report(snapshot: LedgerSnapshot, output_dir: str) -> dict:
    os.makedirs(output_dir, exist_ok=True)

    with open(os.path.join(output_dir, "fills.csv"), "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["side", "price", "qty", "fee_usd", "t_ms"])
        for fill in snapshot.fills:
            writer.writerow([fill.side.value, fill.price, fill.qty, fill.fee_usd, fill.t_ms])

    summary = compute_summary(snapshot)
    summary_with_disclaimer = {"disclaimer": RESEARCH_DISCLAIMER, **summary}
    with open(os.path.join(output_dir, "summary.json"), "w") as f:
        json.dump(summary_with_disclaimer, f, indent=2)

    fig, ax = plt.subplots(figsize=(11, 5))
    if snapshot.equity_curve:
        t_values = [t for t, _ in snapshot.equity_curve]
        equity_values = [e for _, e in snapshot.equity_curve]
        ax.plot(t_values, equity_values, linewidth=1.2)
    ax.set_title("Research run equity curve (relative P&L -- see summary.json disclaimer)")
    ax.set_ylabel("Net P&L (USD)")
    ax.grid(True)
    fig.tight_layout()
    fig.savefig(os.path.join(output_dir, "equity_curve.png"), dpi=150)
    plt.close(fig)

    # Return the disclaimer-INCLUDING dict, not the bare `summary` -- an
    # earlier draft returned `summary` here, so cli.py's sweep command
    # (which builds sweep_comparison.csv rows straight from this return
    # value) never carried the disclaimer spec §13 requires every
    # sweep_comparison.csv to have, even though summary.json (built
    # separately, above) always had it. No test caught this because the
    # existing test only checked the on-disk summary.json, never the
    # return value callers actually use.
    return summary_with_disclaimer
