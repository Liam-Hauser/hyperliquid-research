# hyperliquid_general

A research/backtesting platform for trading ideas on Hyperliquid perps —
market making first, others later. Read-only against Hyperliquid; writes
only to a shared TimescaleDB reference database. This repo does **not**
place orders or run anything live.

See `docs/superpowers/specs/2026-09-10-research-platform-design.md` for
the full design: the `research/` package layout, the `Idea`/
`ExecutionModel`/`SimulationEngine` architecture, the data layer, and the
first concrete deliverable (a funding-aware market-making quoter, tested
on low-volatility/high-funding tickers like `BIRD-USDC`).

## Status

Phase 1 is implemented: the `research/` package (domain model, simulation
engine, data layer, and a `backfill`/`run`/`sweep` CLI) exists and is
tested. This is a backtesting research tool — it hasn't yet been run
against real data to produce any live results. This repo previously
contained a live cross-dex funding-arbitrage trading bot; that code has
been removed in favor of a research-only focus — see git history if you
need to reference it.

## Setup

```
py -3.13 -m venv .venv
./.venv/Scripts/pip install -r requirements-dev.txt
```

Copy `.env.example` to `.env` and fill in `REFERENCE_DATABASE_URL` (the
shared TimescaleDB instance `research/` reads from and writes new
tables into — see the design spec's §10 for exactly which tables are
reused as-is vs. newly added).

Optionally, set `RESEARCH_TEST_DATABASE_URL` to a dedicated, disposable
`research_test` database (never the shared reference database) if you
want to run the DB-integration tests (`tests/research/data/`,
`tests/research/test_golden_path.py`). One-time bootstrap:

**Warning:** every `alembic_research` command MUST include `-x db_url=...`
pointing at `research_test` (or whichever test database you intend).
Omitting it silently falls back to `REFERENCE_DATABASE_URL` — the shared
reference database other systems depend on.

```
createdb research_test
./.venv/Scripts/python -m scripts.bootstrap_research_test_assets
./.venv/Scripts/python -m alembic -c alembic_research/alembic_research.ini -x db_url=<research_test URL> upgrade head
```

(If you copy `<research_test URL>` from `$RESEARCH_TEST_DATABASE_URL`,
note that bash-style `$VAR` expansion does not work as-is in PowerShell —
substitute the literal URL, or use PowerShell's own
`$env:RESEARCH_TEST_DATABASE_URL` instead.)

The rest of the test suite runs without this — those tests just skip.

## Usage

The CLI has three subcommands: `backfill` (pull funding/candle history
from Hyperliquid into the reference DB), `run` (simulate one Idea/config
over a date range), and `sweep` (run the same Idea over a set of
funding-skew weights and write a comparison CSV). See
`docs/superpowers/specs/2026-09-10-research-platform-design.md` for full
detail on the CLI, the `Idea`/`ExecutionModel`/`SimulationEngine`
architecture, and the data layer.

```
python -m research.cli backfill --dex para --ticker BIRD --start 2026-01-01 --end 2026-03-01
python -m research.cli run --idea simple_quoter --dex para --ticker BIRD --start 2026-01-01 --end 2026-03-01 --half-spread-bps 5 --quote-size 10 --inventory-skew-bps-per-unit 0.5 --funding-skew-bps-per-ann-pct 2 --max-inventory 50 --fee-bps 2.5
python -m research.cli sweep --idea simple_quoter --dex para --ticker BIRD --start 2026-01-01 --end 2026-03-01 --half-spread-bps 5 --quote-size 10 --inventory-skew-bps-per-unit 0.5 --funding-skew-weights 0,0.25,0.5,0.75,1 --funding-skew-bps-per-ann-pct 2 --max-inventory 50 --fee-bps 2.5
```

`run` and `sweep` write their output to `run_output/<timestamp>/`.

## Personal trade history (fills, orders, funding, ledger)

`scripts/fetch_hl_data.py` downloads your own account history from Hyperliquid's
public `/info` API. Read-only, and only the public wallet address is needed
(`HYPERLIQUID_ACCOUNT_ADDRESS` in `.env`; the private key is never read).

```
./.venv/Scripts/python scripts/fetch_hl_data.py                  # writes data/trades/hl_data/*.csv|json
./.venv/Scripts/python scripts/fetch_hl_data.py --start 2026-01-01
```

`data/trades/` is git-ignored (`trade_history.csv` is the UI export; `hl_data/` is the API
download). API caps: latest 10,000 fills and latest 2,000 orders only, so re-run periodically
to keep older history. UI-export timestamps are Europe/Amsterdam local time (UTC+1 in winter, UTC+2 in summer); API timestamps are UTC.

## Cross-venue basis screener

Finds price gaps between listings of the same underlying on different HIP-3 dexes and measures them around the weekly US closure (lag-safe entry, mid-week placebo, bootstrap intervals). See `docs/superpowers/specs/2026-09-25-basis-screener-design.md`.

```
python -m research.cli screen --start 2026-01-01 --end 2026-09-26 --universe all --fills-csv data/trades/hl_data/fills.csv
```

The default `--source api` reads the public info API into memory and never touches a database. `--source db` backfills candles into a database and therefore **writes to it**; it refuses to run without `--confirm-db-write`. The API keeps only about the last 5,000 hourly bars per market, so each run saves the candles it used under `candles/` and flags legs whose history was cut off (`legs.csv`). Output goes to `screen_output/<timestamp>/` (git-ignored) with a verbatim disclaimer in `summary.json` and `DISCLAIMER.txt`.

Run the offline tests without touching any database:

```
./.venv/Scripts/python -m pytest tests --ignore=tests/research/data/test_backfill.py --ignore=tests/research/data/test_repository.py --ignore=tests/research/test_golden_path.py -q
```

## Running the test suite

```
./.venv/Scripts/python -m pytest tests --ignore=tests/research/data/test_backfill.py --ignore=tests/research/data/test_repository.py --ignore=tests/research/test_golden_path.py -q
```

A bare `pytest -q` also runs the database integration tests (`test_backfill.py`, `test_repository.py`, `test_golden_path.py`) against the database named by `RESEARCH_TEST_DATABASE_URL` in `.env`; run those only deliberately, against `research_test`.
