from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import UTC, datetime

from research.basis.screen_cli import add_screen_parser
from research.config import SimpleQuoterConfig
from research.data.backfill import backfill_candles
from research.data.hl_market_client import HyperliquidMarketClient
from research.data.reference_db import make_session_factory
from research.data.repository import bar_series, resolve_asset_id
from research.engine.execution_models import TouchFillExecutionModel
from research.engine.ledger import PortfolioLedger
from research.engine.simulation import SimulationEngine
from research.ideas.base import Idea
from research.ideas.simple_quoter import SimpleQuoterIdea
from research.marketdata.backup import add_backup_parser, add_restore_parser
from research.marketdata.collect_cli import add_collect_parser
from research.marketdata.export import add_export_parser
from research.marketdata.funding_sync import add_backfill_funding_parser
from research.marketdata.init_db import add_init_db_parser
from research.marketdata.viewer_cli import add_inventory_parser, add_status_page_parser, add_watch_parser
from research.perp_arb.ladder import add_arb_backtest_parser
from research.perp_arb.pairs import add_arb_pairs_parser
from research.reporting.report import write_report
from research.timeutil import parse_date_ms

IDEA_REGISTRY: dict[str, type[Idea]] = {
    "simple_quoter": SimpleQuoterIdea,
}
INTERVAL = "1h"   # shortcut: the only bar interval backfilled and simulated, upgrade when a strategy needs another

# Shown by `research.cli` and `research.cli help`. Each indented line is an example the README command table
# repeats (tests/research/test_cli.py keeps them equal). Plain ASCII: it must print in any Windows console.
QUICK_HELP = r"""research.cli: record and read Hyperliquid block-level market data

Collect
  python -m research.cli collect --coins BTC,ETH,SOL --hours 24
Funding
  python -m research.cli backfill-funding --coins BTC,xyz:NVDA --start 2026-11-01 --end 2026-11-26
Monitor
  python -m research.cli watch
  python -m research.cli inventory
  python -m research.cli status-page --host 100.64.0.1
Data (Python)
  python -c "from research.marketdata.data import load_bbo; print(load_bbo('BTC', '2026-11-13', '2026-11-14'))"
Export
  python -m research.cli export --run 17 --zip
Arbitrage research
  python -m research.cli arb-backtest --start 2023-05-12 --end 2026-12-06
  python -m research.cli arb-backtest --start 2023-05-12 --end 2026-12-06 --rates aave
  python -m research.cli arb-pairs
Backup
  python -m research.cli init-db
  python -m research.cli backup --out E:\backups
  python -m research.cli restore --from E:\backups\hl_general_2026-11-22T1830Z.dump

`<command> -h` for all options. Research backtests: backfill, run, sweep, screen. Docs: README.md"""


def _add_window_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dex", required=True)
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--start", required=True, help="inclusive start date, UTC (YYYY-MM-DD)")
    parser.add_argument("--end", required=True, help="exclusive end date, UTC (YYYY-MM-DD)")


def _add_quoter_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--idea", required=True, choices=list(IDEA_REGISTRY))
    _add_window_flags(parser)
    parser.add_argument("--out-dir", default="run_output")
    parser.add_argument("--half-spread-bps", type=float, required=True)
    parser.add_argument("--quote-size", type=float, required=True)
    parser.add_argument("--inventory-skew-bps-per-unit", type=float, required=True)
    parser.add_argument("--funding-skew-bps-per-ann-pct", type=float, required=True)
    parser.add_argument("--max-inventory", type=float, required=True)
    parser.add_argument("--fee-bps", type=float, required=True)


def add_backfill_parser(subparsers) -> None:
    p = subparsers.add_parser("backfill", help="download candles of one market into the reference DB (funding: backfill-funding)")
    _add_window_flags(p)
    p.set_defaults(func=run_backfill)


def add_run_parser(subparsers) -> None:
    p = subparsers.add_parser("run", help="simulate one idea over a window and write its report")
    _add_quoter_flags(p)
    p.add_argument("--funding-skew-weight", type=float, default=0.0)
    p.set_defaults(func=run_run)


def add_sweep_parser(subparsers) -> None:
    p = subparsers.add_parser("sweep", help="simulate one idea once per funding skew weight")
    _add_quoter_flags(p)
    p.add_argument("--funding-skew-weights", type=lambda s: [float(x) for x in s.split(",")], required=True,
                   help="comma-separated funding skew weights, e.g. 0,0.5,1")
    p.set_defaults(func=run_sweep)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="research.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for add_parser in (add_backfill_parser, add_run_parser, add_sweep_parser, add_screen_parser, add_collect_parser,
                       add_backfill_funding_parser, add_export_parser, add_inventory_parser, add_watch_parser,
                       add_status_page_parser, add_init_db_parser, add_backup_parser, add_restore_parser, add_arb_backtest_parser,
                       add_arb_pairs_parser):
        add_parser(subparsers)
    return parser


def _run_one(args, funding_skew_weight: float, out_dir: str, session_factory) -> dict:
    session = session_factory()
    try:
        coin_id = resolve_asset_id(session, args.dex, args.ticker)
        if coin_id is None:
            raise SystemExit(f"{args.dex}:{args.ticker} not found -- run `backfill` first")

        bars = bar_series(session, args.dex, args.ticker, coin_id, parse_date_ms(args.start),
                          parse_date_ms(args.end), INTERVAL)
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
        session.close()


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def run_backfill(args) -> None:
    session = make_session_factory()()
    try:
        client = HyperliquidMarketClient()
        start_ms, end_ms = parse_date_ms(args.start), parse_date_ms(args.end)
        candle_rows = backfill_candles(session, client, args.dex, args.ticker, start_ms, end_ms, INTERVAL)
        session.commit()
        print(f"backfilled {candle_rows} candle rows")
    finally:
        session.close()


def run_run(args) -> None:
    out_dir = f"{args.out_dir}/{_timestamp()}"
    summary = _run_one(args, args.funding_skew_weight, out_dir, make_session_factory())
    print(f"wrote {out_dir}/  net_pnl_usd={summary['net_pnl_usd']}")


def run_sweep(args) -> None:
    session_factory = make_session_factory()   # one engine and pool shared by every weight
    base_out_dir = f"{args.out_dir}/{_timestamp()}_sweep"
    rows = []
    for weight in args.funding_skew_weights:
        summary = _run_one(args, weight, f"{base_out_dir}/{weight}", session_factory)
        rows.append({"funding_skew_weight": weight, **summary})

    os.makedirs(base_out_dir, exist_ok=True)
    with open(f"{base_out_dir}/sweep_comparison.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f"wrote {base_out_dir}/sweep_comparison.csv")


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv in ([], ["help"]):
        print(QUICK_HELP)
        return
    args = build_arg_parser().parse_args(argv)
    code = args.func(args)
    if isinstance(code, int) and code:   # a command may return its exit code (the viewers do)
        raise SystemExit(code)


if __name__ == "__main__":
    main()
