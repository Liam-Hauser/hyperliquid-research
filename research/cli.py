from __future__ import annotations

import argparse
import csv
import os
from datetime import datetime, timezone

from research.basis.screen_cli import add_screen_parser, run_screen
from research.config import SimpleQuoterConfig
from research.data.backfill import backfill_candles, backfill_funding
from research.data.hl_market_client import HyperliquidMarketClient
from research.data.reference_db import make_session_factory
from research.data.repository import bar_series, resolve_asset_id
from research.engine.execution_models import TouchFillExecutionModel
from research.engine.ledger import PortfolioLedger
from research.engine.simulation import SimulationEngine
from research.ideas.base import Idea
from research.ideas.simple_quoter import SimpleQuoterIdea
from research.marketdata.collect_cli import (
    add_collect_parser, add_inventory_parser, add_status_page_parser, add_watch_parser, run_collect, run_inventory,
    run_status_page, run_watch,
)
from research.marketdata.export import add_export_parser, run_export
from research.reporting.report import write_report
from research.timeutil import parse_date_ms as _parse_date_ms

IDEA_REGISTRY: dict[str, type[Idea]] = {
    "simple_quoter": SimpleQuoterIdea,
}


def _add_quoter_config_flags(parser: argparse.ArgumentParser, sweep: bool) -> None:
    parser.add_argument("--half-spread-bps", type=float, required=True)
    parser.add_argument("--quote-size", type=float, required=True)
    parser.add_argument("--inventory-skew-bps-per-unit", type=float, required=True)
    if sweep:
        parser.add_argument("--funding-skew-weights", type=lambda s: [float(x) for x in s.split(",")],
                             required=True)
    else:
        parser.add_argument("--funding-skew-weight", type=float, default=0.0)
    parser.add_argument("--funding-skew-bps-per-ann-pct", type=float, required=True)
    parser.add_argument("--max-inventory", type=float, required=True)
    parser.add_argument("--fee-bps", type=float, required=True)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="research.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)

    backfill_parser = subparsers.add_parser("backfill")
    backfill_parser.add_argument("--dex", required=True)
    backfill_parser.add_argument("--ticker", required=True)
    backfill_parser.add_argument("--start", required=True, help="inclusive start date, UTC (YYYY-MM-DD)")
    backfill_parser.add_argument("--end", required=True, help="exclusive end date, UTC (YYYY-MM-DD)")
    backfill_parser.add_argument("--interval", default="1h", choices=["1h"])  # Phase 1: hard error for anything else, per spec §10.7/§11.1

    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("--idea", required=True, choices=list(IDEA_REGISTRY))
    run_parser.add_argument("--dex", required=True)
    run_parser.add_argument("--ticker", required=True)
    run_parser.add_argument("--start", required=True, help="inclusive start date, UTC (YYYY-MM-DD)")
    run_parser.add_argument("--end", required=True, help="exclusive end date, UTC (YYYY-MM-DD)")
    run_parser.add_argument("--interval", default="1h", choices=["1h"])  # Phase 1: hard error for anything else, per spec §10.7/§11.1
    run_parser.add_argument("--out-dir", default="run_output")
    _add_quoter_config_flags(run_parser, sweep=False)

    sweep_parser = subparsers.add_parser("sweep")
    sweep_parser.add_argument("--idea", required=True, choices=list(IDEA_REGISTRY))
    sweep_parser.add_argument("--dex", required=True)
    sweep_parser.add_argument("--ticker", required=True)
    sweep_parser.add_argument("--start", required=True, help="inclusive start date, UTC (YYYY-MM-DD)")
    sweep_parser.add_argument("--end", required=True, help="exclusive end date, UTC (YYYY-MM-DD)")
    sweep_parser.add_argument("--interval", default="1h", choices=["1h"])  # Phase 1: hard error for anything else, per spec §10.7/§11.1
    sweep_parser.add_argument("--out-dir", default="run_output")
    _add_quoter_config_flags(sweep_parser, sweep=True)

    add_screen_parser(subparsers)
    add_collect_parser(subparsers)
    add_inventory_parser(subparsers)
    add_export_parser(subparsers)
    add_watch_parser(subparsers)
    add_status_page_parser(subparsers)

    return parser


def _run_one(args, funding_skew_weight: float, out_dir: str, session_factory) -> dict:
    session = session_factory()
    try:
        # No HyperliquidMarketClient needed here -- bar_series reads from
        # the reference DB only; an earlier draft instantiated one anyway
        # (opening an unused HTTP session) with nothing ever calling it.
        coin_id = resolve_asset_id(session, args.dex, args.ticker)
        if coin_id is None:
            raise SystemExit(f"{args.dex}:{args.ticker} not found -- run `backfill` first")

        start_ms, end_ms = _parse_date_ms(args.start), _parse_date_ms(args.end)
        bars = bar_series(session, args.dex, args.ticker, coin_id, start_ms, end_ms, args.interval)
        asset = f"{args.dex}:{args.ticker}"

        config = SimpleQuoterConfig(
            half_spread_bps=args.half_spread_bps, quote_size=args.quote_size,
            inventory_skew_bps_per_unit=args.inventory_skew_bps_per_unit,
            funding_skew_weight=funding_skew_weight,
            funding_skew_bps_per_ann_pct=args.funding_skew_bps_per_ann_pct,
            max_inventory=args.max_inventory, fee_bps=args.fee_bps,
        )
        idea = IDEA_REGISTRY[args.idea]()
        execution_model = TouchFillExecutionModel(fee_bps=config.fee_bps)
        ledger = PortfolioLedger()
        engine = SimulationEngine({asset: bars}, idea, execution_model, ledger, config)
        engine.run()

        return write_report(ledger.snapshot(asset), out_dir)
    finally:
        # `sweep` calls _run_one once per weight -- close this call's
        # session, but the session_factory (and its underlying engine/pool)
        # is created once by main() and reused across every call, not
        # rebuilt per weight.
        session.close()


def main(argv: list[str] | None = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.command == "screen":
        # Dispatched BEFORE any session factory exists: `--source api` must never touch a database.
        run_screen(args)
        return
    if args.command == "collect":
        # Also before the reference session factory: collect uses MARKET_DATA_DATABASE_URL, not REFERENCE_DATABASE_URL.
        run_collect(args)
        return
    if args.command == "inventory":
        run_inventory(args)
        return
    if args.command == "export":
        run_export(args)
        return
    if args.command in ("watch", "status-page"):   # file readers: no database, no session factory
        code = run_watch(args) if args.command == "watch" else run_status_page(args)
        if code:
            raise SystemExit(code)
        return
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # Created once and reused across every session this invocation opens --
    # `sweep` in particular calls _run_one once per swept weight, and
    # without a shared session_factory that would open N engines/pools
    # instead of reusing one.
    session_factory = make_session_factory()

    if args.command == "backfill":
        session = session_factory()
        try:
            client = HyperliquidMarketClient()
            start_ms, end_ms = _parse_date_ms(args.start), _parse_date_ms(args.end)
            funding_rows = backfill_funding(session, client, args.dex, args.ticker, start_ms, end_ms)
            candle_rows = backfill_candles(session, client, args.dex, args.ticker, start_ms, end_ms, args.interval)
            session.commit()
            print(f"backfilled {funding_rows} funding rows, {candle_rows} candle rows")
        finally:
            # Symmetric with _run_one's cleanup (run/sweep) -- harmless for
            # a single one-shot backfill call, but consistent is simpler
            # than explaining why one CLI path closes its session and
            # another doesn't.
            session.close()

    elif args.command == "run":
        out_dir = f"{args.out_dir}/{timestamp}"
        summary = _run_one(args, args.funding_skew_weight, out_dir, session_factory)
        print(f"wrote {out_dir}/  net_pnl_usd={summary['net_pnl_usd']}")

    elif args.command == "sweep":
        base_out_dir = f"{args.out_dir}/{timestamp}_sweep"
        comparison_rows = []
        for weight in args.funding_skew_weights:
            out_dir = f"{base_out_dir}/{weight}"
            summary = _run_one(args, weight, out_dir, session_factory)
            comparison_rows.append({"funding_skew_weight": weight, **summary})

        os.makedirs(base_out_dir, exist_ok=True)
        with open(f"{base_out_dir}/sweep_comparison.csv", "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(comparison_rows[0].keys()))
            writer.writeheader()
            writer.writerows(comparison_rows)
        print(f"wrote {base_out_dir}/sweep_comparison.csv")


if __name__ == "__main__":
    main()
