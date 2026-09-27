# Cross-venue basis screener (Phase A) — design

Status: draft for owner review. Not yet implemented. Revised once after an independent subagent review of an earlier draft (verdict on that draft: rework; the findings are folded in below and called out where they changed the design).

Parent spec: `2026-09-10-research-platform-design.md` ("the parent spec"). This spec **amends** the parent's scope (§4 below) and otherwise follows its conventions: pure units, one query layer, honest about approximation, 1h candles, disclaimers on every output.

## 1. Purpose

The owner traded a weekend cross-venue basis strategy on Hyperliquid HIP-3 builder dexes from 2026-01-10 to 2026-05-26 (net +$1,755.59 after fees, +$59.13 funding, on $1,745.64 deposited; peak gross exposure about $78k, roughly 13x median gross leverage while sized). The same underlying was listed on several dexes (`km`, `cash`, `xyz`, `flx`); the owner bought the cheaper listing, sold the richer one, kept equal dollars on both legs, and unwound around the weekly TradFi closure. Execution was manual or UI-driven (no client order IDs; 95 of 894 distinct orders were web-UI market orders), about 110 fills per weekend, mostly taker.

Two questions this work answers, in order:

1. **Does the edge still exist?** As of 2026-09-25 the venues the owner traded are mostly gone (§2). What remains must be measured, not assumed.
2. **Can it be approached systematically?** A repeatable screener first (this spec, Phase A); a backtester second (a later spec, Phase B); a live gap collector on the owner's always-on laptop third (Phase A2, designed for here, built later).

All data and results live in the shared reference PostgreSQL/TimescaleDB database, through SQLAlchemy models and the `alembic_research` chain. All future research shares that one database.

## 2. Facts established (verified 2026-09-25 against the public `/info` API and the repo)

- Of 10 builder dexes, only `xyz` (109 live markets), `para` (29), `io` (8) and `mkts` (4) have live markets (`isDelisted` absent/false and `dayNtlVlm > 0`). `km`, `cash`, `flx`, `vntl`, `hyna`, `abcd` have zero. Their S&P 500, gold, silver, Tesla and oil markets are delisted with zero volume. **The `isDelisted` key is absent, not false, on live markets** — code must use `.get("isDelisted", False)`.
- Delisted markets still return full candle history (e.g. `km:US500` 3,746 hourly bars to 2026-06-17; `cash:USA500` to 2026-07-02).
- `candleSnapshot` returns at most the **5,000 most recent** bars per request: 1h reaches back about 208 days; 15m about 52 days. A request whose range exceeds the cap silently loses the *oldest* bars.
- The API's candle record carries `t` (bar **open** time, epoch ms) and `T` (close time minus 1 ms). The repo's `backfill_candles` stores `t` as `server_time`, while `schema.py` and the parent spec call it "bar close" (see §6.1).
- Live on two or more dexes today: `xyz:SP500` vs `mkts:US500` (×10 scale; raw marks about +37 bps richer on `xyz`; only about 12 weekends of overlap because `xyz:SP500` candles start 2026-03-18 and `mkts:US500` starts 2026-07-01), and about ten thin `xyz` vs `para`/`io` pairs (SNDK, DRAM, NBIS, EWY, AVGO, IREN, CRWD, AAOI, UNITREE, NET, RDDT), whose second venue mostly trades under $3M/day (`io:SNDK` about $15M/day).
- `km` (ends 2026-06-17) and `mkts` (starts 2026-07-01) never overlap, so a price-overlap check cannot link them.
- **State of the shared reference database is not known to the author.** The author has not inspected it and this spec makes no claim about which tables or rows exist there; the owner verifies (and runs) every reference-database operation. What the repo itself shows: the `alembic_research` chain has head `fd22e278e14f`, and `assets` is owned by another Alembic chain.

## 3. Goals and non-goals

Goals:

- A screener that discovers live and historical multi-listed markets, groups equivalent ones, and reports how large and how persistent cross-venue gaps are **around each weekly closure**, with the evidence needed to judge whether an edge exists after fees (§7-§8).
- An estimator that cannot flatter itself: lagged entry, placebo windows, confidence intervals, and a full sensitivity surface instead of a single tuned number.
- Persistence in the shared reference database via the existing conventions; nothing that forces a redesign when the backtester (Phase B) and collector (Phase A2) arrive.

Non-goals (Phase A):

- Placing orders, paper trading, or any `/exchange` call. The repo stays read-only against Hyperliquid.
- The backtester and the live collector (both specified in outline in §11 so the data model does not need rework).
- Funding-carry modelling, order-book / queue simulation, holiday calendars, per-hour intra-weekend re-entry logic.
- Registry/run-history tables, a PDF report, and `--live` book-walking. Deferred until the estimator survives the checks in §8 (independent review: "four new tables … built before the core estimator is validated" was over-building).

## 4. Amendment to the parent spec

The parent spec says cross-venue, multi-leg ideas "are out of scope entirely, not a deferred phase of this spec" (§1) and that it "covers single-asset ideas only, full stop" (§3). A sibling package does not sidestep that, so this amendment changes the wording, and the change must be approved together with this spec:

- Parent §1 and §3: scope is widened from "single-asset ideas only" to "single-asset ideas run by `SimulationEngine`, plus cross-venue pair research under `research/basis/`". `SimulationEngine`, `Idea`, `ExecutionModel` and `AssetState` are **unchanged**; joint two-leg state lives only in `research/basis/` (and later a separate pair engine in Phase B).
- Parent §4 (package layout) gains `research/basis/`; §10.6 gains the repository functions in §6.3 below (same file, no second query layer).
- Parent §10.3 and `schema.py` docstrings: `Candle.server_time` is the bar **open** time (§6.1), and `alembic_research/env.py`'s `OWNED_TABLES` plus the "two tables this chain owns" docstrings are updated whenever a later phase adds tables (§10).

## 5. Package layout

```
research/basis/
  universe.py      discover_markets(client, include_delisted) -> list[MarketInfo]
  equivalence.py   group_markets(markets, candles) -> (groups, rejected)   # scale detection + guards (§9)
  calendar.py      pure: US venue-calendar weekly closure windows (America/New_York, DST-aware)
  gap_series.py    pure: aligned hourly bars + scales -> signed gap series (usable-hour rule)
  estimator.py     pure: per-weekend gap paths, lagged-entry P&L, placebo, sensitivity surface
  stats.py         pure: bootstrap CI, hit rate, sign persistence, ranking rules
  screener.py      Screener: orchestrates discover -> group -> load -> estimate -> rank
  reporting.py     writes screen_output/<timestamp>/{pairs.csv,windows.csv,gap_paths.csv,summary.json,DISCLAIMER.txt}
research/data/repository.py   + aligned_pair_series(...)   (extended, not a new module)
research/data/hl_market_client.py   + perp_dexs(), meta_and_asset_ctxs(dex), per-invocation cache, pacing, 429 backoff
research/data/backfill.py     + chunked candle backfill with truncation detection (§6.2)
research/cli.py               + `screen` subcommand
tests/research/basis/         mirrors the package
```

**Post-implementation note (2026-09-27):** a `/simplify` pass after Phase A landed found that `universe.py`, `equivalence.py`, `sources.py` (candle sourcing) and `stats.py` contain no weekend/gap/basis-specific logic, so a future single-asset or different cross-venue idea would otherwise have had to depend on `research.basis` to reuse market discovery, equivalence/scale matching, candle sourcing or bootstrap statistics. They moved to the shared layers: `research/data/universe.py`, `research/data/equivalence.py`, `research/data/candle_source.py` (renamed from `sources.py`), and `research/stats.py`. `calendar.py`, `gap_series.py`, `estimator.py`, `screener.py`, `reporting.py` and `screen_cli.py` stayed in `research/basis/` — they are genuinely weekend/gap-specific. Tests moved with their modules (`tests/research/data/`, `tests/research/test_stats.py`); `tests/research/basis/` now holds only the basis-specific tests.

No new database tables in Phase A: it uses `assets`, `candles` and (optionally) `funding_rate_history` from the existing chain. Prerequisite: that chain must be applied wherever the screener runs; the owner confirms whether it already is and performs any migration (§10).

## 6. Data layer changes

### 6.1 Candle time semantics (independent review finding, confirmed in code)

The API's `t` is the bar **open**. `backfill_candles` stores `int(r["t"])` in `server_time`, but `schema.py` and the parent spec §5/§10.3 describe it as the bar close, and the draft of this spec repeated that. Decision: keep `server_time` = bar open time (lossless, matches the API and keeps the dedupe key exact) and amend the docs. Bar close = `server_time + interval`. `gap_series` and `calendar` operate on open time and treat a bar as belonging to the hour it covers.

Side finding, **not fixed here**: the parent spec's `bar_series` floors funding-print times onto candle boundaries. A funding print stamped `01:00:00` settles the hour that just ended (the `00:00` bar), yet flooring pairs it with the `01:00` bar. Phase 1 backtests may misattribute funding by one bar. Recorded as an open item for a separate fix (§12).

### 6.2 Chunked backfill and the 5,000-bar cap

`backfill_candles` makes one unpaginated request; a wide `--start` silently drops the oldest bars (the API returns the most recent 5,000). Change: split `[start, end]` into chunks of at most 4,000 bars, request newest-to-oldest (or oldest-to-newest with overlap), and **assert** that the first returned bar is within one bar of the requested start; otherwise log a truncation warning and return it in the run summary rather than proceeding silently. Empty responses for a range before a market's listing are normal and are not errors.

### 6.3 Repository

`aligned_pair_series(session, coin_a, coin_b, start_ms, end_ms, interval="1h")` returns rows `(open_time, close_a, close_b, vol_a, vol_b)` from an inner join on `(interval, server_time)`. `repository.py` stays the only place queries are written (parent §10.6).

### 6.4 Client

The client gains `perp_dexs()` and `meta_and_asset_ctxs(dex)`, an in-process cache keyed by request payload for the life of a CLI run (the parent spec §10.1 claims this caching but the code does not do it), a minimum spacing of 0.4 s between requests, and exponential backoff on HTTP 429 (the live API returned 429s when called quickly). `ensure_asset` is called per candidate leg; with caching this is one `perpDexs` call plus one `meta` call per dex rather than three uncached calls per asset.

`ensure_asset` also needs the delisting state from `meta` (`isDelisted`) to set `assets.is_delisted`; today it sets none of `is_delisted`, `is_active`, `max_leverage`, `synced_at`. This is a small extension to an existing function and must be covered by its existing tests.

## 7. Definitions (normative)

- **Market**: `(dex, ticker)`, wire name `dex:ticker` == `assets.name` (verified: longest live name is 14 characters, fits `VARCHAR(32)`). **Leg**: a market plus `price_scale` `s` (§9). Normalised price `p~ = close * s`.
- **Pair**: two legs of one group. **Canonical order: leg A has the lower `coin_id`.** Ordering must not depend on run-time liquidity (review finding: liquidity-based ordering flips A/B between runs).
- **Gap** (bps, A-minus-B convention): `gap_t = 1e4 * (p~A_t - p~B_t) / ((p~A_t + p~B_t) / 2)`. Positive means A is richer. Example: A=100.20, B=100.00 gives +19.98 bps.
- **Usable bar**: both legs have `volume * close >= min_bar_notional_usd` (default $1,000) in that hour. A single tiny print does not make a price (review finding: `volume > 0` is too weak). Unusable bars are missing data; nothing is interpolated.
- **Direction and gross P&L** for a position entered at gap `g_in` and exited at gap `g_out`, with `d = +1` (short A, long B) when the decision gap is positive and `d = -1` otherwise:
  `gross_bps = d * (g_in - g_out)`, in bps of **one leg's notional** (equal notional on both legs). Hand-checked: A=100.20/B=100.00 in, A=100.05/B=100.00 out, d=+1 gives 19.98 - 5.00 = 14.98 bps, equal to the true P&L of 0.15 on 100.1. The reversed case A=100.00/B=100.20 in, A=100.10/B=100.05 out, d=-1 gives 24.97 bps, again equal to the true P&L. This is first-order: it ignores common-mode drift (about `gap * weekend_return`, roughly 1.5 bps for a 30 bps gap and a 5% move) and unequal unit sizing.
- **Costs**: `cost_bps = 2 * (fee_A + fee_B) + 2 * (slip_A + slip_B)`, i.e. four fills. Defaults: `fee = 1.0` bps per fill (owner's realised taker fill cost was 0.78-0.86 bps, maker 0.29 bps, so 1.0 is conservative on fees alone), `slip = 0` bps in the screener (documented as optimistic; the estimator reports a sensitivity to slippage 0/1/2/3 bps per side).
  `net_bps = gross_bps - cost_bps`.

## 8. Estimator (the part the review changed most)

### 8.1 Why the earlier design was wrong

The first draft measured one entry gap and one exit gap per weekend on a fixed UTC window (Fri 20:00 to Mon 03:00) and asserted a ~+33 bps calibration target from the owner's fill-level gaps. The reviewing subagent ran that exact rule on real hourly candles (Mar-Jun 2026) and **reported** a median gross of about 0 bps per weekend (-0.3 to -2.5 across four pairs). That figure has not been independently reproduced by the author; reproducing it is the first check in Milestone 1. The owner's actual behaviour also differs from the model, and these two points were verified directly from `hl_data/fills.csv`:

- The owner traded actively through the weekend: 1,533 fills on the three S&P coins over about 14 weekends (roughly 110 per weekend); opens were 294 fills ($258k) on Saturday and 603 fills ($389k) on Sunday, only 49 on Friday and 2 on Monday. It was not one hold from Friday to Monday.
- The owner's last S&P close each week fell between Sunday 22:00 and 23:59 UTC in 10 of 14 weeks (the CME Globex reopen: 22:00 UTC in US summer time, 23:00 in winter). The other four were Sunday 10:53, Sunday 11:54, Monday 14:19 and Tuesday 13:00 UTC. Monday 03:00 UTC is none of these, so exiting at 03:00 measures a gap that has already collapsed.
- A fixed UTC window ignores US daylight-saving time (the equity close is 20:00 UTC in summer, 21:00 in winter). The 79.8% "share of volume" justification does not discriminate between windows (Sat-Sun alone is 69%; Fri 20 to Mon 15 is 87%).
- The estimator was biased upward by construction: `|g_in| - d*g_out` is positive in expectation even for noise, decision and entry were read from the same bar (a one-bar lag flips the medians to about -2.5 bps), and mid-week placebo windows looked as good as weekends.

The estimator below removes those biases and reports the evidence instead of one favourable number.

### 8.2 Calendar

`calendar.py` uses `zoneinfo("America/New_York")`. The reference closure is from **Friday 17:00 ET** (index futures close) to **Sunday 18:00 ET** (Globex reopen), 49 hours, followed by the interval to the **Monday 09:30 ET** cash open. Positions are described by *hours since the Friday close* `h`, so results line up across DST changes (including 2026-03-08 and 2026-11-01). US holidays that extend a closure are not modelled in Phase A and are listed as a limitation; windows overlapping the known 2026 US holidays are flagged in `windows.csv` for later analysis.

### 8.3 Procedure per pair and per weekend

1. Build the usable gap path `g(h)` on the hourly grid for `h = 0 ... 64` (Fri 17:00 ET to Mon 09:00 ET, the last whole hour before the 09:30 cash open). Missing hours stay missing.
2. **Lagged entry:** the direction `d` is decided from the bar at hour `e` (`d = sign(g(e))`, only if `|g(e)| >= theta`), and the position is entered at the **next usable bar** (`e + 1`), so `g_in = g(e + 1)`. Nothing observed at or after `e + 1` can influence `d`. A `--no-lag` diagnostic exists only to show the size of the bias; it is never used for ranking.
3. Exit at hour `x` (`g_out = g(x)`). The report contains the **full sensitivity surface** of median net over `(e, x)` for `e` in a small grid and `x` in a small grid, plus `theta` in {0, 5, 10} bps. The single "headline" cell is **pre-declared from the owner's fills, not tuned**: `e = 1` (one hour after the Friday close) and `x = 50` (one hour after the Sunday reopen), `theta = 0`. Reports state that the surface maximum is not a result.
4. **Placebo windows:** the identical procedure with the same relative offsets, started at **Tuesday 17:00 ET** each week (mid-week, equities open, no closure). Report the weekend median, the placebo median, and the **excess** (paired by week) with a bootstrap confidence interval. An edge that a mid-week window shows equally is not a closure effect.
5. **Windows are not dropped** because of run length or missing hours after the entry decision (that conditions on the future). A window is valid only if the entry bar and exit bar are usable. `n_windows` counts calendar weekends, not fragments split by thin bars.

### 8.4 Statistics and ranking

- Per pair report: `n_windows`, median and mean net bps, hit rate (`net > 0`), sign persistence (share of windows whose `d` equals the modal `d`), 90th-percentile `|gap|` in closure vs open-market hours, per-month medians (the trend that answers "does it still exist?"), the sensitivity surface, the placebo excess, and per-leg traded notional over the windows (from candle `volume * close`, not a single-day snapshot).
- **Bootstrap** 95% confidence interval for the median net and for the placebo excess, resampling weekends (B = 2,000, fixed seed).
- **Ranking rule**: pairs need `n_windows >= 12`, minimum leg traded notional over windows of at least `--min-window-notional-usd` (default $200k), and the lower bound of the excess confidence interval must be reported next to the point estimate. Pairs below the thresholds are listed and unranked. The report states the number of pairs screened and that ranks are descriptive; there is no multiple-comparison correction, so a top-ranked thin pair on 12 weekends is a lead, not a finding.
- **Live liquidity** (current `dayNtlVlm` / open interest) appears only as an informational `live_now` column, never as a filter applied to history (look-ahead and single-day noise, per review).

### 8.5 Calibration against the owner's fills (reported, not a gate)

An optional `--fills-csv hl_data/fills.csv` computes, per weekend and pair, the owner's realised net bps of opened notional (fills-derived, one leg) and prints it next to the screener's headline-cell estimate for the same weekends. The two are expected to differ (the owner traded actively, intra-weekend, at prices hourly closes cannot resolve). The report shows the difference and does not treat it as a pass/fail test (the first draft's "the tool is wrong if it misses" gate was rejected: it asked a hold model to reproduce an active strategy).

## 9. Equivalence grouping

1. **Candidates:** identical ticker across dexes (case-insensitive), or members of one alias set in `aliases.py` (a small curated dict: `SP500/US500/USA500`, `CL/OIL/USOIL/WTI/WTIOIL`, `XYZ100/USA100`). Aliases only propose; numeric checks decide.
2. **Scale:** for each leg against the group's reference leg (the leg with the most overlapping usable hours), `k = round(log10(median(p_ref / p_leg)))` over overlapping hours and `s = 10^k`.
3. **Accept** only if `|median_ratio / 10^k - 1| <= 3%` and the Pearson correlation of hourly log-returns is at least 0.90 over at least 48 overlapping hours.
4. **Rejected candidates are returned and printed** (`ambiguous`, `no_overlap`, `ratio_off`, `low_corr`), never silently dropped or included. Oil legs that sit on different contract months are *expected* to be rejected. `km` and `mkts` (no overlap) are reported as `no_overlap` and stay separate groups.
5. The scale is stored per result row in the output (`windows.csv`, `pairs.csv`), so a later re-detection cannot change past results.

## 10. Database, migrations and process gates

- **Phase A adds no tables.** It needs the existing `alembic_research` chain (`01e785e5d6b2` then `fd22e278e14f`) applied to the reference database, and `assets` rows created through `ensure_asset` (§6.4).
- **Owner approval gate, explicit:** applying the chain and writing `assets` rows to the **shared reference database** happens only after the owner approves the exact command and URL. The README warns that any `alembic_research` command without `-x db_url=` silently targets the shared reference database. Implementation plans must run against `research_test` first.
- **Risk to decide before writing `assets` rows:** `assets` belongs to another Alembic chain and to a recorder that may later sync the same table. Rows created here compute `asset_index = 100000 + perp_dex_index*10000 + index_in_meta` (parent §10.1); if the recorder computes the same value for the same market there is no conflict, otherwise `uq_assets_asset_index` could collide. Confirm the recorder's convention (or that no recorder exists yet) before the first write.
- **Future tables** (Phase A2 / B; `OWNED_TABLES` in `alembic_research/env.py` and the "two tables this chain owns" docstrings are updated in the same migration, `down_revision = 'fd22e278e14f'`, FKs named `<table>_<col>_fkey`, `deferrable=True`, `coin_id` typed `Integer` to match `assets.id`, epoch-ms `BIGINT` times):
  `equivalence_groups`, `group_legs` (registry, scale stored per row), `screen_runs`, `screen_pair_results` (UNIQUE `(run_id, coin_a, coin_b)`, indexes on FK columns, pair stored as lower/higher `coin_id`, nullable liquidity columns), `basis_windows` (one row per pair per weekend: entry/exit timestamps, `g_in`, `g_out`, `d`, net bps, scale used — the table the backtester reads), and `live_gap_snapshots` (a **hypertable** created via `create_hypertable` in its own migration: `(ts, coin_a, coin_b)`, mids, best bid/ask on both legs, gap; plain tables elsewhere, matching parent §10.3).

## 11. Phases

- **Phase A (this spec):** everything in §5-§9, no new tables.
- **Phase A2 (collector, separate spec):** a long-running process on the owner's always-on laptop, `python -m research.cli collect`, run under Windows Task Scheduler with automatic restart, polling the live pairs about once a minute (public mids/BBO; no key) into `live_gap_snapshots`. Its purpose is to make intra-weekend behaviour measurable at trading resolution, which hourly candles (and 15m for only about 52 days) cannot provide. Heartbeat and gap-detection are part of that spec.
- **Phase B (backtester, separate spec):** a two-leg pair engine that consumes `basis_windows` / aligned pair series and adds an execution model with slippage and (optionally) funding from `funding_rate_history`. It is a new engine beside `SimulationEngine`, per §4.

## 12. Limitations and open questions

- Hourly closes are a coarse proxy for executable prices; thin venues can print stale closes (mitigated only by the usable-bar notional rule). Slippage and spread are absent from the base net figure and dominate on venues under $3M/day.
- Only the weekly closure is modelled; US holidays lengthen closures and are only flagged.
- Sample sizes are small: `xyz:SP500` vs `mkts:US500` has about 12 weekends; `xyz` vs `para`/`io` pairs have similar or shorter histories. Bootstrap intervals will be wide, and that is an honest outcome.
- Funding is not in the net figure. Overnight holds pay or receive funding (owner realised +$59.13 on ~$1.9k gross).
- Multiple comparisons: about a dozen pairs are ranked on 12-30 weekends each; ranks are descriptive.
- The Phase 1 funding-to-bar attribution question in §6.1 is unresolved and out of scope here.
- Whether a `km` to `mkts` successor link is worth modelling is undecided; they cannot be linked numerically today.
- The `assets` write risk in §10 is unresolved until the recorder's convention is confirmed.

## 13. Outputs and disclaimer

`screen_output/<timestamp>/`: `pairs.csv` (one row per pair), `windows.csv` (one row per pair per weekend), `gap_paths.csv` (gap by hours since close, per pair, median and quartiles), `summary.json`, `DISCLAIMER.txt`. The verbatim disclaimer is in `summary.json` and the sidecar, not in a comment row inside a CSV (a comment row breaks parsers; parent §13 puts it in `summary.json`):

> Absolute figures are not predictive of live performance: the screener uses hourly candle closes, assumes no slippage or spread beyond the stated fee assumption, ignores funding and queue position, and treats each weekend as one independent sample. Rankings are descriptive and not corrected for multiple comparisons.

## 14. CLI

```
python -m research.cli screen --start 2026-01-01 --end 2026-09-25
    [--universe all|live] [--min-bar-notional-usd 1000] [--min-window-notional-usd 200000]
    [--fee-bps 1.0] [--slippage-bps 0] [--theta-bps 0] [--entry-hour 1] [--exit-hour 50]
    [--fills-csv PATH] [--no-lag] [--out-dir screen_output]
```

`--universe all` (default for historical screening) includes delisted markets so the km/cash/xyz history is visible; each pair carries a `live_now` flag. `--interval` other than 1h remains a hard error (parent §10.7); 15m is added later as an explicit option because it covers only about 52 days. `backfill` is reused; `screen` calls it for candidate legs only.

## 15. Testing

Pure unit tests with hand-built fixtures: gap sign and A/B canonical order; the two hand-checked P&L cases in §7; scale detection (×10, ×1, and rejection of ratio-10-but-uncorrelated pairs); calendar windows across the 2026-03-08 and 2026-11-01 DST changes (Fri 17:00 ET maps to different UTC hours); lagged entry (results at hour `e` unchanged when bars after `e` are perturbed — the no-look-ahead property); placebo windows non-overlapping with the weekend; usable-bar filtering; bootstrap determinism under a fixed seed; window validity with missing bars. Client tests with recorded fixtures for `perpDexs` / `metaAndAssetCtxs` including the absent `isDelisted` key; backfill tests for chunking and the truncation assertion (oldest bars missing raises the warning). A synthetic two-leg golden test with a planted weekend gap and a planted mid-week gap (planted weekend gap must show a positive excess over placebo; a gap present equally mid-week must show none). DB tests use the existing `research_test` database. One `@pytest.mark.live` read-only smoke test.

## 16. Milestones

1. Pure units and tests: `gap_series`, `calendar`, `estimator`, `stats`, with the golden test. First check on real data: reproduce the reviewer-reported ~0 bps median gross for the *unlagged* fixed-window rule on `xyz`/`km`/`cash` S&P candles (confirming or refuting §8.1), and show what lagged entry and the placebo do to it.
2. Client, backfill (chunking, truncation check, candle-time docs) and repository extension, against fakes.
3. **Gate:** owner approves the exact migration command and target; apply the chain to `research_test`, then (on approval) the reference database.
4. `universe` and `equivalence`, run against the live API.
5. `screen` CLI, reporting, and the first real run: the answer to "does the edge still exist?", the placebo excess with intervals, and the calibration comparison from §8.5.

## 17. Clarifications made while planning (supersede the earlier text where they differ)

1. Exit is expressed as elapsed hours after the Sunday 18:00 ET reopen (default 1) and entry as elapsed hours after the Friday 17:00 ET close (default 1). This is §8.3's "x = 50" made DST-exact (the Friday-close-to-reopen span is 48, 49 or 50 elapsed hours).
2. Entry is exactly the bar closing at entry-hour + 1, not "the next usable bar"; an unusable entry bar invalidates that weekend (choosing the next usable bar would condition on the future).
3. Chunking (at most 4,000 bars per request; a response of 5,000 or more bars is an error) replaces §6.2's "first bar within one bar of the requested start" check, which misfires for markets listed after the start.
4. Canonical pair order is lexicographic by wire name, not lower `coin_id`; future persisted tables store lower/higher `coin_id`.
5. `screen --source api` (in-memory, no database) is added beside `--source db`.
6. Extra outputs: `surface.csv`, `rejected.csv`, and `calibration.csv` (with `--fills-csv`).
7. Scale is relative to the reference leg (most bars; ties by name), so a pair's scales can be `(1.0, 0.1)`; the gap is identical.
8. Milestone 1's "reproduce the reviewer's ~0 bps" check is done in spirit via `--no-lag` and the placebo.
9. `aligned_pair_series` is implemented for Phase B; the Phase A screener aligns in memory.
10. `ensure_asset` writes `is_delisted` and `is_active` only, and does not update an existing row.
11. Parent §10.6 is amended accordingly: `research/data/repository.py` gains `aligned_pair_stmt` / `aligned_pair_series` (same file, no second query layer).
12. The API retains only about the 5,000 most recent hourly bars per market (verified 2026-09-25), so chunking cannot recover old bars of long-lived markets; each run records per-leg coverage (`legs.csv`, `retention_limited`) and saves the candles it used (`candles/*.csv`).
13. Ranking eligibility also requires `n_paired >= min_windows`; `edge_supported` requires the net-median and excess-over-placebo interval lower bounds above 0; the spec's `n_windows` is implemented as `n_traded`.
14. Also implemented from the spec: `live_now`, `touches_holiday` (2026 NYSE closures), slippage sensitivity at 0/1/2/3 bps (`net_at_slip_*`), scales in `windows.csv`, `monthly.csv`, an opt-in live smoke test.
15. Scale detection uses usable bars only and picks as reference the leg that the most others agree with.
16. `screen --source` defaults to `api`; `--source db` requires `--confirm-db-write`.
