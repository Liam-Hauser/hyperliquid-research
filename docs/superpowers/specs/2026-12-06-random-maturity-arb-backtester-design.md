# Random-maturity arbitrage backtester (perp vs Hyperliquid spot): design

Status: draft for owner approval, 2026-12-06.
Data prerequisite: `2026-11-26-oracle-and-funding-collection-design.md` (approved; executed first).

## Why

The owner wants to know whether the random-maturity arbitrage of He, Manela, Ross, von Wachter,
*Fundamentals of Perpetual Futures* (arXiv 2212.06888v7; copy in
`market_making_hyperliquid/resources/researcher/fair value micro-price/`) is **tradable on Hyperliquid**,
for native perps that have a Hyperliquid spot pair, with **1k–10k USDC** of capital. "Tradable" means low
risk and decent returns; the owner decides from the evidence, so the backtester reports, it does not
judge. If it is good, the same no-arbitrage price later becomes an input to the GLFT market maker's fair
value, so the pricing code must be reusable outside the backtest.

The owner wants to see how results change under **assumptions of increasing realism** (interest rate,
fees, hedge instrument, execution), and the effect of **fee tiers**, because the tier is something the
owner can change.

## Theory as it applies to Hyperliquid (measured 2026-12-06)

- Premium p = (F − S)/S with S the oracle (note: the paper uses /F; Hyperliquid divides by the oracle).
- Hourly funding on native perps, verified exact (|err| ≤ 5e-11) on 30 days of BTC, HYPE, ZEC:
  Φ_h(p) = (p + clamp(i − p, −c, c)) / 8, with i = 1e-4 and c = 5e-4 (8-hour units), p = the hour's
  average premium as published in `fundingHistory`.
- Φ is weakly increasing (Assumption 3). For the rate r expressed in the same 8-hour units:
  x* = Φ⁻¹(r) = r + c·sgn(r − i) when r ≠ i (a point; Prop. 1), and the interval [i − c, i + c] when
  r = i (Prop. 2). The no-arbitrage price is F* = (1 + x*)·S (the Hyperliquid analogue of
  F = (1 − Φ⁻¹(r))⁻¹S, re-derived for the /S premium; the builder writes the derivation as a docstring
  and tests it). With round-trip proportional cost k, Prop. 3 gives the band
  F ∈ [(1 + x⁻)S − kF, (1 + x⁺)S + kF] (to first order).
- Deviation δ (the paper's eq. 17, Hyperliquid form) is the **premium-space distance from the
  no-arbitrage point**, not a Φ-implied rate (which is flat inside the clamp and would never return to 0):
  δ = p + c·sgn(i − r) − r = p − x*(r) in 8-hour units, annualised (× 3 × 365) for reporting. It is linear
  in p, so it crosses 0. When r = i exactly (Prop. 2 band), δ is the signed distance from p to the band
  [i − c, i + c] (0 inside). Entry threshold for cost k: |δ| > θ(k) per eq. 18–19 (≈ k in premium
  units, then annualised).
- **Φ changed over time.** The first BTC record (2023-05-12) does not fit today's formula. Each funding
  record carries p and the rate, so every hour is checked against Φ; hours that do not fit are flagged,
  and the report splits the sample at formula changes (regimes) instead of silently mixing them.
- HIP-3 perps use other parameters (`xyz:NVDA` pays half): out of scope (no Hyperliquid spot pair).

## Goals

1. A pure, reusable **pricing module**: Φ, Φ⁻¹, x*, F*, the cost band, δ, the per-record Φ check.
   Usable by the market maker later (`fair_value(oracle_px, r_8h)`), no pandas required for scalars,
   vectorised over numpy/pandas for series.
2. A **backtester** for the paper's strategy (open when |δ| exceeds the cost threshold, close when δ
   first returns to the target, default 0; §4.3) on a **realism ladder**, all levels sharing one core.
3. Reports that let the owner judge "low risk, decent returns" at 1k–10k: per coin × level × fee tier ×
   r assumption, with uncertainty, capital usage and liquidation distance.

## Non-goals

- HIP-3 perps; external exchanges; perps without a Hyperliquid spot pair.
- Live trading, order placement, the GLFT integration itself.
- Fetching an external interest-rate series (an hourly r series can be supplied as a file; no fetcher).
- A general multi-strategy event engine. `research/engine` (bar loop, single asset) is left as is.
- Level L3 (tick-level, collected data) is designed for here, but planned separately once at least
  ~3 weeks of oracle/BBO data exist.

## Anti-goals (failure even if it "works")

- Look-ahead: any decision using a value before its publication time. The hourly premium is an average
  over [h−1, h] published at settlement (h + ~50 ms); it cannot be traded at.
- A headline number picked as the maximum over the parameter grid. The full grid is reported; the
  owner sees every cell, and an out-of-sample split exists.
- Sharpe ratios with naive i.i.d. standard errors on overlapping, autocorrelated hourly returns.
- Mixing funding-formula regimes silently.
- A second copy of an existing helper (funding paging, candle chunking, stats, time parsing, data loading).

## Approaches considered (owner picked A, 2026-12-06)

- **A (chosen): one pure core + realism ladder.** Pricing, the open/close rule and two-leg P&L are pure
  functions over one time-indexed *market frame*; data adapters build the frame per level. Same core
  feeds every level and later the market maker.
- B: extend `research/engine` (single-asset float bar loop, one intent per asset): rejected, two legs,
  a stateful spread and tick data would rewrite most of it.
- C: tick-level event simulator first: rejected, needs weeks of new data and cannot use the 3.5 years
  of premium history.

## The realism ladder

| Level | Hedge S / marks | Costs | r | Directions | Data | Span |
|---|---|---|---|---|---|---|
| L0 paper-ideal | oracle; P&L per unit notional from premium + funding | none | constant | both | `load_funding` | 2023-05 → now |
| L1 fees | as L0 | fee tier per leg, Prop. 3 threshold | grid | both | as L0 | as L0 |
| L2 executable | Hyperliquid spot + perp hourly closes; spot spread cost from trades | tier fees + half-spread per fill | grid | long-spot only (default) | hourly candles + collected trades | 2026-05 → now |
| L3 tick (later plan) | BBO touch at decision time, intra-hour premium from `asset_ctx`, latency | as L2 + crossing the touch | grid | long-spot only | `load_bbo`, `load_asset_ctx`, `load_trades` | collection start → now |

- **L0/L1 P&L** (per unit perp notional, first order, documented as such): over each hour a short-perp /
  long-oracle position earns −Δp + Φ_h(p) − r_h; long-perp the negative. No price levels are needed,
  which is why L0/L1 run on funding history alone. The builder states the exact two-leg expression and
  the neglected terms in the docstring.
- **L0 vs L2 overlap check:** on 2026-05 → now both run on the same hours; the report shows both, so the
  cost of real execution (hedge basis spot-vs-oracle, spread, long-only) is visible as a difference.
- **L2 decision signal** is δ from the published premium (what funding pays on and what the theory
  says converges); the hourly perp and spot closes are used only for entry/exit marks. A variant that
  decides on the executable spread F/S_spot − 1 is reported beside it as a diagnostic.
- **L2 spread cost:** neither the arb perps nor their spot pairs are collected yet (hl-server's campaign is
  coins under $1M/day; checked 2026-12-06), so before the
  collector records them the spot half-spread is an assumption grid {0, 1, 2, 5} bp per fill, labelled as
  assumed; hours with collected trades use the measured eq. 22 estimate instead. Perp spread: measured
  from the collector's perp trades where present, else the same grid.
- **Short spot** at L2/L3 is off by default (Hyperliquid spot borrowing not verified); a flag enables it
  with an explicit borrow-cost assumption, reported as an assumption.

### Timing rule (L0–L2)

Decision at settlement h uses only records with time ≤ h. The position earns from the next mark: at
L0/L1 the entry and exit marks are the *next* hour's average premium (an entry somewhere inside hour
h+1), and funding accrues from settlement h+1 onward. At L2 the entry/exit marks are the hourly closes
of the bar after the decision. A no-lag variant exists only as a diagnostic (shows the look-ahead
bias), never ranked, mirroring `research/basis/estimator.py`.

## Assumption axes (each reported; "increasing realism" reads left to right)

- **r** (annual, converted to 8-hour units): `interest` = Hyperliquid's own 10.95 %/yr term (gives the
  Prop. 2 band, the widest no-trade zone), then a constant grid {0 %, 5 %, 10 %, 15 %}, then an optional
  hourly series from a CSV (time, r_annual). For the long-spot side r is the owner's opportunity cost on
  capital; reported returns are in excess of r.
- **Fee tiers:** a table (perp and spot maker/taker per Hyperliquid volume tier, plus maker rebates)
  copied from Hyperliquid's docs at build time with the date and URL in the module; one place. Each run
  sweeps tiers × {taker/taker, maker/maker, maker-perp/taker-spot, taker-perp/maker-spot}. The round-trip
  cost is k = 2(c_spot + c_perp) (+ spread at L2). Maker legs at L0–L2 assume a fill at the touch
  without adverse selection: optimistic, stated in the report; L3 tests it.
- **Entry threshold multiple** m ∈ {1, 1.5, 2} × θ(k) and **convergence target** ∈ a small grid around 0
  (the paper's Figure 6 profile), reported as a profile, not optimised.
- **Leverage on the perp leg** ∈ {1, 2, 3, 5}: capital = spot notional + perp notional / leverage.

## Metrics (per coin × cell, plus per year and per Φ regime)

- Hourly excess-return series on capital; annualised return, volatility, Sharpe with a
  heteroskedasticity- and autocorrelation-consistent standard error (Newey–West or Lo 2002) and a
  moving-block bootstrap CI (block length stated); max drawdown; number of trades; mean / p90 open-to-close
  hours; share of time in a trade; P&L split into spread convergence, funding, fees, spread cost.
- **Risk for "low risk":** worst adverse move of the underlying while a trade is open vs the perp leg's
  liquidation distance at each leverage (Hyperliquid maintenance margin per coin from `meta`); count of
  trades that would have been liquidated; longest trade; worst trade. At L0/L1 (no hourly prices before
  2026-05) the adverse move comes from **daily perp candles' high/low** (API, BTC from 2020), which covers
  the full sample at daily resolution; L2 uses hourly highs/lows.
- **Money terms:** all metrics are returns on capital; `ladder.csv` adds dollar P&L columns at 1k and 10k
  capital. Hyperliquid's minimum order notional is checked and reported, not swept (no capital axis).
- **Out-of-sample:** thresholds fixed on 2023-05-12 → 2025-05-31, evaluated on 2025-06-01 → now; both
  periods reported for every cell.

## Modules (new package `research/perp_arb/`; names final at plan time)

- `funding_function.py` — pure: Φ, Φ⁻¹, x*, `fair_value`, cost band, δ, `check_funding_records` (flags
  hours where rate ≠ Φ(p), returns regimes). No I/O.
- `fees.py` — the fee-tier table and `round_trip_cost(tier, legs)`; nothing else holds fee numbers.
- `spread.py` — effective spread from trades with aggressor side (paper eq. 22, floored at one tick),
  daily per coin; reads `data.load_trades`.
- `frames.py` — adapters producing the *market frame* (one row per decision time per coin: time, premium,
  funding rate, Φ-check flag, r, and for L2 perp/spot marks and spread). L0/L1 from `data.load_funding`;
  L2 from `research/data/candle_fetch.fetch_candles_chunked` (hourly, perp + spot) plus `spread.py`. The
  frame contract is what L3 will produce from collected data.
- `strategy.py` — pure state machine over a frame: positions per hour from δ, threshold, target,
  allowed directions, optional max hold.
- `accounting.py` — positions + frame + costs → hourly P&L components and trades list.
- `metrics.py` — the metrics above; reusable statistics (HAC Sharpe SE, block bootstrap) go into
  `research/stats.py`, not here.
- `report.py` + CLI command `arb-backtest` registered in `research/cli.py` (`QUICK_HELP`, README table):
  writes `arb_output/<UTC timestamp>/` with `ladder.csv` (every cell), `trades.csv`, `hourly.parquet`,
  `funding_check.csv` (regimes, mismatches), the exact input frames (repeatable after the candle API's
  5,000-bar window moves on), `summary.json` with config and a short disclaimer. Plain Python API too:
  `run_ladder(coins, start, end, config) -> pd.DataFrame` for Jupyter.
- **Pair discovery (owner: "I want to find more pairs"):** `pairs.discover_pairs(client) -> pd.DataFrame`
  lists every native perp ↔ Hyperliquid spot pair candidate: base-token name matches the perp (exact,
  `U`/`H`/`O`/`X`-prefixed wrapper, `k` prefix), spot mid within 1 % of the perp mid, with both 24 h
  volumes, the current spot-vs-perp deviation in bp, spot-pair age, and whether it is already in the
  curated table. Spot contexts are keyed by their `coin` field (they are not index-aligned with the
  universe; measured). CLI `arb-pairs` prints it. Promoting a candidate is an edit to the curated table.
- Coin → spot pair mapping: a small explicit table (BTC→`@142`, ETH→`@151`, SOL→`@156`, HYPE→`@107`,
  ZEC→`@272`, XMR→`@1193`, NEAR→`@496`, PUMP→`@188`, XPL→`@210`), validated at run time against
  `spotMeta` (pair exists, base token as expected) and failing loudly on a mismatch. Default coin set:
  the five liquid ones; the thin four by flag. Every pair except HYPE is a wrapped token (UBTC, UETH, …),
  so the table carries a `wrapped` flag and the report shows the spot-vs-oracle basis per coin.

## Data dependencies

- `data.load_funding` and the `funding_rate` table from the collection project are a **hard
  prerequisite**: this plan starts after that one is merged (one home for funding; no API shortcut).
  History is filled once by the owner with `backfill-funding` (tooling never writes to `hl_general`).
  Tests use fakes or `hl_general_test`; until the owner's backfill, real runs can use an export folder
  (`source=`).
- The collection project adds the nine spot pairs above to the collector's coin selection (BBO +
  trades), so L2 spread estimates and L3 have spot data.
- Hourly candles from the public API (read-only, `max_weight_per_min` pacing), saved with the run.

## Constraints

- Research frames are float64 in normal units, as `data.py` returns them (repo convention); exact
  integers stay in storage. Times are epoch ms UTC internally, UTC timestamps in frames.
- Repo rules apply: tests only on `hl_general_test`; read-only API; no secrets; stage by path; commit only
  when asked; `# shortcut:` markers for known limits.

## Calls made by Claude (owner may overrule)

- Package `research/perp_arb/`; output dir `arb_output/` (cost if wrong: a rename).
- Exit target 0 and entry threshold θ(k) as the paper's baseline; the rest are reported grids.
- Out-of-sample split date 2025-06-01 (roughly 2 years in, 1.5 years out).
- Long-spot-only default at L2+; short spot only behind a flag (cost if wrong: the L2 trade count is
  understated for negative-premium episodes).
- Maker legs assumed filled at the touch through L2 (optimistic; flagged in the report).
- L3 is a separate plan after ~3 weeks of collected data.

## Left to the builder

- The exact two-leg P&L expression and the δ formula's Hyperliquid form, with derivations in docstrings
  and tests against hand-computed cases.
- HAC lag choice and bootstrap block length (state them in the output).
- How Φ regimes before the current formula are modelled (fit the old formula if the records show a
  clean one, otherwise exclude those hours and say so).
- Module/test layout following the repo.

## Open risks

- The hourly premium is an average of ~5 s samples of an impact-price premium, so L0/L1 trade a smoothed
  series that already contains some spread cost; their numbers can be biased either way. L2 and L3
  measure it.
- Spot-vs-oracle basis: the Hyperliquid spot pair (UBTC etc.) is not the oracle; wrapped-token premia
  (XMR was 53 bp off today) can dominate at L2.
- Hourly candles start 2026-05-12 (5,000-bar window), so L2 has ~7 months; conclusions there are weak.
- Fee-tier numbers change; the table is dated.
