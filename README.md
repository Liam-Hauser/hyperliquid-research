# Hyperliquid research

[![tests](https://github.com/Liam-Hauser/hyperliquid-research/actions/workflows/tests.yml/badge.svg)](https://github.com/Liam-Hauser/hyperliquid-research/actions/workflows/tests.yml)

Market-microstructure data and research tooling for [Hyperliquid](https://hyperliquid.xyz), built as the groundwork
for market-making research (GLFT-style optimal quoting). Python, pandas, PostgreSQL/TimescaleDB. Read-only against the
exchange: public data, no keys, never places orders.

## What is in here

- **Block-level market-data collector** (`research/marketdata/`). Records every best bid/offer change and every trade of
  up to 300 perps and spot pairs per process from Hyperliquid's websocket, plus the oracle/mark/funding context of chosen
  perps and their settled hourly funding. Prices and sizes are stored as exact integers (1e-8 fixed point, parsed from
  the exchange's decimal strings, never through float). Every connection is recorded, so gaps are explicit data rather
  than silent holes. Built to run unattended for weeks: restarts continue the same campaign, a disk guard stops cleanly
  before the disk fills, sleep is detected, and a terminal dashboard and a read-only status page show its state.
- **Research read API** (`research/marketdata/data.py`). The same pandas frames from the database or from an exported
  Parquet folder: `load_bbo`, `load_trades`, `load_asset_ctx`, `load_funding`, `load_coverage`, `load_gaps`,
  `with_mid_before`.
- **Perp-vs-spot arbitrage backtester** (`research/perp_arb/`). Asks whether the random-maturity arbitrage of He, Manela,
  Ross and von Wachter, *Fundamentals of Perpetual Futures* (arXiv:2212.06888), is tradable on Hyperliquid. It re-derives
  the no-arbitrage band for Hyperliquid's funding rule (the rule itself verified to 5e-11 against 30 days of published
  funding) and reports every cell of a realism ladder: L0 paper-ideal, L1 with fees and fee tiers, L2 with hourly spot
  and perp closes and an assumed spread (neither leg's order book is collected yet). Risk figures use long-run (autocorrelation-robust) variance and block-bootstrap intervals (`research/stats.py`).
- **Cross-venue basis screener** (`research/basis/`). Tests for a weekend basis between perps on the same underlying
  listed on different HIP-3 dexes, around the US weekly market closure, with a placebo window and bootstrap intervals.

## Results so far

**The perpetual-futures arbitrage pays on paper and is almost entirely eaten by taker fees.** Annual return at 1×
leverage with the paper's interest rate (the daily Aave stablecoin borrow rate), for the predefined report cell of
each level (lowest fee tier, taker on both legs, entry at the no-arbitrage band, exit at zero premium). No cell was
picked after the fact: this is the cell the backtester reports for every coin. Data to 2026-12-06; out of sample from
2025-06-01.

| Level (trades in brackets) | BTC | ETH | SOL | HYPE | ZEC |
| --- | --- | --- | --- | --- | --- |
| L0 paper-ideal (no fees), full period | 4.57 % | 5.36 % | 8.06 %† | 12.19 % | 12.20 %† |
| L1 with fees, full period | 0.68 % (8) | 0.22 % (5) | 1.67 % (9) | 2.37 % (38) | 2.55 %† (15) |
| L1 with fees, out of sample | −0.07 % (1) | 0.00 % (1) | 0.51 % (1) | 0.54 % (6) | as full |
| L2 trades in the last ~7 months, assumed half-spread 0–5 bp | 0 | 0 | 0 | 0–2 | 0–2 |

L0 is in a position 86–100 % of hours with a Sharpe ratio of 6.8–10.0 (iid variance), but that is the paper's
frictionless trade on an hourly average premium. Once a round trip costs taker fees, the premium leaves the
no-arbitrage band only 5 to 38 times per coin over the whole period, and capital sits idle 82–98 % of the time.
Full periods start 2023-05-12, except HYPE (2024-12)
and ZEC (2025-10, so all of ZEC is out of sample). † returns conditional on survival: at least one trade's worst
adverse move exceeded the perp leg's liquidation distance. Reproduce with the collected funding history in the
database (`backfill-funding`) in about 30 min; the report folder holds all 11.8 M cells, leverages and rates:
`python -m research.cli arb-backtest --start 2023-05-12 --end 2026-12-17 --rates interest,aave,0%,5%,10%,15%`.

- **The collector has been collecting since November 2026** (one campaign of many runs, restarts included) on 210
  perps under a $1M daily volume, storing about 32 GB in its first 13 days. In its acceptance test an abrupt websocket
  drop was detected in 25 ms and the connection was back in 1.75 s; the 72 trades the exchange re-sent on reconnect
  were deduplicated, and no row was left unattributed.
- **Holding a cross-dex basis through the US weekend closure is not an edge, on hourly data (a negative result).**
  The one pair with enough history (`mkts:US500` vs `xyz:SP500`, 12 weekends, Jul–Sep 2026) has a median net return of
  −5.9 bps (95 % interval −16.5 to −0.5) and no excess over a Tuesday placebo (−1.0 bps, interval −13.7 to +2.9); all
  90 entry/exit timings tested are negative. Run on 2026-09-26 from the public API:
  `python -m research.cli screen --start 2026-03-02 --end 2026-09-26 --universe live` (the API keeps about 5,000 hourly
  bars, so a later run covers a later window).
- **The backtester's full default grid** (5 coins × ~31k hours, every ladder level, 9.85 M result rows) went from about
  2 h on one core (and a 25 GB memory blow-up with two workers) to 9.8 min on two workers at 0.38 GB peak memory:
  streaming columnar results to Parquet unit by unit bounded the memory, and profiling-driven passes (FFT
  autocovariances, every leverage of a coin at once) cut the time.

## Design

Each component has a design document written before it was built:
[collector](docs/superpowers/specs/2026-11-11-block-market-data-collector-design.md),
[long unattended runs](docs/superpowers/specs/2026-11-12-long-unattended-runs-design.md),
[oracle and funding collection](docs/superpowers/specs/2026-11-26-oracle-and-funding-collection-design.md),
[arbitrage backtester](docs/superpowers/specs/2026-12-06-random-maturity-arb-backtester-design.md),
[its performance work](docs/superpowers/specs/2026-12-07-arb-ladder-performance-design.md),
[basis screener](docs/superpowers/specs/2026-09-25-basis-screener-design.md),
[research platform](docs/superpowers/specs/2026-09-10-research-platform-design.md),
[lean core refactor](docs/superpowers/specs/2026-11-13-lean-core-and-research-data-design.md).

Principles that run through the code: exact integer prices and sizes, UTC epoch-millisecond times, and gaps as
first-class data. Commands that write refuse the databases of other projects and the test database (a deny-list in
`research/db.py`), and tests use only a disposable test database. Backtests are reproducible: golden runs are pinned
in the tests. There are about 1,400 tests: unit tests, integration tests against a disposable database, and opt-in
live-API and performance tests.

This repository is a filtered mirror of a private working repository, generated by
[`scripts/publish_public.py`](scripts/publish_public.py). Its history starts when the project became research-only,
leaves out server-operations tooling and working notes, redacts a few machine details and drops session links from
commit messages; the code and the commits are otherwise as written. Commits written with an AI coding assistant
under my direction say so in a `Co-Authored-By` line.

## Quick start

Quick help in the terminal: `python -m research.cli` (cheat sheet), `python -m research.cli <command> -h` (all options).
The test suite needs no database: tests that need one skip without it.

Commands assume the venv is active (Windows `.venv\Scripts\activate`, macOS/Linux `source .venv/bin/activate`) and run
from the repo root. Everything except the server scripts (`scripts/*.ps1`) runs on Windows, macOS and Linux.

**1. Install**

```
py -3.13 -m venv .venv            # macOS/Linux: python3.13 -m venv .venv
```

Activate it, then:

```
python -m pip install -r requirements-dev.txt -c constraints.txt
```

**2. `.env` and databases.** PostgreSQL 17 with the TimescaleDB extension (on PostgreSQL 17.12 or newer,
every scheduled job of TimescaleDB before 2.32.1 fails, so nothing is compressed). Copy `.env.example` to `.env` and set
`MARKET_DATA_DATABASE_URL` (`hl_general`, the collection database) and `MARKET_DATA_TEST_DATABASE_URL`
(`hl_general_test`, tests only: they delete every row of it). The collector refuses a missing URL and the
other-system or test databases it must never touch. Then create both databases and build their tables:

```
python -m research.cli init-db
```

It can be repeated: a database that already has tables is checked, never changed. The tables come from this repo's
baseline migration (`alembic_marketdata/`).

The baseline equals the schema of a separate, private schema repository (`market_making_hyperliquid`), which the
owner's own databases are migrated with; a test builds both and compares them object by object, and the baseline
refuses a database that chain already manages.

**3. First collection** (30 minutes, live dashboard; Ctrl+C once stops it cleanly). Coin names are exact and
case-sensitive (`kPEPE`), HIP-3 perps carry their dex (`xyz:NVDA`); a wrong name fails before anything is recorded.

```
python -m research.cli collect --coins BTC,ETH --hours 0.5
```

**4. Watch it** (second terminal, or over SSH; marked STALE when the status file is older than 10 s). Keys: arrows
scroll, `i` opens the data overview, Ctrl+C quits.

```
python -m research.cli watch
```

**5. See what the database holds** (read-only, safe while a collector runs):

```
python -m research.cli inventory
```

**6. Export a run** to Parquet + CSV + a README, for someone without this database. A run that is still collecting
gives a snapshot of everything up to about a minute ago (the CLI prints the cutoff; export again later for more):

```
python -m research.cli export --run 17 --zip
```

**7. Load data in Python** (times UTC, `[start, end)`):

```python
from research.marketdata.data import load_bbo, load_trades, with_mid_before
bbo = load_bbo("BTC", "2026-11-13", "2026-11-14")
trades = with_mid_before(load_trades("BTC", "2026-11-13", "2026-11-14"), bbo)
```

## Command reference

Every example starts with `python -m research.cli`.

| Command | What it does | Flags people use | Example |
| --- | --- | --- | --- |
| `collect` | Records BBO and trades into the database | `--coins` or `--by-volume N`; `--hours` or `--until`; `--selection-file`; `--min-free-gb`; `--channels`; `--ctx-coins`; `--no-dashboard` | `collect --coins BTC,ETH,SOL --hours 24` |
| `backfill-funding` | Downloads hourly funding history of perps into the market-data database (safe to repeat) | `--coins` or `--selection-file`; `--start`, `--end` (exclusive) | `backfill-funding --coins BTC,xyz:NVDA --start 2026-11-01 --end 2026-11-26` |
| `watch` | Live dashboard of a running collector, drawn from its status file | `--status-file` | `watch` |
| `inventory` | Per coin: rows, first/last time, gaps, hourly timeline | none | `inventory` |
| `status-page` | Read-only web page of the same status file, for a phone (loopback or Tailscale address only) | `--host`, `--port` | `status-page --host 100.64.0.1` |
| `export` | Writes a run, or a time range across runs, to Parquet + CSV | `--run N` or `--start`/`--end`; `--coins`; `--zip`; `--out` | `export --run 17 --zip` |
| `arb-backtest` | Perp vs Hyperliquid spot arbitrage backtest: every cell of the realism ladder (L0 paper-ideal, L1 fees, L2 hourly closes plus an assumed spread) to `arb_output/<UTC time>/`; reads only ([spec](docs/superpowers/specs/2026-12-06-random-maturity-arb-backtester-design.md)) | `--coins` (default BTC,ETH,SOL,HYPE,ZEC), `--thin`; `--start`, `--end`; `--levels`; `--rates aave` (the paper's interest rate) or `--rates 5%,10%`; `--rate-csv`; `--allow-short-spot --borrow-annual-pct`; `--source`; `--workers` | `arb-backtest --start 2023-05-12 --end 2026-12-06`<br>`arb-backtest --start 2023-05-12 --end 2026-12-06 --rates aave` |
| `arb-pairs` | Every native perp vs Hyperliquid spot pair candidate (base token matches and spot mid within 1 % of the perp mid, flagged `within_band`; curated pairs are always listed, even outside the band) with both 24 h volumes, deviation, spot age and `in_curated`; non-USDC quotes are listed and marked in `quote`; reads only; promoting a candidate is an edit to `SPOT_PAIRS` | `--csv` | `arb-pairs` |
| `init-db` | Creates the databases named in `.env` if missing and builds the tables in an empty one | | `init-db` |
| `backup` | Dumps the whole database to one file (works while a collector runs) | `--out DIR` (default `backups/`); `--keep N` deletes all but the N newest dumps afterwards | `backup --out E:\backups` |
| `restore` | Loads a dump into an empty database | `--from FILE`; `--replace <database name>` | `restore --from E:\backups\hl_general_2026-11-22T1830Z.dump` |
| `backfill` | Downloads candles of one market into the reference database (funding: `backfill-funding`) | `--dex`, `--ticker`, `--start`, `--end` | `backfill --dex para --ticker BIRD --start 2026-01-01 --end 2026-03-01` |
| `run` | Simulates one idea over a window, writes a report to `run_output/` | all quoter flags are required, see `run -h` | `run -h` |
| `sweep` | Simulates one idea once per funding-skew weight, writes a comparison CSV | `--funding-skew-weights 0,0.5,1` | `sweep -h` |
| `screen` | Cross-venue basis screener around the weekly US closure ([spec](docs/superpowers/specs/2026-09-25-basis-screener-design.md)) | `--start`, `--end`, `--universe`, `--source` | `screen --start 2026-01-01 --end 2026-09-26 --universe all` |

- `collect` takes exactly one of `--coins`/`--by-volume` and exactly one of `--hours` (> 0, at most 744) or `--until
  YYYY-MM-DDTHH:MM` (UTC unless it has an offset). `--by-volume` picks N perps spread evenly in log 24 h volume
  (`--universe`, `--min-volume`, `--max-volume`, `--exclude` refine it). A restart with the same `--until` and
  `--selection-file` continues the same campaign with the same coins.
- `collect` records three channels (`--channels`, default all): `bbo`, `trades`, and `activeAssetCtx`, the perps'
  oracle price, mark price, mid, impact prices, premium, funding rate and open interest (a row only when a field
  changed; the first message of a connection is always stored, as `seed`). `--ctx-coins BTC,ETH` limits the ctx channel
  to those perps (each must be a perp of the run; default: every perp; spot pairs never have ctx). Ctx costs disk,
  about one row per second per busy coin: choose the coins on purpose. The collector also fetches each perp's
  settled hourly funding every hour (`load_funding`); `backfill-funding` fills the history before the first run.
- `export` takes the rows of every run overlapping `[start, end)`; the time between runs counts as a gap. When a run is
  still collecting, the export stops at a cutoff a minute before its newest stored row (printed, and in the export's
  README) and `coverage.csv` ends there; an `--end` in the future is fine. Export again later for more.
- `backup` prints which `pg_dump` made the file; the machine that restores it needs that PostgreSQL major or newer.
  `restore` goes into an empty database (`createdb` it first); `--replace <name>` wipes a database that already has
  the schema and is refused while anything else, such as a collector, is connected.
- `backfill`, `run`, `sweep` and `screen --source db` use `REFERENCE_DATABASE_URL`, the older research database
  ([design](docs/superpowers/specs/2026-09-10-research-platform-design.md)); it holds candles only: `run` and `sweep`
  read funding from the market-data database (`load_funding`; fill it with `backfill-funding`); `screen --source db` writes to it and
  needs `--confirm-db-write`.

```
python -m research.cli run --idea simple_quoter --dex para --ticker BIRD --start 2026-01-01 --end 2026-03-01 --half-spread-bps 5 --quote-size 10 --inventory-skew-bps-per-unit 0.5 --funding-skew-bps-per-ann-pct 2 --max-inventory 50 --fee-bps 2.5
```

## Research data API

`research.marketdata.data`, all with `source=None` (the database in `MARKET_DATA_DATABASE_URL`) or
`source="export/run_17"` (an unzipped export folder; same frames):

| Function | Returns |
| --- | --- |
| `load_bbo(coins, start, end)` | Every best bid/offer change: `time`, `coin`, `bid_px`, `bid_sz`, `ask_px`, `ask_sz`, `mid`, `spread`, `seed`, ... |
| `load_trades(coins, start, end)` | Every trade: `time`, `coin`, `tid`, `side`, `px`, `sz`, `replay`, ... |
| `load_asset_ctx(coins, start, end)` | Perps' oracle/mark/funding context changes: `recv_time` (our receive time; the stream has no exchange time), `coin`, `oracle_px`, `mark_px`, `premium`, `funding`, `open_interest`, `seed`, ... |
| `load_funding(coins, start, end)` | Settled hourly funding rates: `time` (exchange settlement), `coin`, `funding_rate`, `premium` |
| `load_coverage(coins, start, end)` | When each coin and channel (`bbo`, `trades`, `activeAssetCtx`) was being collected |
| `load_gaps(coins, start, end)` | The complement: when nothing was collected |
| `with_mid_before(trades, bbo)` | `trades` plus `mid_before` and `dist = px - mid_before` (pre-trade mid, same connection) |

```python
from research.marketdata.data import load_bbo, load_gaps
bbo = load_bbo(["BTC", "ETH"], "2026-11-13", "2026-11-14")                      # from the database
bbo = load_bbo("BTC", "2026-11-13", "2026-11-14", source="export/run_17")       # from an export folder
gaps = load_gaps("BTC", "2026-11-13", "2026-11-14")
```

The arbitrage backtester has the same plain-Python entry: `research.perp_arb.ladder.run_ladder(coins, start, end, config, out_dir=..., source=...)` writes the report folder that `arb-backtest` writes (`ladder.parquet`, `trades.csv`, `hourly.parquet`, `frames/`, `summary.json`; each unit is written as it finishes, so memory does not grow with the grid; `summary.json`'s `resources` records the run's wall time and peak memory) and returns its small tables. The full default grid's ladder has millions of rows (9.85M for 5 coins x 31k hours: ~3.6 GB as one pandas frame at 364 bytes a row, more while it is read): read slices with `load_ladder(out_dir, columns=[...], filters=[("coin", "==", "BTC"), ("period", "==", "full")])` or duckdb `SELECT ... FROM 'arb_output/<time>/ladder.parquet' WHERE ...`, not the whole file. Reading the ladder: a row with `returns_conditional_on_survival` True had a trade whose worst adverse move went beyond the perp leg's liquidation distance, so its returns assume that trade survived; leverages above a coin's `maxLeverage` are listed as not run; `ann_vol`/`sharpe` treat hours as iid, `ann_vol_lr`/`sharpe_lr` use the long-run (autocorrelation-aware) variance.

From a shell:

```
python -c "from research.marketdata.data import load_bbo; print(load_bbo('BTC', '2026-11-13', '2026-11-14'))"
```

Read these before estimating anything:

- **BBO is change-only.** A quiet book has no rows; carry the last row forward, and keep the last of rows sharing a `time`:
  `bbo.drop_duplicates("time", keep="last").set_index("time").reindex(grid, method="ffill")`.
- **`seed`** marks the starting-book row taken on every (re)connect (the exchange sends nothing on subscribe). It is not a change: drop it when counting changes.
- **`replay`** marks trades the exchange re-sent on subscribe, some from inside a gap. Drop them, or the gap, from your sample.
- **`stable` and `usdc_rate`**: coins on a dex that settles in USDH, USDE or USDT0 are priced in that stablecoin. Stored prices are never converted; `px * usdc_rate` is the USDC price (NaN when the pair was not collected).
- **Gaps are real.** Nothing was received in them; never carry book state across one (`load_gaps`).
- **`mid_at_recv` in the raw `trades` table can already include the trade.** Use `with_mid_before` instead.

## Running unattended

- `collect --until <time> --selection-file selection.csv` survives restarts: a restart with the same flags continues the same campaign with the same coins.
- The collection server's own tooling (a restart supervisor, a boot task, a health check and the setup runbook) is not part of this repository.

### Limits and exit codes

- At most 300 coins per collector: Hyperliquid allows 1000 websocket subscriptions per IP (3 per coin) and about 2,000 client messages per minute, and each reconnect sends about 4 per coin.
- One collector per machine (an OS lock; a second `collect` refuses to start).
- Free disk is checked on every status tick: a warning below 20 GB, a clean stop (exit code 4) below 5 GB; `--min-free-gb` moves the stop level (the warning follows at four times it).
- Rows are committed every 2 s, so a power cut can lose the last 2 s; Ctrl+C and a normal end lose nothing.
- Exit codes: 0 normal end, 2 usage error, 3 configuration error (needs a person; an empty API answer also gives 3), 4 disk guard. A run a crash left open is closed at the next start at its last stored row.
- Typical cost: 8 liquid perps use about 3% of one core and 70-100 MB; 150 perps about 9%. Postgres adds roughly as much again.

### Logs

`logs/` (git-ignored) holds one `collect_<UTC start>.log` per run, a file per UTC day (30 days kept), `logs/status.json`,
`selection_<stamp>.csv` for a run whose coins were picked by volume (the coins and their volumes; `export` reads it),
and, only when something went wrong, `unwritten_<stamp>.jsonl` (rows the database could not take; empty is the normal state)
and `quarantine_<stamp>.jsonl` (rows it rejected as malformed: fix the cause before reloading). Reload an unwritten file
**once**, when the database is reachable again and before the next run if you can, then rename it to `done_...`: a second
reload stores its bbo rows twice (only trades have a key), and rows reloaded after a restart can show up as a gap in `load_gaps`:

```python
from research import db
from research.marketdata.writer import reload_jsonl
reload_jsonl("logs/unwritten_20261111T120000.jsonl", db.session_factory())
```

## Troubleshooting

**The laptop slept and the data has a hole.** The collector asks Windows or macOS not to sleep when idle, but closing the lid or
pressing the sleep button still suspends it (Modern Standby laptops included), and the `powercfg` lid setting can silently
fail to apply. Test it: close the lid for a minute, open it, and look in the newest `logs\collect_*.log` for
`system was asleep or frozen for ...`. The hole is real; `load_gaps` shows it. Set the lid action to "do nothing".

**There is a gap of about 2 seconds every 3 hours.** Hyperliquid closes the websocket about every 3 hours; the collector
reconnects at once and records the gap and a new `seed` row. Expected, not an error.

**`export` says the run is still collecting.** Not an error: the export is a snapshot of the run's rows up to the printed
cutoff (a minute before its newest stored row). A range that *starts* after that cutoff, or a `--run` of a run less
than a minute old, is refused: nothing complete is stored there yet; export again in a minute.

**The `recv_time` of `load_asset_ctx` is our receive time, not the exchange's.** The `activeAssetCtx` stream carries
no time, so each row is stamped when it arrived (`recv_time`; trades and BBO have exchange `time`). Expect some jitter
against exchange time; do not join ctx to BBO or trades on equal timestamps, use an as-of join.
`load_funding`'s `time` is the exchange's settlement time and is exact.

**`MARKET_DATA_DATABASE_URL is not set`.** Check that `.env` is in the repo root and has the line. A variable that is
already set in the shell, even an empty one, wins over `.env`: see what it points at, without printing the password, with
`.venv\Scripts\python -c "import os; from sqlalchemy.engine import make_url; u = make_url(os.environ['MARKET_DATA_DATABASE_URL']); print(u.host, u.database)"`
(a `KeyError` means it is not set in this shell), and clear it with `set MARKET_DATA_DATABASE_URL=` (cmd) or
`Remove-Item Env:MARKET_DATA_DATABASE_URL` (PowerShell).

**`invalid choice: 'backup'` (or `export`, `watch`, ...).** The checkout is older than the command. `python -m research.cli -h`
lists what it has; update with `git pull`, but not on a server in the middle of a collection campaign.

**Ctrl+C seems to hang.** On Windows it can take up to 60 s. Press it once and wait; a second press aborts a shutdown step
and the run ends `error`.

## Other tools

- `scripts\fetch_hl_data.py` downloads your own fills, orders, funding and ledger from the public `/info` API into `data/trades/hl_data/` (git-ignored). It needs only `HYPERLIQUID_ACCOUNT_ADDRESS` (public); the private key is never read. Run it on your own machine, never on the collector server.
- `python -m scripts.plot_funding_price NVDA-USDC --days 14` plots any perp's hourly funding (annualised) and price from the public API into `data/plots/` (git-ignored); `TICKER-QUOTE` picks the most-traded live match, or pass a wire name (`xyz:NVDA`, `BTC`). In Python: `research.data.funding_price.hourly_funding_and_price(client, coin, start_ms, end_ms)`.

## Tests

```
python -m pytest -q
ruff check .
mypy
```

GitHub Actions runs all three: Linux with TimescaleDB (the database tests), Windows (the PowerShell script tests).

Market-data tests (`tests/research/marketdata/`, `tests/research/test_*.py`) use only `hl_general_test`
(`MARKET_DATA_TEST_DATABASE_URL`) and skip without it. Tests marked `live` call the public API and need
`set RUN_LIVE_TESTS=1`. The older research tests (`tests/research/data/`, `test_golden_path.py`) need a disposable
`research_test` database in `RESEARCH_TEST_DATABASE_URL`, never the reference database; without it they skip.
