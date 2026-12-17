# Hyperliquid_general

Market-making research on Hyperliquid. A collector records the exchange's block-level best bid/offer (BBO) and
trades for native and HIP-3 perps and spot pairs, plus the oracle/mark/funding context of chosen perps and their
hourly funding, into PostgreSQL/TimescaleDB; research code reads them back as pandas frames,
from the database or from an export folder. The repo is read-only against Hyperliquid (public data, no key) and
never places orders.

Quick help in the terminal: `python -m research.cli` (cheat sheet), `python -m research.cli <command> -h` (all options).
Agents: read [`CLAUDE.md`](CLAUDE.md) first.

## Quick start

Commands assume the venv is active (`.venv\Scripts\activate`) and run from the repo root.

**1. Install**

```
py -3.13 -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt -c constraints.txt
```

**2. Databases and `.env`.** The tables come from the Alembic chain of the sibling repository
`market_making_hyperliquid`; this repo never creates or alters them. Create two databases and migrate each:

```
createdb hl_general
createdb hl_general_test
cd <path-to>\market_making_hyperliquid\python_src\database
python -m alembic -x db_url=<hl_general URL> upgrade head
python -m alembic -x db_url=<hl_general_test URL> upgrade head
```

Double every `%` in a percent-encoded password for `-x db_url=` only. Then `copy .env.example .env` and set
`MARKET_DATA_DATABASE_URL` (`hl_general`, the collection database) and `MARKET_DATA_TEST_DATABASE_URL`
(`hl_general_test`, tests only: they delete every row of it). The collector refuses a missing URL and the
other-system or test databases it must never touch.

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
| `arb-backtest` | Perp vs Hyperliquid spot arbitrage backtest: every cell of the realism ladder (L0 paper-ideal, L1 fees, L2 executable) to `arb_output/<UTC time>/`; reads only ([spec](docs/superpowers/specs/2026-12-06-random-maturity-arb-backtester-design.md)) | `--coins` (default BTC,ETH,SOL,HYPE,ZEC), `--thin`; `--start`, `--end`; `--levels`; `--rates aave` (the paper's interest rate) or `--rates 5%,10%`; `--rate-csv`; `--allow-short-spot --borrow-annual-pct`; `--source`; `--workers` | `arb-backtest --start 2023-05-12 --end 2026-12-06`<br>`arb-backtest --start 2023-05-12 --end 2026-12-06 --rates aave` |
| `arb-pairs` | Every native perp vs Hyperliquid spot pair candidate (base token matches and spot mid within 1 % of the perp mid, flagged `within_band`; curated pairs are always listed, even outside the band) with both 24 h volumes, deviation, spot age and `in_curated`; non-USDC quotes are listed and marked in `quote`; reads only; promoting a candidate is an edit to `SPOT_PAIRS` | `--csv` | `arb-pairs` |
| `backup` | Dumps the whole database to one file (works while a collector runs) | `--out DIR` (default `backups/`) | `backup --out E:\backups` |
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

- `collect --until <time> --selection-file selection.csv` survives restarts; `scripts\collect_supervisor.ps1` restarts the collector after any exit until the end time, and `scripts\install_collector_task.ps1` starts it (and the status page) at boot.
- Check health with `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\doctor.ps1` (one `PASS|WARN|FAIL` line per check).
- Setting up the headless server (Tailscale, key-only SSH, PostgreSQL, sleep settings, scheduled tasks, exports, backups) is the step-by-step [`docs/collector-server-runbook.md`](docs/collector-server-runbook.md); extras in [`docs/collector-optional.md`](docs/collector-optional.md).

### Limits and exit codes

- At most 300 coins per collector: Hyperliquid allows 1000 websocket subscriptions per IP (3 per coin) and about 2,000 client messages per minute, and each reconnect sends about 4 per coin.
- One collector per machine (an OS lock; a second `collect` refuses to start).
- Free disk is checked on every status tick: a warning below 20 GB, a clean stop (exit code 4) below 5 GB; `--min-free-gb` moves the stop level (the warning follows at four times it).
- Rows are committed every 2 s, so a power cut can lose the last 2 s; Ctrl+C and a normal end lose nothing.
- Exit codes: 0 normal end, 2 usage error, 3 configuration error (needs a person; an empty API answer also gives 3), 4 disk guard. A run a crash left open is closed at the next start at its last stored row.
- Typical cost: 8 liquid perps use about 3% of one core and 70-100 MB; 150 perps about 9%. Postgres adds roughly as much again.

### Logs

`logs/` (git-ignored) holds one `collect_<UTC start>.log` per run, a file per UTC day (30 days kept), `logs/status.json`,
and, only when something went wrong, `unwritten_<stamp>.jsonl` (rows the database could not take; empty is the normal state)
and `quarantine_<stamp>.jsonl` (rows it rejected as malformed: fix the cause before reloading). Reload an unwritten file
once the database is reachable (it inserts with `ON CONFLICT DO NOTHING` and returns the number inserted):

```python
from research import db
from research.marketdata.writer import reload_jsonl
reload_jsonl("logs/unwritten_20261111T120000.jsonl", db.session_factory())
```

## Troubleshooting

**The laptop slept and the data has a hole.** The collector asks Windows not to sleep when idle, but closing the lid or
pressing the sleep button still suspends it (Modern Standby laptops included), and the `powercfg` lid setting can silently
fail to apply. Test it: close the lid for a minute, open it, and look in the newest `logs\collect_*.log` for
`system was asleep or frozen for ...`. The hole is real; `load_gaps` shows it. Settings: runbook steps A5 and B10.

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
lists what it has; update with `git pull`. On the collector server do not update during a campaign (runbook, Rule 7).

**Ctrl+C seems to hang.** On Windows it can take up to 60 s. Press it once and wait; a second press aborts a shutdown step
and the run ends `error`.

## Other tools

- `scripts\fetch_hl_data.py` downloads your own fills, orders, funding and ledger from the public `/info` API into `data/trades/hl_data/` (git-ignored). It needs only `HYPERLIQUID_ACCOUNT_ADDRESS` (public); the private key is never read. Run it on your own machine, never on the collector server.
- `python -m scripts.plot_funding_price NVDA-USDC --days 14` plots any perp's hourly funding (annualised) and price from the public API into `data/plots/` (git-ignored); `TICKER-QUOTE` picks the most-traded live match, or pass a wire name (`xyz:NVDA`, `BTC`). In Python: `research.data.funding_price.hourly_funding_and_price(client, coin, start_ms, end_ms)`.

## Tests

```
.venv\Scripts\python -m pytest -q
```

Market-data tests (`tests/research/marketdata/`, `tests/research/test_*.py`) use only `hl_general_test`
(`MARKET_DATA_TEST_DATABASE_URL`) and skip without it. Tests marked `live` call the public API and need
`set RUN_LIVE_TESTS=1`. The older research tests (`tests/research/data/`, `test_golden_path.py`) need a disposable
`research_test` database in `RESEARCH_TEST_DATABASE_URL`, never the reference database; without it they skip.
