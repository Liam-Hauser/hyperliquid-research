# Lean collector core + research data layer: design

Date: 2026-11-13. Branch: `feat/lean-research-data`. Owner: the repo owner. Status: draft for owner review.

## Intent

The repo is becoming the owner's general Hyperliquid research codebase, focused on market-making
research (GLFT). The bbo+trades collector is its data source. Two goals, in this order:

1. **A clean, modular data foundation.** Research code (mostly plain Python modules, sometimes
   Jupyter notebooks) loads collected data with a few obvious calls that return tidy pandas tables. The
   same calls work on the live database and on an export folder (exports are mainly for other people,
   but the owner uses them in notebooks too). Shared building blocks live in one obvious place each, so
   new research code reuses them instead of copying.
2. **Slim, fast, elegant code.** Remove duplication, dead paths, test-only seams, over-defensive
   layers and long comments wherever this costs no feature and no performance. Lean is always better.
   Speed of future development is a real goal: tests should check behaviour, not internal wiring, so a
   refactor does not break dozens of tests.

Source material: four read-only audits of the current `main` (938deac), kept as working notes in the
session scratchpad (`lean-audit-core.md`, `lean-audit-display.md`, `lean-audit-cli.md`,
`lean-audit-scripts-tests.md`). Together they found roughly 3,000 removable lines and a 2x faster
message parser. This document records which findings are in, which are out, and why.

## Goals

- G1. A research data API (`research/marketdata/data.py`, below) that loads bbo, trades and
  coverage/gaps for one or many coins over any time range, from the database or an export folder,
  with identical output.
- G2. One home for each shared building block (database, API client, time parsing, fixed-point
  conversion, coin naming/stablecoins, coverage/gap logic). No second copy anywhere.
- G3. Net removal of at least 2,000 lines across source, scripts, docs and tests, after adding the new
  data API.
- G4. The collector's per-message cost roughly halves (bbo parse 17.4 µs -> about 9 µs measured by the
  core audit's prototype); nothing gets slower (dashboard, status file, status page, inventory, export).
- G5. Full test suite (`tests/research/marketdata`, `tests/scripts`, plus the rest of `tests/`) green
  and faster: from about 213 s to at most 120 s for the collector-related tests.

## Non-goals

- GLFT models, intensity fitting or strategy code. The owner already has GLFT code elsewhere; this
  work only makes the data easy to get. (The pre-trade-mid join is in scope because it is generic.)
- Changing the database schema or the stored data. The user's running 48 h collection (detached
  worktree `C:\Users\<user>\Desktop\hl_collector`, old code) must keep working against the same DB and
  must not be touched.
- The older research packages (`research/basis`, `domain`, `engine`, `ideas`, `reporting`,
  `research/data` candles) beyond moving the shared DB helper out of `research/data/reference_db.py`.
- New collector features.

## Anti-goals (failure even if it "works")

- Any loss of collected data or of the guarantees that protect it: connection attribution (no NULL
  `connection_id` rows), close-ownership and close retries, DB retries, writer bisection/quarantine,
  stop-time spill, queue cap, `reload_jsonl`, crash recovery (`close_stale`/`last_activity`),
  the 1000-subscription refusal, dropping records on unrequested channels, l2Book seeding,
  replayed-trade detection.
- Any user-visible feature disappearing (list below), or the collector, dashboard or status page
  getting slower.
- Cuts that only move code around (a file split alone removes nothing).
- Weakening the server's security checks (`doctor.ps1` firewall classification stays).

## Features that must survive unchanged (from the owner's point of view)

`collect` with `--coins`/`--by-volume` (+ `--universe`, `--min-volume`, `--max-volume`, `--exclude`),
`--hours`/`--until`, `--channels`, `--selection-file`, `--status-file`, `--no-dashboard`; HIP-3 perps;
stablecoin/USDC pairs collected automatically and shown converted; the terminal dashboard (colours, `d`
toggle, scrolling keys, `i` inventory overview with sideways scroll and zoom, stablecoins grouped at the
bottom); `watch` over SSH; `status-page` (loopback/Tailscale only, phone page); `inventory`; `export`
(`--run` or `--start/--end`, `--coins`, `--zip`, `--selection-file`, Parquet + CSV + README);
machine-wide single-instance lock; daily log files; disk guard (exit 4); config-error exit 3; the
supervisor, installer, measure and doctor scripts and the runbook flow.

## Design

### D1. Shared building blocks (one home each)

| block | home | replaces |
|---|---|---|
| DB URL lookup, engine, session factory | `research/db.py`: `database_url(env="MARKET_DATA_DATABASE_URL") -> str` (clear `SystemExit` message if unset), `make_engine(url, **kw)`, `session_factory(url=None, **kw)` | 4 copies in `collect_cli.py`; `research/data/reference_db.py` becomes a 2-line re-export or its callers switch |
| Hyperliquid API client defaults | one factory next to `HyperliquidMarketClient` (`default_client(max_retries=2)`) | 5 inline constructions |
| Time parsing | `research/timeutil.py`: `parse_time(value) -> int` (epoch ms, UTC) accepting ISO strings (`2026-11-13`, `2026-11-13T08:00`, `...Z`, offsets), `datetime`, `pd.Timestamp`, int ms | `_until` in collect_cli, inline `timestamp()*1000` |
| Fixed-point -> float | `units.py`: one vectorised exact conversion `to_float(values, scale)` (whole/fractional split as export does today, so values above 2^53 give the nearest double) and one `SCALES` map `{column: scale}` for bbo and trades | `read._frame` division, `export._scaled`, the column maps in read.py and export.py |
| Coin naming | `research/marketdata/coins.py`: `dex_of`, `is_spot`, `kind_of` | 4+ inline copies |
| Stablecoin lookup | one `load_stablecoins(client)` in `stablecoins.py`; `resolve_quotes` and the inventory/export users are thin views | `inventory.load_stablecoins` duplicate |
| Coverage and gaps | `research/marketdata/coverage.py`: `merge_intervals`, `gaps(intervals, lo, hi)`, the range scoping now inside export (which runs/connections overlap `[start, end)`, derived ends of crashed runs, refusing a live run), and `subscription_intervals(...)` | inventory.py, read.py and export.py each have their own |

### D2. The research data API: `research/marketdata/data.py`

Plain functions; pandas out; no session handling for the caller.

```python
load_bbo(coins, start, end, *, source=None) -> pd.DataFrame
load_trades(coins, start, end, *, source=None) -> pd.DataFrame
load_coverage(coins, start, end, *, channel=None, source=None) -> pd.DataFrame
load_gaps(coins, start, end, *, channel=None, source=None) -> pd.DataFrame
with_mid_before(trades, bbo) -> pd.DataFrame
```

- `coins`: one name (`"BTC"`, `"xyz:NVDA"`, a stablecoin pair `"@230"`) or a list. `start`/`end`:
  anything `parse_time` accepts; the range is `[start, end)` on exchange time.
- `source`: `None` means the database in `MARKET_DATA_DATABASE_URL`; a path means an export folder
  (`bbo.parquet`, `trades.parquet`, `coverage.csv`); a session factory is also accepted (tests,
  other databases). Both sources produce the same columns, dtypes and values for the same data.
- `load_bbo` columns: `time` (datetime64[ns, UTC], exchange time), `recv_time` (same dtype, our
  receive time), `coin`, `bid_px`, `bid_sz`, `bid_n`, `ask_px`, `ask_sz`, `ask_n`, `mid`, `spread`
  (ask - bid), `seed` (bool: the starting-book row taken on (re)connect, not a book change),
  `connection_id` (nullable Int64). Sorted by coin, time. Missing sides are NaN.
- `load_trades` columns: `time`, `recv_time`, `coin`, `tid`, `side` (exchange `"B"`/`"A"`), `px`, `sz`,
  `replay` (bool: replayed on subscribe, not live), `connection_id`, `hash`, `buyer`, `seller`.
  The stored `*_at_recv` columns are left out of the default frame (post-trade by design; the clean
  pre-trade value comes from `with_mid_before`). Sorted by coin, time, tid.
- `load_coverage`: one row per covered interval, merged across connections and runs: `coin`,
  `channel`, `start`, `end`. `load_gaps`: the complement inside `[start, end)`, same columns. The
  database path and the export path return the same result for the same data.
- `with_mid_before(trades, bbo)`: adds `mid_before` and `dist` (signed distance of the trade price
  from that mid, positive when a buyer lifts above mid) using the last bbo strictly before each trade
  on the same coin (`merge_asof`, `allow_exact_matches=False`), never across a gap.
- `replay` is derived, not stored (no schema change), by one shared rule used for the database, for
  new exports and for old exports alike: a trade is a replay when it belongs to the first trades
  message stored for its (connection, coin) — i.e. its `local_recv_time` equals the minimum for that
  (connection, coin) — **and** its `mid_at_recv`, `best_bid_at_recv` and `best_ask_at_recv` are all
  NULL (the collector always stores replays without book annotation). The second condition stops a
  connection whose replay was entirely de-duplicated from flagging its first live message. Known
  limit, documented in the docstring: a live trade in the first stored message that arrives before
  any book on that connection is also flagged (rare: the l2Book seed arrives within the first second).
- Stablecoins (owner's decision): prices are always returned as stored, in the coin's own stablecoin.
  Both `load_bbo` and `load_trades` carry a `stable` column (e.g. `USDC`, `USDH`). When any loaded
  coin's stablecoin is not USDC, the frame also gets a `usdc_rate` column: the value of one unit of that
  stablecoin in USDC at that row's time (1.0 for USDC coins), so `px * usdc_rate` is the USDC price.
  The rate is the mid of the stablecoin/USDC spot pair the collector stores alongside, taken from the
  last pair bbo at or before the row's time (`merge_asof` backward); NaN where that pair has no data yet
  or is in a gap. The coin -> stablecoin map comes from `coins.csv` for an export folder and from the
  Hyperliquid API (via the shared stablecoin lookup, cached per process) for the database. If the pair
  was not collected in the requested range, `usdc_rate` is NaN for those rows (never guessed as 1.0).
- `seed` uses the existing rule: the first bbo row per (connection, coin) (export's `is_snapshot`).
- Live data is readable: a run that is still collecting is not refused by the loader (export keeps
  refusing it). Open subscriptions count as covered up to `min(end, now)`.
- Export folders: the loader reads folders written by today's `export` and by the new one (it converts
  `server_time`/`local_recv_time` ms to timestamps and derives `seed`/`replay` itself). New exports add
  a `replay` column to `trades.parquet` (additive; nothing existing is renamed or removed). Zip
  archives are not read; unzip first.
- `with_mid_before` never crosses a gap because it only matches a trade to a bbo row of the same
  `connection_id` (a gap always starts a new connection). A trade with no earlier bbo on its connection
  gets NaN.
- Large ranges: database reads stream in chunks internally (no single giant result set); memory is
  the size of the returned frame.
- `read.py` has no production callers; it is replaced by `data.py` and deleted. Its tests are
  rewritten against the new API.

### D3. Collector core (lean, same behaviour, faster)

In, per the core audit:
- Parser/units hot path: one module-level `Decimal` context; `slots=True` records (not frozen); one
  shared bbo-record builder; drop the `float_noise_ok` triple conversion (a small snap helper instead).
- Float noise is judged against **each coin's own grid** (owner's decision): sizes are multiples of
  `10^-szDecimals`; prices are integers or have at most 5 significant figures and at most
  `6 - szDecimals` decimals (`8 - szDecimals` for spot pairs). A value within float noise (1e-14
  relative, unchanged) of that grid snaps to it, at any magnitude (today, noise on values above about
  1e8 can pass as exact on the finer 1e-8 storage grid). A value further off the coin's grid but
  representable at 1e-8 is stored unchanged with a once-per-coin warning, never dropped; anything else
  is rejected as today. Stored rows are not rewritten.
- Laptop sleep (owner's decision 2026-11-14, after the 48 h run lost 4.5 h and 6 h to Modern Standby):
  the collector holds a Windows keep-awake request (`SetThreadExecutionState`) while collecting (stops
  idle sleep, not lid or sleep button), and after a long freeze logs one clear "system was asleep or
  frozen for X" line instead of a burst of catch-up status lines. `doctor.ps1` fails, rather than
  silently passing, when a laptop's lid action cannot be read or would sleep, and the runbook gets a
  hands-on lid-close test.
- Tracker: one insert helper, one close-connection helper, one end-run helper (`close_stale` reuses
  them); truncate `runs.notes` and `end_detail` once, at the tracker.
- Remove the impossible Ctrl+C-on-the-websocket-thread branches.
- ws_client: one send helper and a constant ping payload; one try around connect+timeout; simpler
  heartbeat (ping every 20 s since the last ping sent; timeout after the first unanswered ping);
  dict-backed subscription lists.
- Collector: drop duck-typing (`getattr` on the status writer and UI), test-only parameters
  (`db_retry_wait`, `quotes` passed through, `quarantine_path`/`spill_path` when a writer is passed),
  redundant guards and double logging; precompute allowed channels per coin; cut the 42-line class
  docstring to the contracts that matter.
- Writer: shorten docs; cheap per-row wins (`tuple(row)`, `itemgetter`) only if they cost no lines.

Out (owner-relevant trade-offs, decided here):
- Writer queue-cap locking rewrite: **kept as is**. It would stall the dashboard 1-2 s during a long
  outage and lose the bound on a hung disk at shutdown. Data safety wins over 40 lines.

### D4. Displays (dashboard, status file, status page, inventory, watch)

In, per the display audit: one `RateTracker` for terminal and page; a shared state/row model so the
terminal and HTML renderers only map levels to colours (pairs-last ordering, USDC conversion, stable
column, thresholds in one place, disk thresholds imported from `diskguard`); one `Extras` type; parse a
status document once (`parse_status`, `status_age_s`, which also fixes `watch` treating a NaN
`written_at` as fresh); drop the unused snapshot fields `channels`/`coins_requested`; carry only
bid/ask prices per coin in the snapshot (status file 40-50 % smaller); `QuoteInfo` never `None`;
`StatusWatcher` re-parses only when the file bytes changed; one lazy inventory loader (also stops
creating an API client at collector start); inventory dedupe and dead code; shared screen paint helpers;
remove `__all__` lists and over-long comments.

Status page: keep the loopback/Tailscale bind guard, the `getfqdn` fix and the Windows
`SO_REUSEADDR` handling. Drop the custom 405 + body drain, `HEAD`, the unused `serve()` and
`server_class_for`, and `/status.json` (the phone uses the HTML page; `watch` reads the file).

The status file's adaptive write period stays unless, after the snapshot shrinks, a 300-coin write
measures under 2 ms median; then the stretch logic is dropped.

### D5. CLI and export

In, per the CLI audit: `research/cli.py` dispatches with `set_defaults(func=...)` (a new research
command is one `add_*_parser` call); shared window flags for backfill/run/sweep; drop the one-choice
`--interval`; argparse types from two small factories; validation in one place each (CLI keeps channel,
universe and bound checks; domain duplicates go); `_InstanceLock` simplified to the Windows path the
project uses (Windows-only stated in its docstring; public name for the scripts that import it);
`_run_locked` tidy-ups; export writers table-driven from the shared `SCALES`, ends/scope from
`coverage.py`, faster per-chunk counting; unavailable-coin message built once; diskguard without the
triple try layers; selection-file reader on `csv.DictReader`.

Bug fix: `export --run N --selection-file F` must use `F` (today it is ignored).

Module layout after the dedupe: `collect_cli.py` keeps only `collect`; `watch`/`status-page`/`inventory`
wiring moves to a viewer CLI module; `export`'s CLI wiring moves next to export. Moves happen only after
the dedupe, so they come with real reductions.

Kept on purpose (owner-relevant, decided here): `selection_from_logs` (old `--by-volume` runs without a
selection file still get their volumes in exports, e.g. the current 48 h run); the Postgres
data-directory disk guard (a second drive would otherwise go unguarded); the 31-day cap; the
`--status-file` flag; the exact volume-ladder algorithm (picks stay reproducible).

### D6. Server scripts and docs

In, per the scripts audit: a shared `scripts/_common.ps1` (native-call wrapper, lock probe, process
scan, free-space, argument split, `Fail`, end-time parse, repo dir); `doctor.ps1` drops `git`,
`tests-importable`, `env` (folded into `databases`), `-Json`, the sshd_config fallback, the hostname
warning and dead helpers, and gains `-Only <ids>`; firewall helper dedupe inside doctor (classification
itself stays); `measure_collector.ps1` reads cpu/memory from the collector's own status output and
drops means and free-space tracking (validated by one real 10-minute measure run on this laptop, not
only unit tests); supervisor replaces the embedded C# output pump with `Start-Process` file redirection,
de-duplicates its loop, and only touches priority when `-Priority AboveNormal` is asked;
installer trims; runbook and README lose their internal duplication (preamble written once to a file and
dot-sourced; optional sections moved to `docs/collector-optional.md`).

### D7. Tests

One shared fakes module (`tests/research/marketdata/_fakes.py`) for clock, tracker, writer, session,
websocket and socket fakes; `scenarios/` folded into the module test files; shared CLI fixtures in
`conftest.py`; redundant tests deleted (listed in the audits); writer cap/spill tests rewritten through
the public API (same guarantees: written + spilled == submitted, one ERROR per episode, stop spills
exactly once, spill-write failure reported); implementation-detail tests (attribute values, constants,
private state) removed; absolute wall-clock performance assertions removed or marked `perf` and
deselected by default (ratio-based ones stay); PowerShell subprocess tests consolidated (one launch per
behaviour). New tests for `data.py` cover: database vs export folder give identical frames; gaps
between runs and at range edges; seed and replay flags; `with_mid_before` never crosses a gap or uses an
equal-time bbo; multi-coin input; string/ datetime/ ms time inputs; `stable` and `usdc_rate` (1.0 for
USDC coins, pair mid at or before the row for others, NaN before the pair's first row and in its gaps,
same values from the database and an export folder).

## Constraints

- Tests use only `hl_general_test`; never write to `mm_test`, `mm_test_pytest`, `research_test`,
  `perp_pairs`, `perp_pairs_test`. Read-only against Hyperliquid; never use the private key.
- Windows 11, Python 3.13, PowerShell 5.1 for scripts.
- Do not touch the running collection (`C:\Users\<user>\Desktop\hl_collector`) or the co-hosted
  website (server).
- Performance: measure before/after for the bbo parse, `_on_message`, a 300-coin status write, a
  dashboard draw and an export of a fixed range; none may regress.
- Commits on `feat/lean-research-data`; merge/push only when the owner says so.

## Left to the builder

Exact function bodies, internal module boundaries inside the homes named above, the order of work
(foundation first is expected: D1 then D2, so later cuts reuse the new homes), and how to group the
audit findings into tasks. Line numbers and evidence for every finding are in the four audit notes.

## Calls made by the designer (owner can overrule)

1. Writer queue-cap locking kept (safety over 40 lines).
2. `selection_from_logs`, Postgres data-dir guard, 31-day cap, `--status-file`, exact ladder kept.
3. `-Priority AboveNormal` kept as an option, but the code path runs only when asked.
4. Status page loses `/status.json`, `HEAD` and the custom 405.
5. Doctor's firewall classification kept in full (security); only its internal duplication goes.
6. Heartbeat becomes "every 20 s since the last ping" (busy connections ping a bit more often).
7. `read.py` replaced by `data.py` (no production callers).
8. Loader times are pandas UTC timestamps; prices floats; `seed`/`replay` flags instead of dropping rows.
9. `replay` derived by the shared rule in D2 (works on old data and old exports); exports gain an
   additive `replay` column.
10. The loader reads live (still-collecting) data; export still refuses a live run.
11. `with_mid_before` matches within the same connection only.
