# Block-level market-data collector (BBO + trades, native perps) — design

Date: 2026-11-11. Status: draft for approval.

## 1. Intent

Collect every top-of-book change (BBO) and every public trade for a
caller-supplied list of Hyperliquid **native perps** (BTC, ETH, ...) for a
12–24 hour session, and store it in a Postgres/TimescaleDB database via
SQLAlchemy.

Why: the data feeds upcoming research — comparing volatility estimators,
fitting the GLFT fill-intensity parameters (A, k), fitting the GLFT market
impact parameter — and later, unspecified requests. So the data must be
*trustworthy at block resolution* and the code must be *reusable building
blocks*, not a one-off script.

## 2. What "every block" means (decided)

Hyperliquid's websocket `bbo` channel emits a message only on blocks where
the best bid or best ask changed. "BBO at every block" is therefore:

- every emitted BBO change is stored, with its block time (`server_time`);
- any block without a message has the BBO of the most recent stored row
  (carry-forward) — this is reconstruction at read time, not stored rows;
- every trade print from the `trades` channel is stored;
- a websocket disconnect loses data irrecoverably; such periods must be
  **identifiable as gaps**, never mistaken for quiet markets. Coverage is
  recorded through `runs` / `connections` / `connection_subscriptions`.

Running our own Hyperliquid node (true per-block rows) is out of scope.

## 3. Goals, non-goals, anti-goals

Goals
- Input is a list of coins (e.g. `--coins BTC,ETH,SOL`), plus channels
  (default `bbo,trades`) and a duration (e.g. `--hours 24`).
- Unattended 12–24 h run on the laptop: auto-reconnect, heartbeat, clean
  shutdown on Ctrl+C or when the duration elapses.
- Lossless capture of everything received, exact numeric conversion.
- Modular pieces reusable later (adding `l2Book`, HIP-3 coins, other
  channels, other consumers of the stream; reading the data back).
- Small read helpers that return the stored data as pandas DataFrames in
  float units, plus a coverage/gap query.

Non-goals
- No estimation (vol, A/k, impact) in this work — that's the next request.
- No `l2Book`, no HIP-3/spot collection now (design must not block them).
- No trading, no signed calls, no private key use.
- No node, no S3 archive backfill.

Anti-goals (would be a failure even if it "works")
- Silent gaps: a disconnect that isn't visible in `connections`.
- Rounded prices/sizes.
- Writing into any database other than the new one (see §4) — in
  particular never into `mm_test`, `mm_test_pytest`, `research_test`,
  `perp_pairs*`.
- A monolithic script that can't be reused.

## 4. Database (decided)

A **new, dedicated database** for this project whose schema is a copy of the
reference schema owned by `market_making_hyperliquid` (tables `assets`,
`runs`, `run_asset_activity`, `connections`, `connection_subscriptions`,
`bbo`, `trades`, and the rest of that chain, incl. TimescaleDB hypertables
and compression settings).

- Created by running that repo's own Alembic chain against the new database:
  `python -m alembic -x db_url=<new url> upgrade head` from
  `market_making_hyperliquid/python_src/database`. This keeps it upgradeable
  in lock-step with the reference schema later. **Builder's call:** the
  name — proposed `hl_general` plus a disposable `hl_general_test` for
  integration tests (same procedure).
- This repo does **not** own or migrate those tables. It maps them with its
  own SQLAlchemy ORM models (same precedent as `Asset` in
  `research/data/schema.py`), on a **separate declarative Base** so the
  `alembic_research` chain and the existing test fixture (which deletes all
  rows of every table on `research.data.schema.Base`) never see them.
- New env vars: `MARKET_DATA_DATABASE_URL` (the new DB) and
  `MARKET_DATA_TEST_DATABASE_URL` (its test twin). The collector refuses to
  start without `MARKET_DATA_DATABASE_URL`; tests refuse to run unless the
  test URL's database name is exactly the expected test name and differs
  from the main one (mirroring `tests/research/conftest.py`'s guards).
- A test reflects the live test database and checks the ORM mappings match
  its columns, so a schema change in the other repo is caught.

## 5. Units (decided, with stated direction)

- Interim storage: prices and sizes as integers at a fixed scale of
  **10^8** (`PX_SCALE = SZ_SCALE = 10**8`), converted from the wire strings
  with `Decimal` (exact; never via float). 10^8 is exact for every perp
  (prices ≤ 6 decimals, sizes ≤ szDecimals ≤ 5 decimals) and fits BigInteger.
- **Stated direction: "we want to use units of half ticks everywhere."**
  Put this as a prominent comment on the scale constants (and in the
  module docstring). Note in that comment that Hyperliquid's tick is not
  constant per coin — prices are limited to 5 significant figures and at
  most `6 − szDecimals` decimals — so the tick (and thus a half-tick unit)
  depends on the price level; converting requires coin *and* price level.
  Converting storage to half-tick units is future work, not this task.
- The C++ side (`market_making_hyperliquid/src/Types.hpp`,
  `price_multiplier = 100000`) currently uses 10^5; aligning it is out of
  scope here, but mention it in the same comment.
- Times: epoch milliseconds, as the existing schema does. `server_time` =
  Hyperliquid's block time from the message; `local_recv_time` = local
  wall-clock receipt time.

## 6. Data mapping

`bbo` row per `bbo` message: `server_time` = `data.time`; `coin_id`;
`connection_id` = the connection that received it; `local_recv_time`;
`bid_px/bid_sz/bid_n` from `data.bbo[0]`, `ask_*` from `data.bbo[1]`, each
side nullable (a side can be empty/null on the wire).

`trades` row per element of a `trades` message: `tid`, `server_time` =
`time`, `side` (`B`/`A`, wire value), `px`, `sz`, `hash`, `buyer`/`seller` =
`users[0]`/`users[1]`, and `mid_at_recv` / `best_bid_at_recv` /
`best_ask_at_recv` from the latest BBO the collector had for that coin at
receipt (null if none yet; mid as integer at the same scale, rounded half
down is fine — **builder's call**, document it). Insert with
`ON CONFLICT DO NOTHING` on the PK `(server_time, coin_id, tid)` — the
subscription's initial snapshot and reconnects resend recent trades.

## 7. Components (the reusable pieces)

Names/locations are proposals; the builder may adjust. Suggested new
package `research/marketdata/`, keeping `research/data/` untouched except
where noted.

1. **Units** — `to_fixed(str) -> int`, `from_fixed(int) -> float`, scale
   constants, half-tick comment (§5).
2. **ORM mappings** — `Asset`, `Run`, `RunAssetActivity`, `Connection`,
   `ConnectionSubscription`, `Bbo`, `Trade` on their own Base, matching the
   reference schema exactly, enums included (mapped with `create_type=False`
   semantics — this repo never creates types).
3. **Perp asset sync** — given coin names, ensure `assets` rows exist for
   native perps (`{"type": "meta"}` universe: bare names, `asset_type =
   'perpetual'`, `asset_index` = universe position, `sz_decimals`,
   `max_leverage`, `only_isolated`, `is_delisted`, `first_seen_at`,
   `synced_at`); returns `{coin: coin_id}`. Fails fast on unknown or delisted
   coins. Add the needed `meta()` call to `HyperliquidMarketClient`.
4. **Websocket client** — generic, channel-agnostic: connect to
   `wss://api.hyperliquid.xyz/ws`, subscribe/unsubscribe `(channel, coin)`,
   heartbeat (`{"method":"ping"}` well inside Hyperliquid's ~60 s idle
   timeout; treat missing pongs as a dead socket), reconnect with capped
   exponential backoff and re-subscribe, callbacks for message / connected
   / disconnected (with reason and initiator). Injectable socket factory
   and clock for tests. Library: `websocket-client` (already installed via
   the SDK; add it to `requirements.txt` explicitly).
5. **Parsers** — pure functions from a decoded message to row records
   (`BboRecord`, `TradeRecord` dataclasses). No I/O; one per channel,
   dispatch by `channel`. Ignore `subscriptionResponse`/`pong`.
6. **Batched DB writer** — receives records on a thread-safe queue, a
   background thread flushes in bulk (by row count or elapsed time —
   **builder's call** on thresholds) via SQLAlchemy Core inserts; the
   websocket thread never blocks on the DB. Logs queue depth; on DB errors
   retries with backoff without dropping buffered rows; flushes on shutdown.
7. **Run / connection bookkeeping** — follows the "Collection Guide" in
   `market_making_hyperliquid/python_src/database/README.md`: on start a
   `runs` row (`kind='collector'`, `git_hash` from `git rev-parse HEAD`,
   `notes` with the coin list); per websocket connection a `connections`
   row, closed with `ended_time`/`end_reason`/`ended_by`/`end_detail` and
   packet/trade counts; `connection_subscriptions` per (channel, coin);
   `run_asset_activity` (`collecting`) per coin; all closed in reverse
   order on shutdown, including after errors where possible.
8. **Collector orchestrator** — wires 3–7: takes coins, channels, duration,
   session factory; keeps latest BBO per coin (for §6's `*_at_recv`);
   periodic one-line status log (rows/s per channel, queue depth,
   reconnect count).
9. **CLI** — new `collect` subcommand on `research.cli`:
   `python -m research.cli collect --coins BTC,ETH,SOL --hours 24
   [--channels bbo,trades]`. Logs to console and to `logs/` (git-ignored).
10. **Read helpers** — `bbo_frame(session, coin, start_ms, end_ms)` and
    `trades_frame(...)` returning DataFrames with float px/sz and ms
    timestamps; `coverage(session, run_id)` returning the connected
    intervals (and hence gaps) per coin/channel from the bookkeeping tables.

## 8. Testing

- Unit (offline): units/exactness, parsers on recorded-shape JSON
  fixtures (incl. empty book side, multi-trade message), websocket client
  reconnect/heartbeat/resubscribe with a fake socket, writer batching and
  shutdown flush with a fake sink, bookkeeping lifecycle.
- Integration against `MARKET_DATA_TEST_DATABASE_URL` (skip if unset,
  hard-refuse on a wrong DB name): asset sync, inserts incl. trade dedupe,
  bookkeeping rows, read helpers, ORM-vs-DB column check.
- One `@pytest.mark.live` smoke test: subscribe to BTC for ~20 s, assert
  BBO and trade records parse (no DB).
- Acceptance before the long run: a ~10 minute real collection into the new
  database on 2–3 coins, then verify row counts, a forced disconnect
  showing up as a closed connection + new one, and `bbo_frame` round-trip.

## 9. Operations

- README section: creating the databases (§4), running `collect`,
  disabling Windows sleep for the session (`powercfg`), and how to read
  coverage/gaps afterwards.
- Volume expectation: order of millions of BBO rows per day for a handful
  of liquid coins; batching (§7.6) is required, row-at-a-time ORM inserts
  are not acceptable.

## 10. Calls made after the builder check (author's calls, not user-decided)

1. **Snapshot trades on (re)subscribe** are stored (deduped by the PK).
   No clock comparison is used: the first `trades` message received per
   (connection, coin) is the subscribe snapshot, and its trades get null
   `mid_at_recv` / `best_bid_at_recv` / `best_ask_at_recv`; every later trade
   gets the latest BBO received on that same connection.
2. **BBO pushed on (re)subscribe** is stored as a row (2026-11-12 correction: the
   `bbo` channel pushes nothing on subscribe -- verified live on a thin HIP-3 book --
   so the collector takes one `l2Book` snapshot per (connection, coin) and stores
   its top of book as this row) (it is the true book
   state and is what carry-forward needs after a gap). Consumers counting
   "BBO changes" exclude the first row per (connection, coin); the read
   helpers expose `connection_id` so this is possible, and a helper flag
   does it.
3. **Gap boundaries:** a connection's `ended_time` is the local time of the
   last packet received on it (not the time the dead socket was detected).
   A per-(channel, coin) silence longer than a configurable threshold logs a
   warning; it does not reconnect (illiquid coins are legitimately quiet).
4. **Single writer:** only this collector writes `hl_general`; the 10^8
   scale is documented in code, no scale column is needed.

## 11. Left to the builder

Database names; module/file layout; flush thresholds; backoff constants;
heartbeat interval; how the latest BBO is rounded into `mid_at_recv`;
status-log format; whether one or several websocket connections are used
(one is fine for a handful of coins — keep it configurable later).
