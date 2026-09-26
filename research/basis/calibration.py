"""Compare the screener's hold-model estimate with what the owner actually made.

Input is the owner's own fills export (hl_data/fills.csv, from the Hyperliquid
API: `time` in epoch ms UTC, `coin` like "km:US500", `dir` like "Open Short",
`px`, `sz`, `closedPnl` GROSS of fees, `fee`). Output is REPORTED next to the
screener's per-weekend result and is never a pass/fail test: the owner traded
actively through the weekend at prices hourly closes cannot resolve, so the two
are expected to differ (spec §8.5)."""

from __future__ import annotations

import csv

from research.basis.calendar import Weekend

PRE_MS = 17 * 3_600_000        # from Friday 00:00 ET (17h before the anchor): Friday-daytime opens are closed over the weekend
WEEK_MS = 6 * 24 * 3_600_000   # ... until 6 days after the anchor; consecutive windows never overlap


def load_fills_csv(path: str) -> list[dict]:
    rows = []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            rows.append({"time": int(r["time"]), "coin": r["coin"], "dir": r["dir"],
                         "px": float(r["px"]), "sz": float(r["sz"]),
                         "closedPnl": float(r["closedPnl"]), "fee": float(r["fee"])})
    return rows


def fills_weekend_bps(fills: list[dict], coins: set[str], weekends_: list[Weekend]) -> dict[int, dict]:
    """{weekend anchor_ms: {"net_bps": ..., "n_fills": ..., "one_leg_opened_usd": ...}}.
    net_bps = sum(closedPnl - fee) / (opened notional / 2) * 1e4: the owner's realised net, in bps
    of ONE leg's opened notional, comparable to the screener's per-weekend net_bps. Computed per pair
    from that pair's coins only, so figures for pairs that share a coin must not be summed."""
    out: dict[int, dict] = {}
    for wk in weekends_:
        window = [f for f in fills if f["coin"] in coins and wk.anchor_ms - PRE_MS <= f["time"] < wk.anchor_ms + WEEK_MS]
        if not window:
            continue
        opened_coins = {f["coin"] for f in window if f["dir"].startswith("Open")}
        if not coins <= opened_coins:      # an unhedged (single-leg) weekend is a directional bet, not basis P&L
            continue
        opened = sum(f["px"] * f["sz"] for f in window if f["dir"].startswith("Open"))
        if opened <= 0:
            continue
        net = sum(f["closedPnl"] - f["fee"] for f in window)
        one_leg = opened / 2.0
        out[wk.anchor_ms] = {"net_bps": net / one_leg * 1e4, "n_fills": len(window), "one_leg_opened_usd": one_leg}
    return out
