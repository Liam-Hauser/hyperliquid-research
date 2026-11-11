"""`python -m research.cli collect ...` : argument parsing, safety guards and wiring for one collection run.

Single responsibility: turn CLI arguments plus MARKET_DATA_DATABASE_URL into a configured
`MarketDataCollector` (session factory, market client, logging, quarantine and spill files) and run it.
All collection logic lives in `research.marketdata.collector`."""

from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import sessionmaker

from research.data.hl_market_client import HyperliquidMarketClient
from research.marketdata.collector import MarketDataCollector
from research.marketdata.parsers import DATA_CHANNELS

load_dotenv()  # at import (like research.data.reference_db), so tests that unset the env var stay unset

DB_URL_ENV = "MARKET_DATA_DATABASE_URL"
# Databases that belong to other systems or are test databases: never collect into these.
DENIED_DATABASES = frozenset({
    "mm_test", "mm_test_pytest", "research_test", "perp_pairs", "perp_pairs_test", "hl_general_test",
})
# Sanity cap on --hours: one week.
MAX_HOURS = 168.0
LOG_FORMAT = "%(asctime)sZ %(levelname)s %(name)s [%(threadName)s] %(message)s"

logger = logging.getLogger(__name__)


def _coin_list(value: str) -> list[str]:
    coins = list(dict.fromkeys(c.strip() for c in value.split(",") if c.strip()))  # dedupe, keep order
    if not coins:
        raise argparse.ArgumentTypeError("expected a comma-separated list of coins, e.g. BTC,ETH")
    return coins


def _channel_list(value: str) -> list[str]:
    channels = list(dict.fromkeys(c.strip() for c in value.split(",") if c.strip()))  # dedupe, keep order
    if not channels:
        raise argparse.ArgumentTypeError("expected a comma-separated list of channels")
    bad = [c for c in channels if c not in DATA_CHANNELS]
    if bad:
        raise argparse.ArgumentTypeError(
            f"unsupported channel(s): {', '.join(bad)} (supported: {', '.join(DATA_CHANNELS)})")
    return channels


def _hours(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not math.isfinite(number) or not number > 0:
        raise argparse.ArgumentTypeError(f"must be a finite number > 0, got {value}")
    if number > MAX_HOURS:
        raise argparse.ArgumentTypeError(
            f"must be at most {MAX_HOURS:g} (one week), got {value}; start a new run instead")
    return number


def add_collect_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "collect", help="collect block-level BBO + trades into MARKET_DATA_DATABASE_URL (hl_general)")
    p.add_argument("--coins", required=True, type=_coin_list,
                   help="comma-separated native perp names, exact and case-sensitive (e.g. BTC,ETH,kPEPE)")
    p.add_argument("--hours", required=True, type=_hours,
                   help=f"how long to collect (hours, > 0, at most {MAX_HOURS:g})")
    p.add_argument("--channels", default=list(DATA_CHANNELS), type=_channel_list,
                   help=f"comma-separated subset of {','.join(DATA_CHANNELS)} (default: all)")


def _database_url() -> str:
    url = os.environ.get(DB_URL_ENV)
    if not url:
        raise SystemExit(f"{DB_URL_ENV} is not set; point it at the hl_general database (see README)")
    try:
        database = make_url(url).database
    except ArgumentError:
        raise SystemExit(f"{DB_URL_ENV} is not a valid database URL") from None
    if not database:
        raise SystemExit(f"{DB_URL_ENV} names no database; it must end in /hl_general (see README)")
    if database in DENIED_DATABASES:
        raise SystemExit(f"refusing to collect into database {database!r} ({DB_URL_ENV}); "
                         f"it is on the deny-list {sorted(DENIED_DATABASES)}")
    return url


def _setup_logging(log_path: Path) -> list[logging.Handler]:
    formatter = logging.Formatter(LOG_FORMAT)
    formatter.converter = time.gmtime
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr), logging.FileHandler(log_path, encoding="utf-8")]
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    return handlers


def run_collect(args, log_dir: str | Path = "logs") -> int:
    url = _database_url()   # fail before creating any file, engine or connection
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers = _setup_logging(log_dir / f"collect_{stamp}.log")
    try:
        session_factory = sessionmaker(bind=create_engine(url, pool_pre_ping=True), expire_on_commit=False)
        collector = MarketDataCollector(
            args.coins, args.channels, session_factory,
            HyperliquidMarketClient(max_retries=5, min_interval_s=0.2),
            duration_s=args.hours * 3600,
            quarantine_path=log_dir / f"quarantine_{stamp}.jsonl",
            spill_path=log_dir / f"unwritten_{stamp}.jsonl",
        )
        run_id = collector.run()
    except BaseException:
        logger.exception("collect failed")  # startup or top-level crash lands in the log file too
        raise
    finally:
        root = logging.getLogger()
        for handler in handlers:
            root.removeHandler(handler)
            handler.close()
    print(f"run_id={run_id}", flush=True)
    return run_id
