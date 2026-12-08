"""Measurement of run_ladder: opt-in wall-time benchmarks (`-m perf`, never in the default suite) and a default-suite
memory test that compares peaks as a ratio (no absolute numbers)."""
import dataclasses

import pandas as pd
import pytest

from arb_fakes import synthetic_btc_client
from research import stats
from research.perp_arb.fees import FEE_TIERS
from research.perp_arb.ladder import LadderConfig, run_ladder
from research.perp_arb.metrics import BOOTSTRAP_RESAMPLES
from test_arb_ladder import GOLDEN_CONFIG, golden_run

YEAR_HOURS = 8760
FULL_HOURS = 31_000             # about the live campaign's hours per coin
START = pd.Timestamp("2025-01-01", tz="UTC")
# one coin, small, and a grid big enough that the ladder rows are visible next to the frames
MEMORY_HOURS = 300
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
    larger (4 tiers: more rows per unit) and when the units do (4 r labels: each unit is written and dropped before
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
             "4 r labels (4 units)": dataclasses.replace(base, rates_annual=tuple((f"r{k}", 0.05) for k in range(4)))}
    run_synthetic_coin(monkeypatch, tmp_path / "warm_up", MEMORY_HOURS, base)()
    peaks = {name: peak_memory_bytes(run_synthetic_coin(monkeypatch, tmp_path / str(k), MEMORY_HOURS, grid))[1]
             for k, (name, grid) in enumerate(grids.items())}
    base_peak = peaks.pop("base (1 tier, 1 r label)")
    print(f"base peak {base_peak / 1e6:.2f} MB; " + ", ".join(
        f"{name} {peak / 1e6:.2f} MB (ratio {peak / base_peak:.2f})" for name, peak in peaks.items()))
    for name, peak in peaks.items():
        assert peak < 1.5 * base_peak, name
