# Arb ladder: bounded memory and fast compute (design, 2026-12-07)

Status: approved by the owner ("go", 2026-12-07) as the outline in the session; this note writes it down.

## Why
The first full live run (5 coins x 31k hours, default grid, `--workers 2`) reserved ~25 GB on a 16 GB laptop and
thrashed for over an hour without finishing. Cause, from the code and measurement:
- The ladder is a list of Python dicts, one per cell x leverage x period (~3M rows x ~50 fields), returned by
  pickling from the workers, held in the parent, then copied into one DataFrame and written as a ~GB CSV. Cells with
  the same `(m, k_fees, target)` key share the same metrics but each row is a separate dict.
- L2 fetches the same hourly candles once per (r label x assumed spread) = 20x, and builds 20 near-identical frames.
- Compute: profile of BTC L1 6 months (74 s): HAC Sharpe `_bartlett_sums` einsum 45 %, pandas trade building 15 %,
  `hourly_pnl` DataFrame 7 %, `capital_returns` 5 %, adverse moves 5 %, bootstrap 4 %.
- Memory was never measured at full scale; the "~0.4 GB per worker" claim covered compute only.

## Goals (budgets, measured on the live 5-coin x 31k-hour default grid, all levels)
- Peak memory: parent <= 0.5 GB working set, each worker <= 0.5 GB, independent of grid size (more r labels,
  tiers or spreads add rows on disk, not memory).
- Wall time: <= 10 min with `--workers 2` as the floor; owner asked for "as fast as it can": after the structural
  fixes, profile-driven passes continue until no function's own time is > 10 % of the run or a pass gains < 10 %.
- Zero repeated API calls: candles once per (coin, leg).
- Same numbers: ladder and trades equal to the pinned goldens at rtol 1e-12, except the HAC-derived columns
  (`sharpe_se`, `ann_vol_lr`, `sharpe_lr`) at rtol 1e-9 if their summation changes (see decisions).

## Memory rules (owner: "memory efficient like the collector, production grade")
Like the collector's writer: bounded buffers, stream to disk, never hold the whole dataset.
- Memory is O(one unit's arrays), not O(grid): a unit's results are flushed (Arrow table -> Parquet row group) and
  dropped before the next is taken; at most `workers` unit results are in flight.
- Compact dtypes: positions int8, row/cell/key indices int32, times int64 epoch ms in the hot path (no
  `DatetimeIndex` per call), label columns dictionary-encoded (one copy of each string), booleans as bool.
- Values stay float64 (money and statistics: no float32 precision loss).
- No silent copies: views/slices over the unit's arrays; no `DataFrame.assign` / `concat` per cell; caches hold only
  small arrays (the `_block_starts` lru_cache is bounded and its size reported in the memory test).
- Verified, not assumed: the tracemalloc ratio test (grid 4x -> peak < 1.5x) in the default suite, and per-process
  peak working set measured on the live full grid.

## Non-goals
No change to the strategy, accounting, metrics definitions, grid defaults or CLI flags (beyond output formats
below). No new dependencies at runtime.

## Design
1. **Inputs once.** One L2 base frame per coin (perp and spot hourly bars fetched once); the r label and assumed
   spread are column arrays applied to it, not separate frames. Funding frames per r label share all columns but
   `r_8h`.
2. **NumPy hot path.** `hourly_pnl`, trade extraction, `capital_returns` and adverse moves run on arrays; pandas only
   at the edges (inputs, the hourly/trades output of report cells).
3. **HAC via FFT.** `_bartlett_sums` gets the autocovariance sums from one real FFT per series (O(n log n), any lag
   count) instead of an (n x lags) einsum.
4. **Columnar, streamed results.** A unit computes metrics once per key into a small columnar table and expands
   cells x leverage x period with integer indices (no per-row dicts). Each unit's ladder part goes to disk as soon
   as it arrives (`ladder.parquet`, one row group per unit, deterministic unit order); report cells' hourly rows and
   trades likewise. The parent never holds the whole ladder; the summary reads only the columns/rows it needs.
5. **API.** `run_ladder(..., out_dir)` writes the report folder and returns the small tables (summary inputs,
   regimes, basis); `load_ladder(out_dir, filters)` reads ladder slices for notebooks.
6. **Measured in pytest.** `pytest-benchmark` (dev dependency) for opt-in wall-time benchmarks (`-m perf`, never in
   the default suite); a `tracemalloc` peak-memory fixture (NumPy reports to tracemalloc; memray has no Windows) for
   a default-suite ratio test: peak memory must not grow when the grid gets 4x larger.

## Decisions made on the owner's behalf (cost if wrong)
- `ladder.csv` becomes `ladder.parquet` (~3M rows is not a CSV); the README/report docs say how to open it — cost:
  Excel users need one line of pandas/duckdb.
- FFT summation for HAC may move `sharpe_se`/`ann_vol_lr`/`sharpe_lr` by ~1e-13 relative; goldens for those columns
  compare at rtol 1e-9 — cost: none statistically; a real bug below 1e-9 would hide (impossible to matter).
- Budgets above are mine; the owner said "very low CPU and memory" without numbers.

## Result (live, 2026-12-08, commit 48fcce9)
Full default grid, 5 coins x 2023-05-12..2026-12-07, `--workers 2`: wall 9.8 min (was ~2 h single core and a
25 GB blow-up; 17 min before the final fix wave), parent peak 0.38 GB working set, workers 0.34 GB, 9.85M ladder
rows (ladder.parquet 120 MB). Every run records these in summary.json `resources`.
Open (owner): ~95 % of ladder rows are `regime_*` periods of BTC/ETH/SOL (350-442 Phi regimes per cell). L2 candles
come from the API's ~5000-hour retention, so L2 covers only the last ~7 months and moves with the run date.
