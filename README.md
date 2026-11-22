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

## Block-level market data collector (BBO + trades)

`python -m research.cli collect` records Hyperliquid's block-level best bid/offer and trades for
native and HIP-3 perps into the `hl_general` database (tables `assets`, `runs`, `run_asset_activity`,
`connections`, `connection_subscriptions`, `bbo`, `trades`). It is read-only against Hyperliquid
(public websocket, no key). Design: `docs/superpowers/specs/2026-11-11-block-market-data-collector-design.md`.

**One-time database setup.** This repo never creates or alters these tables; they come from the
Alembic chain in `market_making_hyperliquid/python_src/database`. Create both databases, then migrate each:

```
createdb hl_general
createdb hl_general_test
cd <path-to>/market_making_hyperliquid/python_src/database
python -m alembic -x db_url=<hl_general URL> upgrade head
python -m alembic -x db_url=<hl_general_test URL> upgrade head
```

If the password in a URL is percent-encoded, double every `%` to `%%` in the URL you hand to
alembic's `-x db_url=` (its config parser treats `%` specially); the URLs in `.env` stay single-`%`.

Set two variables in `.env` (see `.env.example`):

- `MARKET_DATA_DATABASE_URL` -- the real collection database (`hl_general`). `collect` refuses to start
  without it, and refuses a database on the deny-list (`mm_test`, `mm_test_pytest`, `research_test`,
  `perp_pairs`, `perp_pairs_test`, `hl_general_test`).
- `MARKET_DATA_TEST_DATABASE_URL` -- `hl_general_test`, used only by the integration tests (they delete all
  rows from the market-data tables after each test; they refuse to run if it equals the main URL).

**Collecting.** Coin names are exact and case-sensitive (`kPEPE`, not `KPEPE`); HIP-3 (builder-dex) perps
carry their dex prefix (`xyz:NVDA`). An unknown or delisted coin fails before any websocket or run row is
created. The run length is `--hours H` (finite, > 0, at most 744 = 31 days) or `--until YYYY-MM-DDTHH:MM`
(UTC unless it has an offset or `Z`); exactly one of them is required. `--until` in the past, under a minute away
or more than 31 days away is refused.

```
python -m research.cli collect --coins BTC,ETH,SOL --hours 24
python -m research.cli collect --coins BTC,xyz:NVDA --hours 0.5 --channels bbo
```

**Picking coins by volume.** `--by-volume N` (instead of `--coins`) picks N live perps spread evenly on a
log scale of 24 h notional volume: the most and least traded qualifying perps are always included, and the
others are the distinct perps closest to evenly log-spaced volumes between them. The choice is made once at
start (logged with each volume; the parameters go into `runs.notes`). Options, only valid with `--by-volume`:

- `--universe native,hip3` -- which perps to pick from (default: both). HIP-4 outcome markets are not perps
  and are not supported.
- `--min-volume USD` / `--max-volume USD` -- drop perps outside this 24 h volume range
  (e.g. `--max-volume 1e6` to target small coins).
- `--exclude A,B` -- never pick these.

```
python -m research.cli collect --by-volume 6 --hours 24
python -m research.cli collect --by-volume 6 --max-volume 1e6 --hours 24
```

`research.marketdata.universe` (`list_perp_volumes`, `select_volume_ladder`) does the same from Python.

**Long unattended runs (one to two weeks).** The collector is built to run for weeks on a dedicated, always-on
machine without silent gaps or silent data loss. The behaviour that matters over weeks:

- `--until` instead of `--hours`: a restarted collector with the same `--until` continues to the same end.
- `--selection-file PATH` keeps the coin set for a whole campaign: if the file exists its coins are collected
  (`--coins`/`--by-volume` are ignored; coins delisted since are skipped), otherwise the selection made now is
  written to it (CSV: coin, universe, 24 h volume at selection, selected time). Every restart is a new run, but
  the same coins.
- One collector per machine: a second `collect` refuses to start, from whichever folder (an OS lock on
  `%PROGRAMDATA%\hl-collector\collect.lock`, released by the OS when the process dies, even on a crash;
  the file may have been created by an admin process: the collector can still lock it read-only;
  `HL_COLLECTOR_LOCK` overrides the path). Two would double the websocket subscriptions and break Hyperliquid's
  limit of 1000 per IP.
- Logs are one file per UTC day (`logs/collect_<start>.log`, then `logs/collect_<start>.<YYYY-MM-DD>.log`, 30
  days kept, an open file is never renamed); a coin going quiet is logged once when it goes quiet and once when
  it resumes, not every status tick. The per-minute status line also records the collector's CPU and memory.
- Disk guard: every status tick the free space of the log drive (and of Postgres' data drive when the database is
  local) is checked. Below 20 GB: a WARNING and a mark on the dashboard; below 5 GB: an ERROR and a clean shutdown
  (exit code 4, `end_reason = 'shutdown'`), because a full disk can corrupt Postgres. `--min-free-gb GB` moves the
  stop level (the warning moves to four times it), e.g. on a disk shared with another program's database.
- Bounded memory during a database outage: the writer's queue is capped at 1,000,000 rows; beyond it the oldest
  queued rows are appended to `logs/unwritten_<stamp>.jsonl` (reload with `reload_jsonl`), one ERROR per episode.
  Rows are never dropped.
- Exit codes: 0 normal end, 2 usage error, 3 configuration error (needs a person; a transient empty API answer
  also gives 3), 4 disk guard.
- A run a crash (or a power cut) left open is closed at the next start at its last stored row.
- Export across runs by time range: see "Sharing a run" below.

*Watching a headless collector.* `collect --status-file PATH` (default `logs/status.json`) writes the dashboard
snapshot every 2 s (atomically; negligible CPU), also with `--no-dashboard`. `python -m research.cli watch
[--status-file PATH]` draws the same dashboard from that file (scrolling and the `i` data overview included; marked
STALE when the file is older than 10 s), so it works over SSH. `python -m research.cli status-page --host
<tailscale ip> [--port 8787]` serves a read-only phone page (auto-refresh every 10 s) built from the
same file; it binds only to loopback or a Tailscale (100.64.0.0/10) address and refuses anything else, and it needs no
database.

*Unattended operation on Windows.* `scripts/collect_supervisor.ps1` restarts the collector after any exit until the end
time; `scripts/install_collector_task.ps1` registers it (and the status page) as scheduled tasks that start at boot;
`scripts/doctor.ps1` is the read-only health check (one `PASS|WARN|FAIL <id> <detail>` line per check) and
`scripts/measure_collector.ps1` measures what a real 10 minute collection costs. Setting up and operating a dedicated,
headless server (Tailscale + key-only SSH from several machines, PostgreSQL 17 + TimescaleDB, sleep settings, the tasks,
exports) is the step-by-step runbook for a Claude agent: [`docs/collector-server-runbook.md`](docs/collector-server-runbook.md).

**Live dashboard.** In an interactive terminal `collect` shows a live dashboard (redrawn once a second):
run state, elapsed time and progress, websocket connection and outages, rows written and the writer queue,
the collector's CPU and memory, a row per coin (bid, ask, spread, mid, BBO updates/s, totals, time since
the last message) and the latest warnings/errors. Green means healthy, yellow quiet or degraded (a coin
silent for 5+ minutes, past outages), red broken (disconnected, writer errors). Press `d` to hide it or show
it again; `--no-dashboard` starts it hidden. While hidden, nothing is drawn and the normal console log
returns; the full log always goes to `logs/collect_<time>.log`. A redraw costs a few ms of CPU.

Dashboard keys: `↑`/`↓` (or `j`/`k`), `PgUp`/`PgDn`, `Home`/`End` scroll the coin table when it doesn't fit;
`i` opens the **data overview** (below) and `i` again returns; `d` hides/shows; Ctrl+C stops.

**Data overview.** Per coin in the database: type, stablecoin, bbo and trade rows, first/last row, hours covered,
number of gaps, and an hourly timeline (green collected, yellow partly, red gap, blank not collected) that
scrolls sideways with `←`/`→` (`End` jumps back to the latest cells) and down with `↑`/`↓`/`PgUp`/`PgDn`; `r`
refreshes. `+`/`-` zoom the timeline between 1 minute, 5 minutes, 15 minutes, 1 hour and 1 day per cell; it opens
at the finest zoom that fits all the data (a cell is green when at least 90% of it was collected). Open it with `i` during a collection, or on its own (read-only, safe while a collector runs):

```
python -m research.cli inventory
```

It only queries while open: coverage comes from the bookkeeping tables at once; exact row counts follow from one
GROUP BY over `bbo`/`trades` (a few seconds of Postgres CPU on a large database). Closed, it runs nothing.

**Stablecoins.** Native perps and most HIP-3 dexes settle in USDC; some HIP-3 dexes (flx, vntl, km: USDH; hyna:
USDE; cash: USDT0) settle in another stablecoin, so their prices are in it. When such a coin is collected (with
`bbo`), the collector automatically also collects that stablecoin's USDC spot pair (e.g. `@230` = USDH/USDC,
stored as an ordinary `spot` asset) and the dashboard shows a `stable` column and a `mid USDC` column (the mid
times the pair's live mid). **Stored prices are never converted**; `load_bbo`/`load_trades` add a `usdc_rate`
column for such coins (`px * usdc_rate` is the USDC price). Stablecoin pairs are always listed last. (As of
2026-11-12 every market on those dexes is delisted, so today all live perps are USDC-priced.)

**Sharing a run.** Export one finished run to portable files (Parquet + CSV + a README explaining how to
read them), e.g. to send to someone without this database:

```
python -m research.cli export --run 17 --zip
```

This writes `export/run_17/` (`bbo.parquet`, `trades.parquet`, `coverage.csv` with the collection
intervals/gaps, `coins.csv` with per-coin counts and the 24 h volume at selection, `README.md`) and
`export/run_17.zip`. Prices/sizes are floats in normal units, times epoch ms UTC; `--coins A,B` limits the
coins. Expect ~12-15 bytes per bbo row (6 h of the ~200 sub-$1M perps: ~85 MB). Opens with
`pandas.read_parquet`, polars or DuckDB. The run must have ended.

A campaign spans several runs (every restart is a new run), so export by time instead:

```
python -m research.cli export --start 2026-11-12T10:00 --end 2026-11-26T10:00 --selection-file selection.csv
```

Times are UTC unless they carry an offset; `[start, end)` takes the rows from every run overlapping it into
`export/<start>_<end>/`, `coverage.csv` is clipped to the range and the time between runs counts as a gap
(`gaps` in `coins.csv`). Every run in the range must have ended; the volumes come from `--selection-file`,
else from the earliest run's log.

A run a crash left open is closed at the next `collect` start (ended at its last stored row, never at the
next run's start); an export of a still-unclosed older run derives the same end and says so in the README.

**Copying the whole database** to another machine (PostgreSQL 17 + TimescaleDB 2.21.x, `pg_dump`/`pg_restore`
installed; the tool of the server's own major version, found on PATH or under `C:\Program Files\PostgreSQL\<major>\bin`):

```
python -m research.cli backup --out E:\backups          # reads the database only; E:\backups\hl_general_<UTC time>.dump
python -m research.cli restore --from E:\backups\hl_general_2026-11-22T1830Z.dump   # on the other machine
```

`backup` works while a collector runs (one consistent snapshot), refuses to start when the drive has less than 1.5x
the database size free, and only names the file after reading it back; the printed line says which `pg_dump` made it (the other machine needs that PostgreSQL major or newer). `restore` goes into the empty database
`MARKET_DATA_DATABASE_URL` names (`createdb` it first), refuses one that already has the schema unless `--replace <database name>` (which
drops everything in it, and is refused while anything else, e.g. a collector, is connected to it), and never restores into a
test or other-system database.

**Resource use** (measured 2026-11-12 on this laptop):

| load | collector CPU (one core) | notes |
|---|---|---|
| 8 liquid perps, ~40-70 messages/s | ~3% | ~70-100 MB RAM, flat |
| 150 perps by volume, ~630 rows/s, dashboard + overview opened mid-run | ~9% | write queue drains within seconds of the subscribe burst |

Postgres adds roughly as much again. Rows are committed in batches every 2 s, so a hard kill (power loss,
`taskkill /f`) can lose up to the last 2 s of rows; Ctrl+C and a normal end lose nothing. Hyperliquid allows 1000
websocket subscriptions per IP; with bbo + trades each coin uses 3 (incl. the starting-book snapshot), so at most
333 coins per run. Each (re)connect also sends about 4 messages per coin (3 subscribes and the snapshot's
unsubscribe), ~1,200 at 300 coins, against Hyperliquid's limit of about 2,000 client messages per minute: two
reconnects within one minute can hit it. The websocket backoff (and the supervisor's restart delay) spaces
reconnects out; keep a run at 300 coins or fewer.

Ctrl+C stops cleanly (buffered rows are flushed and every open row is closed). The run id is printed at the end.
On Windows Ctrl+C can take up to ~60 s to take effect: press it **once** and wait -- a second press aborts whichever
shutdown step is running (the remaining steps still run, but the run ends `error`).

`local_recv_time` is the host's wall clock: sync it before a run (`w32tm /resync` from an Administrator prompt) and stop
Windows from sleeping for a multi-hour run (the lid and sleep settings are in runbook step A5; `powercfg /change
standby-timeout-ac 0` is the short form, restore your own value afterwards).

**Logs.** Each run writes `logs/collect_<UTC yyyymmddTHHMMSS>.log` (also echoed to the console; from the next UTC day on,
`logs/collect_<same timestamp>.<YYYY-MM-DD>.log`) and, if any rows
are rejected by the database as malformed, `logs/quarantine_<same timestamp>.jsonl`. If the database is still down
when the run shuts down, every row the writer could not commit is saved to `logs/unwritten_<same timestamp>.jsonl`
(it may also contain rows that did get committed later; trades dedupe on reload, bbo rows would duplicate). A dead
writer thread stops the run (`end_reason = 'error'`). `logs/` is git-ignored. Reload either file once the database
is reachable (inserts with `ON CONFLICT DO NOTHING`, returns the number of rows inserted; rows the database
still rejects, e.g. a foreign-key violation, are skipped and logged at ERROR with their count):

```python
import os
from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from research.marketdata.writer import reload_jsonl
load_dotenv()
session_factory = sessionmaker(bind=create_engine(os.environ["MARKET_DATA_DATABASE_URL"]))
reload_jsonl("logs/unwritten_20261111T120000.jsonl", session_factory)
```

A quarantined row was rejected for a reason (e.g. a foreign-key violation), so fix the cause before reloading it.

**Reading data back.**

```python
from research.marketdata.data import load_bbo, load_trades, load_gaps, with_mid_before
bbo = load_bbo("BTC", "2026-11-13", "2026-11-14")          # times UTC; [start, end)
trades = with_mid_before(load_trades("BTC", "2026-11-13", "2026-11-14"), bbo)
gaps = load_gaps("BTC", "2026-11-13", "2026-11-14")        # when nothing was being recorded
```

Pass `source="export/run_17"` to any of these to read an export folder instead of the database (same frames;
unzip archives first). Old folders (no `replay` column in `trades.parquet`) derive `replay` from the
folder's own rows, so it can differ from the database when a windowed export cut off a connection's first
message, and reading one loads all rows of the requested coins from `trades.parquet` before windowing (memory
is not bounded by the returned frame).

BBO rows are **change-only**: a row is stored only when the best bid/offer changes, so a quiet market has gaps
between rows -- carry the last row forward to get the book at a given time; several rows can share a `server_time`
(same block, or a connection's starting snapshot), so keep the last one first:
`bbo.drop_duplicates("time", keep="last").set_index("time").reindex(grid, method="ffill")`.
Hyperliquid's `bbo` channel sends nothing on subscribe -- only on a change -- so on every (re)connect the
collector takes one `l2Book` snapshot per coin and stores its top of book as a `bbo` row; a quiet book
therefore still has a known state from the start of each connection. That row is not a change: drop rows with
`seed` set when counting changes. Use `load_gaps` to see which time ranges were not being recorded (reconnects
leave gaps).

Caveats for estimators:

- `trades.mid_at_recv` / `best_bid_at_recv` / `best_ask_at_recv` are the **latest BBO received when the trade
  arrived**, which may already be post-trade. For a pre-trade mid use the `bbo` table: the last row with
  `server_time < trade.server_time`. Trades from a connection's subscribe snapshot have these columns NULL.
- After a reconnect the exchange replays ~30 recent trades, some with `server_time` inside the gap; they are stored.
  They have `replay` set. Drop gap windows (`load_gaps`) from your sample rather than treating them as thin trading.
- `connections.num_trades` counts trade records received on that connection, replayed duplicates included.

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

From a fresh cmd window, in the repo root:

```
.venv\Scripts\python -m pip install -r requirements-dev.txt
```

```
./.venv/Scripts/python -m pytest tests --ignore=tests/research/data/test_backfill.py --ignore=tests/research/data/test_repository.py --ignore=tests/research/test_golden_path.py -q
```

A bare `pytest -q` also runs the database integration tests (`test_backfill.py`, `test_repository.py`, `test_golden_path.py`) against the database named by `RESEARCH_TEST_DATABASE_URL` in `.env`; run those only deliberately, against `research_test`.

The market-data integration tests (`tests/research/marketdata/`) need `MARKET_DATA_TEST_DATABASE_URL` (`hl_general_test`,
migrated as above) and skip without it. Tests marked `live` call the public Hyperliquid API/websocket (read-only,
no database) and are skipped unless you opt in:

```
set RUN_LIVE_TESTS=1
.venv\Scripts\python -m pytest tests -m live -q
```
