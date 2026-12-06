# Oracle (asset context) and funding collection: design

Status: draft for owner approval, 2026-11-26.

## Why

Two research goals share one data need:

1. **Backtest L1 market making** on the collector's change-only BBO + trades, with a *reference price*
   that is not the mid: the random-maturity no-arbitrage price of He, Manela, Ross, von Wachter,
   *Fundamentals of Perpetual Futures* (copy in `market_making_hyperliquid/resources/researcher/`).
   With a weakly increasing funding function Φ of the premium index p = (F − S)/F, there is no
   random-maturity arbitrage iff F = (1 − Φ⁻¹(r))⁻¹·S (Prop. 1), and with round-trip cost C,
   F ∈ [λᴸS − C, λᵁS + C] (Prop. 3).
2. **Evaluate that arbitrage on its own** while the market maker is still in development, and trade it
   where Hyperliquid lists a spot pair for the perp's underlying.

On Hyperliquid, S in the premium is the **oracle price**, p is sampled from impact prices against
the oracle, and Φ is settled hourly. The collector records none of these today. The public API keeps
full funding history (hourly since 2023-05-12 for the oldest perps, measured), but has **no oracle
history**: oracle data exists only if we record it live.

## Goals

- Every collector run records, per perp, the `activeAssetCtx` stream: oracle, mark, mid, impact
  bid/ask, premium, predicted funding, open interest. Same run / connection / subscription accounting
  as BBO and trades, so `coverage()` and gap rules apply unchanged.
- Settled hourly funding (rate + hourly premium, exact exchange time) for every perp in the run, kept
  current by the collector and fillable for any past range by a CLI command.
- Research reads both through `research/marketdata/data.py` and exports, like BBO and trades.

## Non-goals

- The no-arbitrage price / Φ / bounds computation itself, and the arb backtest. Separate research
  design once the data exists.
- External spot venues (Binance etc.) and external interest rates r. Later, separate collectors/inputs.
- Spot asset contexts (`activeAssetCtx` on `@index` pairs has different fields): perps only.
- Day volumes and `prevDayPx` from the ctx message: rebuildable from trades; not stored.

## Anti-goals (failure even if it "works")

- A ctx row timestamped as if it were exchange time. It is not; see Timestamps.
- Carrying ctx state across a gap or a reconnect (same rule as BBO).
- Prices or rates passing through float on the way to the database.
- Funding polling that can crash, stall or slow the collector's websocket path.
- Writing to `hl_general` from tests or tooling; restarting the running collector.

## Measured facts this design rests on (2026-11-26)

- `activeAssetCtx` pushes a full snapshot ~1/s per coin (median gap 1.02 s over 60 s, BTC/HYPE/xyz:NVDA),
  changed or not. Message: `{"coin", "ctx": {funding, openInterest, prevDayPx, dayNtlVlm, premium,
  oraclePx, markPx, midPx, impactPxs: [bid, ask], dayBaseVlm}}`. **No timestamp.**
- BTC oracle changed 16× in 60 s (~3–4 s cadence); xyz:NVDA 2× (US holiday, market closed).
- `fundingHistory` records: `{coin, fundingRate, premium, time}`, `time` = block time of settlement in
  ms (7–83 ms past the hour). Past 30 days: 720/720 hours on BTC, HYPE, kPEPE, xyz:NVDA, zero holes.
  The endpoint returns the 500 *oldest* records in range (`research/data/funding_fetch.py` pages).
- HIP-3 funding via the client: `dex="xyz", ticker="NVDA"` (the client builds the wire name).
- Subscriptions: 210 perps × 3 channels = 630, plus ~40 for Hyperliquid spot pairs (bbo + trades),
  under the 1000 per-IP limit `collector.py` enforces.

## Approaches considered

- **A (chosen by owner): inside the existing collector.** `activeAssetCtx` as a third data channel;
  an hourly funding sync inside the collector process; a `backfill-funding` command for history.
  Reuses run/connection/coverage tracking, writer, export, data API.
- B: poll `metaAndAssetCtxs` each second. Rejected: ~9 dexes × weight 20 × 60/min ≈ 10,800 weight/min
  vs ~1,200 allowed.
- C: separate ctx/funding collector process. Rejected: duplicates run/connection/coverage tracking,
  two campaigns to align, no gain.

## Design

### Schema (owner approved a schema change; migration lives in `market_making_hyperliquid`)

The market-data tables are owned by `market_making_hyperliquid`'s Alembic chain (head `a28ecbeae5a3`);
this repo mirrors them in `research/marketdata/schema.py`, checked by
`tests/research/marketdata/test_schema_matches_db.py`.

**Changes in the sister repo `market_making_hyperliquid`** (owner: the database changes go there too):
ORM models `python_src/database/models/timescaledb_hypertables/asset_ctx.py` and
`standard_tables/funding_rate.py` (docstrings in that repo's style: what one row is, the source message,
the units), registered in `models/__init__.py`; `SubscriptionChannel.activeAssetCtx` in `models/enums.py`;
one Alembic migration under `python_src/database/alembic/versions/` on top of `a28ecbeae5a3`. That repo's
own tests run on `mm_test*` and are not run from here. The sister repo's uncommitted work is never
touched; files are staged by path; commits only when the owner asks.

Then this repo mirrors the result in `schema.py`. Contents of the migration:

1. `subscription_channel` enum gains `activeAssetCtx`.
2. **`asset_ctx`** (TimescaleDB hypertable, partitioned on `local_recv_time`, like `bbo` on
   `server_time`): `id` BigInteger identity, `local_recv_time` BigInteger ms (PK with `id`), `coin_id`
   FK assets, `connection_id` FK connections nullable (as bbo), `oracle_px`, `mark_px`, `mid_px`
   (nullable), `impact_bid_px`, `impact_ask_px` (nullable), all BigInteger at `PX_SCALE`;
   `open_interest` BigInteger at `SZ_SCALE`; `premium`, `funding` BigInteger at a new `RATE_SCALE`.
   Index `(coin_id, local_recv_time)`.
3. **`funding_rate`** (standard table): `coin_id` FK, `server_time` BigInteger ms (exchange settlement
   time), `funding_rate`, `premium` BigInteger at `RATE_SCALE`. Unique `(coin_id, server_time)`. No
   connection/run columns: it is an exchange record fetched over REST, the same for every run.

The existing `fundings` table is our own account's payments (signed position, USDC) and is not reused.

**One home for funding (owner decision, 2026-11-26).** The research reference database
(`REFERENCE_DATABASE_URL`, `alembic_research` chain) has `funding_rate_history` (Float rate, no premium),
filled by the funding half of `research/data/backfill.py` (`backfill` command) and read by the
`run`/`sweep`/`screen` backtests through `research/data/repository.py`. It is replaced:

- `repository.py`'s funding read goes through `data.load_funding` (market-data database, matched by
  coin name, since the two databases' `assets.id` values are independent); candles stay where they are.
- `backfill` keeps candles; its funding half and `backfill_funding` are deleted in favour of
  `backfill-funding` (or `backfill` calls the same `sync_funding`; builder's choice, one code path).
- `funding_rate_history` is dropped by an `alembic_research` migration, after the backtests read the new
  table and a before/after run of an existing backtest shows unchanged results (float → exact rate may
  move the last digits; any larger difference is a finding to report).

### Units

`RATE_SCALE` is added to `research/marketdata/units.py` next to `PX_SCALE`/`SZ_SCALE`, converted from
the exchange's decimal strings exactly (never float), failing on a value that does not fit. Observed
rates have 10 decimals (`0.0000031476`, `-0.0006381895`); proposed scale 1e-12. Prices use `PX_SCALE`
without the coin's tick grid (oracle/impact prices need not sit on the order tick).

### Timestamps

The ctx stream carries no exchange time. Rows store `local_recv_time` only, documented as such in the
model docstring and `data.py`: it includes network latency, the exchange's ~1 s push batching, and our
clock offset. Backtests align ctx with BBO/trades on `local_recv_time`. Settled funding rows carry the
exact exchange `server_time`.

### Collector

- `parsers.DATA_CHANNELS` gains `activeAssetCtx`; default `--channels` therefore includes it. The
  `allowed` map gives it to perps only (native and HIP-3), never `@index` spot pairs.
- **Per-coin ctx selection (owner decision 2026-12-06, disk on hl-server):** `collect --ctx-coins
  COIN,COIN,… | all` (default `all` = every perp in the run). At the next hl-server restart the owner
  passes the arbitrage perps only (BTC, ETH, SOL, HYPE, ZEC, widened as more pairs are found); bbo/trades
  for those perps and their spot pairs are added to the run's coin list. A coin in `--ctx-coins` that is
  not a perp in the run fails fast at start.
- A parser returns an `AssetCtxRecord` (`@dataclass`), dropped and counted like other malformed
  messages on bad input.
- **Change-only storage**: per (connection, coin), a row is written only when any stored field differs
  from the last stored row on that connection; the first message per (connection, coin) is always
  written (the starting state, like the BBO seed). Never compared across connections.
- Staleness tracking, the subscription-limit check, connection_subscriptions rows and the status
  counters cover the new channel the same way as bbo/trades. Status shows a ctx row count; no new
  dashboard columns.

### Funding sync

- One function (proposed `research/marketdata/funding_sync.py`):
  `sync_funding(client, coins, start_ms, end_ms) -> rows` built on `fetch_funding_paged`, writing
  `INSERT ... ON CONFLICT DO NOTHING` on `(coin_id, server_time)`. Idempotent: re-running any range is safe.
- **In the collector**: a daemon thread wakes a few minutes after each hour and syncs the run's perps
  for the last few hours (the overlap heals missed hours). Uses a client with `max_weight_per_min`
  pacing and retries. Failures are logged and counted, never raised into the run; the next hour retries.
  Rows go through the existing `BatchWriter` (so outage spill/quarantine rules apply).
- **CLI**: `backfill-funding --coins … | --run … --start … --end …`, registered in `research/cli.py`
  (`QUICK_HELP` + README command table, enforced by `tests/research/test_cli.py`).

### Research read API and export

- `data.py`: `load_asset_ctx(coins, start, end, source=)` and `load_funding(coins, start, end, source=)`,
  floats in normal units and UTC timestamps like `load_bbo`. `CHANNELS` (coverage/gaps) gains
  `activeAssetCtx`. Funding has no coverage concept: an hour is present or missing, visible directly.
- `export.py` writes both to the export folder; `data.py`'s folder source reads them.

### Hyperliquid spot legs for the arb

No code: add the relevant `@index` spot pairs to the collector's coin selection so their BBO + trades
are recorded. The perp → spot-pair mapping is a research-side concern (non-goal here).

## Rollout and safety

1. Migration written in `market_making_hyperliquid`; shown to the owner; applied to `hl_general_test`
   only after the owner's go. Tests use only `hl_general_test`.
2. Applying it to `hl_general` on the server and restarting the collector are the owner's actions,
   at a time the owner picks (the runbook gets the steps). The running collector is never touched.
3. Before rollout, a measured storage figure: one hour of change-only ctx for the real coin list into
   `hl_general_test`, reported as rows/hour and GB/day, checked against the server's disk headroom.

## Calls made by Claude after the builder check (owner may overrule)

- `asset_ctx` copies the existing hypertables' settings from the initial migration (integer-ms chunk
  interval, `integer_now_func`, compression segmented by `coin_id`). Unique index
  `(coin_id, connection_id, local_recv_time)` so a spill reload cannot duplicate rows (unlike bbo);
  a genuine same-ms duplicate at ~1 msg/s is not expected.
- No seed flag column: the first row per (connection, coin) is the starting state, found the way
  `data.py` already finds the bbo seed (`first_bbo_ids` pattern).
- Funding rows are shown regardless of collector gaps (exchange record, not something we observed).
- The collector's funding thread heals only the last few hours; longer downtime is filled with the CLI.
- Storage check (owner decision): the change-only stream is never thinned. The measured GB/day (after
  compression) is reported against the server's disk headroom so disk can be planned; a tight disk is
  solved with disk or compression settings, never by dropping data.
- Migration validation: the sibling repo's own tests use `mm_test`/`mm_test_pytest` (forbidden here), so
  validation is applying it to `hl_general_test` (owner's go) plus `test_schema_matches_db`.

## Left to the builder

- Exact `RATE_SCALE` after checking the max decimals seen across all perps in a live sample.
- Whether `ALTER TYPE ... ADD VALUE` needs its own non-transactional migration step on the server's
  PostgreSQL version.
- The funding thread's exact wake offset and overlap window; module and test layout following the repo.

## Open risks

- Storage of the ctx stream is estimated (up to 3–4 GB/day unthinned), not measured; open interest
  changes on most BTC messages, so change-only may save less on liquid coins.
- HIP-3 dexes may set their own funding parameters (Φ); not verified. Matters for the later no-arb
  module, not for this data.
- Oracle prices may carry more decimals than `PX_SCALE` allows on some coin; the parser fails loudly
  (row dropped and counted), which the storage measurement run would surface.
