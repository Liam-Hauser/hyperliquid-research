"""Measurement of run_ladder: opt-in wall-time benchmarks (`-m perf`, never in the default suite) and a default-suite
memory test that compares peaks as a ratio (no absolute numbers)."""
import dataclasses

import pandas as pd
import pytest

from arb_fakes import synthetic_btc_client
from research.perp_arb.fees import FEE_TIERS
from research.perp_arb.ladder import LadderConfig, run_ladder
from test_arb_ladder import GOLDEN_CONFIG, golden_run

YEAR_HOURS = 8760
START = pd.Timestamp("2025-01-01", tz="UTC")
# one coin, small, and a grid big enough that the ladder rows are visible next to the frames
MEMORY_HOURS = 300
MEMORY_GRID = LadderConfig(levels=("L1",), rates_annual=(("5%", 0.05),), legs=("taker/taker", "maker/maker"),
                           threshold_multiples=(1.0, 1.5, 2.0), exit_targets=(0.0, 0.0002), leverages=(2, 3))


def run_synthetic_coin(monkeypatch, n_hours: int, config: LadderConfig):
    client = synthetic_btc_client(monkeypatch, n_hours, START)
    return lambda: run_ladder(["BTC"], START, START + pd.Timedelta(hours=n_hours), config, client=client, workers=1)


@pytest.mark.perf
def test_benchmark_golden_run(benchmark, monkeypatch):
    benchmark.pedantic(golden_run, args=(monkeypatch, GOLDEN_CONFIG, 1), rounds=1, iterations=1)


@pytest.mark.perf
def test_benchmark_one_coin_one_year_default_grid(benchmark, monkeypatch):
    run = run_synthetic_coin(monkeypatch, YEAR_HOURS, LadderConfig(levels=("L0", "L1")))
    benchmark.pedantic(run, rounds=1, iterations=1)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Task 5")
def test_ladder_peak_memory_does_not_grow_with_grid(monkeypatch, peak_traced_bytes):
    one_tier = dataclasses.replace(MEMORY_GRID, tiers=FEE_TIERS[:1])
    four_tiers = dataclasses.replace(MEMORY_GRID, tiers=FEE_TIERS[:4])
    _, peak_a = peak_traced_bytes(run_synthetic_coin(monkeypatch, MEMORY_HOURS, one_tier))
    _, peak_b = peak_traced_bytes(run_synthetic_coin(monkeypatch, MEMORY_HOURS, four_tiers))
    print(f"peak A (1 tier) {peak_a / 1e6:.2f} MB, peak B (4 tiers) {peak_b / 1e6:.2f} MB, ratio {peak_b / peak_a:.2f}")
    assert peak_b < 1.5 * peak_a
