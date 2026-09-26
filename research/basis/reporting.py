"""Write screen_output/<timestamp>/ : pairs.csv, windows.csv, monthly.csv,
gap_paths.csv, surface.csv, rejected.csv, legs.csv (data coverage), candles/*.csv
(the exact candles used, so a run is repeatable even after the API's rolling
retention window moves on), summary.json, DISCLAIMER.txt (and calibration.csv
when the caller supplies rows). The verbatim disclaimer lives in summary.json and
the sidecar file, never as a comment row inside a CSV (that breaks parsers)."""

from __future__ import annotations

import csv
import json
import os
from dataclasses import asdict

from research.basis.equivalence import Group, Rejection
from research.basis.screener import PairResult, ScreenConfig

DISCLAIMER = (
    "Absolute figures are not predictive of live performance: the screener uses hourly candle closes, "
    "assumes no slippage or spread beyond the stated fee assumption, ignores funding and queue position, "
    "and treats each weekend as one independent sample. Rankings are descriptive and not corrected for "
    "multiple comparisons."
)

PAIR_COLUMNS = [
    "rank", "edge_supported", "live_now", "name_a", "name_b", "scale_a", "scale_b", "n_weekends", "n_valid",
    "n_traded", "n_paired", "median_net_bps", "ci_low", "ci_high", "mean_net_bps", "hit_rate", "sign_persistence",
    "placebo_median_bps", "excess_median_bps", "excess_ci_low", "excess_ci_high",
    "net_at_slip_0", "net_at_slip_1", "net_at_slip_2", "net_at_slip_3",
    "p90_abs_gap_closure", "p90_abs_gap_other", "min_leg_notional_usd", "unranked_reason",
]
WINDOW_COLUMNS = ["name_a", "name_b", "scale_a", "scale_b", "anchor_ms", "anchor_utc", "touches_holiday",
                  "valid", "reason", "traded", "direction",
                  "g_decision_bps", "g_in_bps", "g_out_bps", "gross_bps", "net_bps",
                  "placebo_valid", "placebo_traded", "placebo_net_bps"]


def _write_csv(path: str, columns: list[str], rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def _pair_row(r: PairResult) -> dict:
    row = asdict(r)
    for s, v in r.slippage_sensitivity.items():
        row[f"net_at_slip_{s}"] = v
    return row


def write_screen_report(out_dir: str, results: list[PairResult], ranked: list[PairResult],
                        groups: list[Group], rejected: list[Rejection], cfg: ScreenConfig,
                        generated_at: str, calibration_rows: list[dict] | None = None,
                        coverage: dict[str, dict] | None = None,
                        candles: dict[str, list[dict]] | None = None) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    ordered = sorted(results, key=lambda r: (r.rank is None, r.rank if r.rank is not None else 0,
                                             r.name_a, r.name_b))
    _write_csv(f"{out_dir}/pairs.csv", PAIR_COLUMNS, [_pair_row(r) for r in ordered])
    _write_csv(f"{out_dir}/windows.csv", WINDOW_COLUMNS,
               [{"name_a": r.name_a, "name_b": r.name_b, "scale_a": r.scale_a, "scale_b": r.scale_b, **w}
                for r in ordered for w in r.windows])
    _write_csv(f"{out_dir}/monthly.csv", ["name_a", "name_b", "month", "n", "median_net_bps"],
               [{"name_a": r.name_a, "name_b": r.name_b, "month": m, **v}
                for r in ordered for m, v in r.monthly.items()])
    _write_csv(f"{out_dir}/gap_paths.csv", ["name_a", "name_b", "hour_since_close", "n", "p25", "median", "p75"],
               [{"name_a": r.name_a, "name_b": r.name_b, **g} for r in ordered for g in r.gap_paths])
    _write_csv(f"{out_dir}/surface.csv",
               ["name_a", "name_b", "entry_hour", "exit_after_reopen_h", "theta_bps", "n_valid", "n_traded",
                "median_net_bps"],
               [{"name_a": r.name_a, "name_b": r.name_b, **s} for r in ordered for s in r.surface])
    _write_csv(f"{out_dir}/rejected.csv", ["name", "underlying", "reason"], [asdict(x) for x in rejected])
    if coverage is not None:
        _write_csv(f"{out_dir}/legs.csv", ["name", "n_bars", "first_bar_utc", "last_bar_utc", "retention_limited", "error"],
                   [{"name": n, **c} for n, c in sorted(coverage.items())])
    if candles is not None:
        os.makedirs(f"{out_dir}/candles", exist_ok=True)
        for name, rows in candles.items():
            _write_csv(f"{out_dir}/candles/{name.replace(':', '_')}.csv",
                       ["server_time", "open", "high", "low", "close", "volume"], rows)
    if calibration_rows is not None:
        _write_csv(f"{out_dir}/calibration.csv",
                   ["name_a", "name_b", "anchor_utc", "screener_net_bps", "owner_net_bps", "owner_n_fills"],
                   calibration_rows)
    with open(f"{out_dir}/DISCLAIMER.txt", "w", encoding="utf-8") as fh:
        fh.write(DISCLAIMER + "\n")
    summary = {
        "generated_at": generated_at,
        "disclaimer": DISCLAIMER,
        "config": asdict(cfg),
        "pairs_screened": len(results),
        "pairs_ranked": len(ranked),
        "groups": [{"underlying": g.underlying, "legs": [asdict(l) for l in g.legs]} for g in groups],
        "rejected_count": len(rejected),
        "fetch_errors": {n: c["error"] for n, c in (coverage or {}).items() if c.get("error")},
        "legs_with_retention_limited_history": sorted(n for n, c in (coverage or {}).items() if c["retention_limited"]),
        "edge_supported": [f"{x.name_a} / {x.name_b}" for x in results if x.edge_supported],
        "ranking": [{"rank": r.rank, "pair": f"{r.name_a} / {r.name_b}", "median_net_bps": r.median_net_bps,
                     "ci": [r.ci_low, r.ci_high], "excess_median_bps": r.excess_median_bps,
                     "excess_ci": [r.excess_ci_low, r.excess_ci_high], "n_traded": r.n_traded} for r in ranked],
    }
    with open(f"{out_dir}/summary.json", "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    return summary
