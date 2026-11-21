"""`python -m research.cli screen ...` : discover -> group -> fetch candles -> screen -> report.

`--source api` (the default: in-memory, public API only) never creates a database
session. `--source db` is the only path that touches a database, it WRITES to it
(backfill), and it refuses to run without the explicit `--confirm-db-write` flag."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone

import requests

from research.basis.calendar import fmt_utc, weekends
from research.basis.calibration import fills_weekend_bps, load_fills_csv
from research.basis.gap_series import INTERVAL_MS
from research.basis.reporting import write_screen_report
from research.basis.screener import ScreenConfig, rank_results, screen_pair
from research.data.candle_source import ApiCandleSource, DbCandleSource
from research.data.equivalence import group_markets, underlying_key
from research.data.hl_market_client import HyperliquidMarketClient
from research.data.universe import discover_markets
from research.timeutil import parse_date_ms as _parse_date_ms


def _say(*args) -> None:
    print(*args, flush=True)


def add_screen_parser(subparsers) -> None:
    p = subparsers.add_parser("screen", help="screen cross-venue gaps around the weekly closure")
    p.add_argument("--start", required=True, help="inclusive start date, UTC (YYYY-MM-DD)")
    p.add_argument("--end", required=True, help="exclusive end date, UTC (YYYY-MM-DD)")
    p.add_argument("--interval", default="1h", choices=["1h"])   # hard error for anything else (parent spec §10.7)
    p.add_argument("--universe", default="all", choices=["all", "live"],
                   help="all = include delisted markets (historical screening); live = live markets only")
    p.add_argument("--source", default="api", choices=["api", "db"],
                   help="api = in-memory from the public API, no database (default); "
                        "db = backfill into the reference database (WRITES to it; needs --confirm-db-write)")
    p.add_argument("--confirm-db-write", action="store_true",
                   help="required with --source db, which writes candles and asset rows to the database")
    p.add_argument("--min-bar-notional-usd", type=float, default=1_000.0)
    p.add_argument("--min-window-notional-usd", type=float, default=200_000.0)
    p.add_argument("--min-windows", type=int, default=12)
    p.add_argument("--fee-bps", type=float, default=1.0, help="per fill")
    p.add_argument("--slippage-bps", type=float, default=0.0, help="per fill")
    p.add_argument("--theta-bps", type=float, default=0.0)
    p.add_argument("--entry-hour", type=int, default=1, help="hours after the Friday 17:00 ET close")
    p.add_argument("--exit-after-reopen-hours", type=int, default=1, help="hours after the Sunday 18:00 ET reopen")
    p.add_argument("--only", default=None, type=lambda v: [x.strip() for x in v.split(",") if x.strip()],
                   help="comma-separated underlyings/tickers to screen (aliases apply, e.g. SP500,US500); default: all")
    p.add_argument("--no-lag", action="store_true", help="diagnostic only: shows the look-ahead bias; never rank on it")
    p.add_argument("--fills-csv", default=None, help="owner's hl_data/fills.csv, for the calibration report")
    p.add_argument("--out-dir", default="screen_output")
    p.set_defaults(func=run_screen)


def _config(args, start_ms: int, end_ms: int) -> ScreenConfig:
    return ScreenConfig(
        start_ms=start_ms, end_ms=end_ms, fee_bps=args.fee_bps, slippage_bps=args.slippage_bps,
        theta_bps=args.theta_bps, entry_hour=args.entry_hour, exit_after_reopen_h=args.exit_after_reopen_hours,
        min_bar_notional_usd=args.min_bar_notional_usd, min_window_notional_usd=args.min_window_notional_usd,
        min_windows=args.min_windows, lag=not args.no_lag)


RETENTION_BARS = 4_900    # a leg this full and starting late was cut off by the API's ~5,000-bar window
RETENTION_WINDOW_BARS = 5_000


def leg_coverage(rows: list[dict], start_ms: int, now_ms: int | None = None, error: str | None = None) -> dict:
    """What history a leg actually has. `retention_limited` = the API's rolling ~5,000-bar window cut off the
    requested start: the first bar is later than asked AND either the leg is nearly full (>= 4,900 bars) or,
    when `now_ms` is known, its first bar sits within a day of the retention edge (now - 5,000 h). The second
    rule catches short legs and runs whose --end is in the past."""
    if not rows:
        return {"n_bars": 0, "first_bar_utc": None, "last_bar_utc": None, "retention_limited": False, "error": error}
    first, last = rows[0]["server_time"], rows[-1]["server_time"]
    cut_short = first > start_ms + 2 * INTERVAL_MS
    near_edge = (now_ms is not None
                 and abs(first - (now_ms - RETENTION_WINDOW_BARS * INTERVAL_MS)) <= 24 * INTERVAL_MS)
    return {"n_bars": len(rows), "first_bar_utc": fmt_utc(first), "last_bar_utc": fmt_utc(last),
            "retention_limited": cut_short and (len(rows) >= RETENTION_BARS or near_edge), "error": error}


def _default_source(args, client):
    if args.source == "api":
        return ApiCandleSource(client, args.interval)
    from research.data.reference_db import make_session_factory   # only reached for --source db
    return DbCandleSource(make_session_factory()(), client, args.interval)


def _calibration_rows(results, fills, weekends_) -> list[dict]:
    rows = []
    for r in results:
        owner = fills_weekend_bps(fills, {r.name_a, r.name_b}, weekends_)
        if not owner:
            continue
        for w in r.windows:
            o = owner.get(w["anchor_ms"])
            if o is not None:
                rows.append({"name_a": r.name_a, "name_b": r.name_b, "anchor_utc": w["anchor_utc"],
                             "screener_net_bps": w["net_bps"], "owner_net_bps": o["net_bps"],
                             "owner_n_fills": o["n_fills"]})
    return rows


def run_screen(args, client=None, source=None, now: datetime | None = None) -> dict:
    if args.source == "db" and not args.confirm_db_write:
        raise SystemExit("--source db writes candles and asset rows to the database; "
                         "pass --confirm-db-write to proceed (the default --source api never touches a database)")
    # max_weight_per_min alone already bounds the request rate (weight >= 20/call, so 1000/min
    # caps cheap calls at ~1.2s apart on average); a separate fixed min_interval_s would only
    # duplicate that throttle.
    client = client or HyperliquidMarketClient(max_retries=8, cache=True, max_weight_per_min=1000, timeout_s=90)
    start_ms, end_ms = _parse_date_ms(args.start), _parse_date_ms(args.end)
    cfg = _config(args, start_ms, end_ms)
    if args.no_lag:
        _say("NOTE: --no-lag is a look-ahead diagnostic; its results are never ranked and never called an edge")
    now = now or datetime.now(timezone.utc)
    fills = load_fills_csv(args.fills_csv) if args.fills_csv else None   # fail fast, before any network call

    markets = discover_markets(client, include_delisted=(args.universe == "all"))
    if args.only:
        wanted = {underlying_key(t) for t in args.only}
        markets = [m for m in markets if underlying_key(m.ticker) in wanted]
    dexes_by_key: dict[str, set[str]] = defaultdict(set)
    for m in markets:
        dexes_by_key[underlying_key(m.ticker)].add(m.dex)
    candidates = [m for m in markets if len(dexes_by_key[underlying_key(m.ticker)]) >= 2]
    _say(f"discovered {len(markets)} markets; {len(candidates)} listed on 2+ dexes")

    source = source or _default_source(args, client)
    rows_by_name = {}
    errors: dict[str, str] = {}
    for i, m in enumerate(candidates, start=1):
        try:
            rows_by_name[m.name] = source.candles(m, start_ms, end_ms)
            _say(f"  [{i}/{len(candidates)}] {m.name}: {len(rows_by_name[m.name])} bars")
        except (requests.RequestException, RuntimeError) as exc:      # one bad market must not lose the whole run
            rows_by_name[m.name] = []
            errors[m.name] = f"{type(exc).__name__}: {exc}"
            _say(f"  [{i}/{len(candidates)}] {m.name}: FETCH FAILED ({errors[m.name]})")
    now_ms = int(now.timestamp() * 1000)
    coverage = {n: leg_coverage(rows, start_ms, now_ms, errors.get(n)) for n, rows in rows_by_name.items()}
    if errors:
        _say(f"WARNING: {len(errors)} market(s) could not be fetched and are excluded (see legs.csv, summary.json)")
    limited = sorted(n for n, c in coverage.items() if c["retention_limited"])
    if limited:
        _say(f"WARNING: {len(limited)} market(s) hit the API's rolling ~5,000-bar retention window, so weekends "
              f"before their first bar are unavailable (see legs.csv): {', '.join(limited[:6])}"
              f"{' ...' if len(limited) > 6 else ''}")
    # Scale detection sees only usable bars: a thin venue's stale prints must not decide the scale.
    closes_by_name = {n: {r["server_time"]: r["close"] for r in rows
                          if r["close"] * r["volume"] >= cfg.min_bar_notional_usd}
                      for n, rows in rows_by_name.items()}

    groups, rejected = group_markets(candidates, closes_by_name)
    wks = weekends(start_ms, end_ms)
    by_name = {m.name: m for m in markets}
    results = []
    for g in groups:
        legs = sorted(g.legs, key=lambda leg: leg.name)       # canonical order: lexicographic wire name
        for i in range(len(legs)):
            for j in range(i + 1, len(legs)):
                a, b = legs[i], legs[j]
                res = screen_pair(a.name, b.name, a.scale, b.scale,
                                  rows_by_name[a.name], rows_by_name[b.name], cfg, wks)
                res.live_now = by_name[a.name].live and by_name[b.name].live
                results.append(res)
    ranked = rank_results(results)

    calibration = _calibration_rows(results, fills, wks) if fills is not None else None

    out_dir = f"{args.out_dir}/{now.strftime('%Y%m%dT%H%M%SZ')}"
    summary = write_screen_report(out_dir, results, ranked, groups, rejected, cfg,
                                  generated_at=now.isoformat(), calibration_rows=calibration,
                                  coverage=coverage, candles=rows_by_name)
    _say(f"wrote {out_dir}/  pairs={len(results)} ranked={len(ranked)} rejected_legs={len(rejected)}")
    for r in ranked[:10]:
        flag = "EDGE SUPPORTED" if r.edge_supported else "not supported"
        _say(f"  #{r.rank} {r.name_a} / {r.name_b}: median net {r.median_net_bps:.1f} bps "
              f"[{r.ci_low:.1f}, {r.ci_high:.1f}] over {r.n_traded} weekends; excess over placebo "
              f"{r.excess_median_bps:.1f} [{r.excess_ci_low:.1f}, {r.excess_ci_high:.1f}] ({flag})")
    summary["out_dir"] = out_dir
    return summary
