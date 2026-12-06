"""Hourly funding history (fundingHistory) into the `funding_rate` table, and the `backfill-funding` command.

Idempotent: rows are inserted ON CONFLICT DO NOTHING on (coin_id, server_time), so any range can be
re-synced safely. The collector reuses `fetch_funding_rows` and writes through its own BatchWriter."""

from __future__ import annotations

from sqlalchemy.dialects.postgresql import insert

from research import db
from research.cli_types import csv_list, utc_time
from research.data.funding_fetch import fetch_funding_paged
from research.data.hl_market_client import HyperliquidMarketClient
from research.marketdata.assets import UnavailableCoins, sync_perp_assets
from research.marketdata.coins import dex_of, is_spot, ticker_of
from research.marketdata.parsers import exchange_fixed
from research.marketdata.schema import FundingRate
from research.marketdata.selection import read_selection
from research.timeutil import now_ms, parse_time

INSERT_CHUNK_ROWS = 1000   # 4 bind parameters per row: far below PostgreSQL's 65535 per statement


def funding_client() -> HyperliquidMarketClient:
    """A REST client for funding history: weight-paced to half the info limit, so it shares the IP with the collector."""
    return HyperliquidMarketClient(max_retries=5, max_weight_per_min=600, timeout_s=90)


def funding_rows(records: list[dict], coin: str, coin_id: int) -> list[dict]:
    """API funding records to `funding_rate` rows (rate and premium at RATE_SCALE, float noise snapped)."""
    return [{"coin_id": coin_id, "server_time": int(r["time"]),
             "funding_rate": exchange_fixed(r["fundingRate"], coin, None, "funding_rate", "fundingRate"),
             "premium": exchange_fixed(r["premium"], coin, None, "premium", "premium")} for r in records]


def fetch_funding_rows(client, coin: str, coin_id: int, start_ms: int, end_ms: int) -> list[dict]:
    """`funding_rate` rows of one perp for [start_ms, end_ms] (inclusive), oldest first."""
    return funding_rows(fetch_funding_paged(client, dex_of(coin), ticker_of(coin), start_ms, end_ms), coin, coin_id)


def insert_funding_rows(session_factory, rows: list[dict]) -> int:
    """Insert ON CONFLICT DO NOTHING in one transaction; returns how many rows were new."""
    inserted = 0
    with session_factory() as session:
        for start in range(0, len(rows), INSERT_CHUNK_ROWS):
            statement = (insert(FundingRate).on_conflict_do_nothing().returning(FundingRate.id))
            inserted += len(session.execute(statement, rows[start:start + INSERT_CHUNK_ROWS]).all())
        session.commit()
    return inserted


def sync_funding(session_factory, client, coins: list[str], start_ms: int, end_ms: int) -> int:
    """Fetch and store the funding history of ``coins`` (native or HIP-3 perps) for [start_ms, end_ms];
    returns the rows that were new. Unknown or delisted coins raise UnavailableCoins before any fetch.
    One transaction per coin: an interrupted run keeps what it stored and a rerun continues."""
    with session_factory() as session:
        coin_ids = sync_perp_assets(session, client, coins, now_ms())
        session.commit()
    return sum(insert_funding_rows(session_factory, fetch_funding_rows(client, coin, coin_id, start_ms, end_ms))
               for coin, coin_id in coin_ids.items())


def add_backfill_funding_parser(subparsers) -> None:
    p = subparsers.add_parser("backfill-funding",
                              help="download hourly funding history of perps into MARKET_DATA_DATABASE_URL")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--coins", type=csv_list(what="coins"),
                       help="comma-separated perp names, case-sensitive; HIP-3 as dex:COIN (BTC,xyz:NVDA)")
    which.add_argument("--selection-file", metavar="PATH",
                       help="the coins of a collector's selection file (spot pairs have no funding and are skipped)")
    p.add_argument("--start", type=utc_time, required=True, metavar="YYYY-MM-DDTHH:MM", help="inclusive, UTC")
    p.add_argument("--end", type=utc_time, required=True, metavar="YYYY-MM-DDTHH:MM", help="exclusive, UTC")
    p.set_defaults(func=run_backfill_funding)


def _perps_to_sync(args) -> list[str]:
    if args.coins is not None:
        spot = [c for c in args.coins if is_spot(c)]
        if spot:
            raise SystemExit(f"spot pairs have no funding: {', '.join(spot)}")
        return args.coins
    try:
        coins = [row.coin for row in read_selection(args.selection_file)]
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    return [c for c in coins if not is_spot(c)]


def run_backfill_funding(args) -> None:
    start_ms, end_ms = parse_time(args.start), parse_time(args.end)
    if start_ms >= end_ms:
        raise SystemExit("--start must be before --end")
    coins = _perps_to_sync(args)
    url = db.market_database_url("backfill funding into")
    try:
        inserted = sync_funding(db.session_factory(url, connect_args=db.DB_CONNECT_ARGS), funding_client(), coins,
                                start_ms, end_ms - 1)
    except UnavailableCoins as exc:   # only a user-fixable input: any other error keeps its traceback
        raise SystemExit(str(exc)) from None
    print(f"stored {inserted} new funding rows for {len(coins)} coins")
