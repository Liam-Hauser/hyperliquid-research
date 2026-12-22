"""Measurement of run_ladder: opt-in wall-time benchmarks (`-m perf`, never in the default suite) and a default-suite
memory test that compares peaks as a ratio (no absolute numbers)."""
import dataclasses

import pandas as pd
import pyarrow.parquet as pq
import pytest
from arb_fakes import synthetic_btc_client
from test_arb_ladder import GOLDEN_CONFIG, golden_run

from research import stats
from research.perp_arb.fees import FEE_TIERS
from research.perp_arb.ladder import LADDER_SCHEMA, ROW_GROUP_ROWS, LadderConfig, run_ladder
from research.perp_arb.metrics import BOOTSTRAP_RESAMPLES

YEAR_HOURS = 8760
FULL_HOURS = 31_000             # about the live campaign's hours per coin
START = pd.Timestamp("2025-01-01", tz="UTC")
# one coin, small, but big enough that a run's fixed overhead (~0.3 MB of extra tier rows and writer buffers) does not
# decide the ratio, with enough units that holding on to every unit's rows does
MEMORY_HOURS = 1200
MEMORY_UNITS = 16
MEMORY_GRID = LadderConfig(levels=("L1",), rates_annual=(("5%", 0.05),), legs=("taker/taker", "maker/maker"),
                           threshold_multiples=(1.0, 1.5, 2.0), exit_targets=(0.0, 0.0002), leverages=(2, 3))


def run_synthetic_coin(monkeypatch, out_dir, n_hours: int, config: LadderConfig):
    client = synthetic_btc_client(monkeypatch, n_hours, START)
    return lambda: run_ladder(["BTC"], START, START + pd.Timedelta(hours=n_hours), config, out_dir=str(out_dir),
                              client=client, workers=1)


@pytest.mark.perf
def test_benchmark_golden_run(benchmark, monkeypatch, tmp_path):
    benchmark.pedantic(golden_run, args=(monkeypatch, tmp_path, GOLDEN_CONFIG, 1), rounds=1, iterations=1)


@pytest.mark.perf
def test_benchmark_one_coin_one_year_default_grid(benchmark, monkeypatch, tmp_path):
    run = run_synthetic_coin(monkeypatch, tmp_path, YEAR_HOURS, LadderConfig(levels=("L0", "L1")))
    benchmark.pedantic(run, rounds=1, iterations=1)


def test_ladder_peak_memory_does_not_grow_with_grid_or_units(monkeypatch, tmp_path, peak_memory_bytes):
    """Peak bytes (traced plus Arrow's allocator, conftest) stay below 1.5x of the base run's when the grid gets 4x
    larger (4 tiers: more rows per unit) and when the units do (16 r labels: each unit is written and dropped before
    the next, so holding every unit's results fails this), after an unmeasured warm-up (one-time import allocations
    would inflate the first run).

    The bootstrap's _block_starts cache is measured apart (patched to the uncached draw here): it is bounded by
    maxsize entries of BOOTSTRAP_RESAMPLES x n/block_length int64 (the bound is printed), and on this tiny input
    it fills towards that bound only on the larger grid, which would hide the ladder's own growth."""
    cached = stats._block_starts
    entries = cached.cache_info().maxsize
    bound_bytes = entries * BOOTSTRAP_RESAMPLES * (FULL_HOURS // stats.default_block_length(FULL_HOURS)) * 8
    print(f"_block_starts: at most {entries} entries, <= {bound_bytes / 1e6:.0f} MB at {FULL_HOURS} hours")
    monkeypatch.setattr(stats, "_block_starts", cached.__wrapped__)
    base = dataclasses.replace(MEMORY_GRID, tiers=FEE_TIERS[:1])
    grids = {"base (1 tier, 1 r label)": base, "4 tiers": dataclasses.replace(base, tiers=FEE_TIERS[:4]),
             f"{MEMORY_UNITS} r labels (one unit each)": dataclasses.replace(
                 base, rates_annual=tuple((f"r{k}", 0.05) for k in range(MEMORY_UNITS)))}
    run_synthetic_coin(monkeypatch, tmp_path / "warm_up", MEMORY_HOURS, base)()
    peaks = {name: peak_memory_bytes(run_synthetic_coin(monkeypatch, tmp_path / str(k), MEMORY_HOURS, grid))[1]
             for k, (name, grid) in enumerate(grids.items())}
    base_peak = peaks.pop("base (1 tier, 1 r label)")
    print(f"base peak {base_peak / 1e6:.2f} MB; " + ", ".join(
        f"{name} {peak / 1e6:.2f} MB (ratio {peak / base_peak:.2f})" for name, peak in peaks.items()))
    for name, peak in peaks.items():
        assert peak < 1.5 * base_peak, name


# every other hour off Phi: a Phi regime per hour, so ~1200 regime periods per cell (the live coins have 350-442)
REGIME_HOURS = 1200
REGIME_GRID = LadderConfig(levels=("L1",), rates_annual=(("r0", 0.05), ("r1", 0.05)), legs=("taker/taker",),
                           threshold_multiples=(1.0,), exit_targets=(0.0,), leverages=(2, 3))


def same_fee_tiers(count: int) -> tuple:
    """Tiers that differ only in name: their cells share one computed key, so more tiers add rows, not compute."""
    return tuple(dataclasses.replace(FEE_TIERS[0], name=f"t{k}") for k in range(count))


def test_parent_peak_memory_does_not_grow_with_the_rows_per_unit(monkeypatch, tmp_path, peak_memory_bytes):
    """With worker processes (workers 2), the parent's peak bytes (traced plus Arrow's allocator, conftest; the
    workers are not traced) stay below 1.5x when every unit's ladder gets 4x more rows: base 32 tiers is ~77k rows
    per unit (over one row group, ROW_GROUP_ROWS), 128 tiers ~308k. The parent appends a unit's part file one row
    group at a time, so the rows per unit must not show; a parent that holds a whole unit's rows fails this."""
    client = synthetic_btc_client(monkeypatch, REGIME_HOURS, START, mismatch_hours=range(1, REGIME_HOURS, 2))

    def run(out_dir, tiers: int):
        config = dataclasses.replace(REGIME_GRID, tiers=same_fee_tiers(tiers))
        return lambda: run_ladder(["BTC"], START, START + pd.Timedelta(hours=REGIME_HOURS), config,
                                  out_dir=str(out_dir), client=client, workers=2)

    run(tmp_path / "warm_up", 32)()
    base_result, base_peak = peak_memory_bytes(run(tmp_path / "base", 32))
    large_result, large_peak = peak_memory_bytes(run(tmp_path / "large", 128))
    rows_per_unit = base_result.ladder_rows // 2
    assert rows_per_unit > ROW_GROUP_ROWS and large_result.ladder_rows > 3.5 * base_result.ladder_rows
    metadata = pq.ParquetFile(tmp_path / "large" / "ladder.parquet").metadata
    assert max(metadata.row_group(k).num_rows for k in range(metadata.num_row_groups)) <= ROW_GROUP_ROWS
    row_group_bytes = ROW_GROUP_ROWS * 8 * len(LADDER_SCHEMA)        # every column at 8 bytes: an upper bound
    print(f"parent peak: {rows_per_unit} rows per unit {base_peak / 1e6:.1f} MB, 4x rows {large_peak / 1e6:.1f} MB "
          f"(ratio {large_peak / base_peak:.2f}); one row group <= {row_group_bytes / 1e6:.1f} MB")
    assert large_peak < 1.5 * base_peak
    assert large_peak < 2 * row_group_bytes
