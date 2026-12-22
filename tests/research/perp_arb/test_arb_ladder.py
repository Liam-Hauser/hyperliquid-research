"""run_ladder / report folder tests on the Task 6 one-trade case.

Frame: premiums [.0013,.0043,.0033,.0018,.0012,.0013] with Phi-exact hourly rates. r = 87.6 %/yr -> r_8h .0008 > i,
so x* = r + c = .0013 and delta = p - .0013 = [0, .003, .002, .0005, -.0001, 0]. One tier with k = 2(.0007 + .0003)
= .002, m 1 -> theta .002: row 1 enters short (held from row 2), row 4 closes (held [0,0,-1,-1,-1,0]). Per unit
notional the trade earns convergence .002, funding .0006, rate -.0003, fees -.002: total .0003. On capital at L = 2
(1 + 1/L = 1.5): (.0003 - 3 x .0001/2 margin cost) / 1.5 = .0001 -> $0.10 at 1k; components are on capital too
(convergence .002/1.5, fees -.002/1.5).
"""
import dataclasses
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
from arb_fakes import (
    DAY0_MS,
    HOUR_MS,
    SPOT_META,
    exit_worker_process,
    fake_client,
    funding_frame_rows,
    hourly_candles,
    raise_worker_thread_variables,
    synthetic_btc_client,
)

from research.perp_arb import frames, ladder
from research.perp_arb.fees import FEE_TIERS, FeeTier
from research.perp_arb.frames import UNKNOWN_COIN_PREFIX
from research.perp_arb.funding_function import funding_rate_hourly
from research.perp_arb.ladder import LadderConfig, load_ladder, run_ladder

PREMIUMS = [0.0013, 0.0043, 0.0033, 0.0018, 0.0012, 0.0013]
RATES = [0.0001, 0.000475, 0.00035, 0.0001625, 0.0000875, 0.0001]
TIER = FeeTier("t", perp_taker=0.0003, perp_maker=0.0, spot_taker=0.0007, spot_maker=0.0)
L1_CONFIG = LadderConfig(levels=("L1",), rates_annual=(("x", 0.876),), tiers=(TIER,), legs=("taker/taker",),
                         threshold_multiples=(1.0,), exit_targets=(0.0,), leverages=(2,))


@pytest.fixture
def funding_loads(monkeypatch):
    calls = []

    def load(coins, start, end, *, source=None):
        calls.append(coins)
        return funding_frame_rows("BTC", "2025-01-01", PREMIUMS, RATES)

    def no_trades(name, start, end, *, source=None):
        raise ValueError(f"{UNKNOWN_COIN_PREFIX}: {name}")

    monkeypatch.setattr(frames, "load_funding", load)
    monkeypatch.setattr(frames, "load_trades", no_trades)
    return calls


def run_report(out: Path, coins, start, end, config, **kwargs) -> SimpleNamespace:
    """run_ladder into `out`, with the report's ladder, trades and hourly tables read back."""
    result = run_ladder(coins, start, end, config, out_dir=str(out), **kwargs)
    return SimpleNamespace(result=result, out=out, ladder=load_ladder(str(out)),
                           trades=pd.read_csv(out / "trades.csv"), hourly=pd.read_parquet(out / "hourly.parquet"))


def one_row(table: pd.DataFrame, **match) -> pd.Series:
    rows = table[np.logical_and.reduce([table[name] == value for name, value in match.items()])]
    assert len(rows) == 1, rows
    return rows.iloc[0]


@pytest.fixture
def l1_result(funding_loads, tmp_path):
    return run_report(tmp_path / "l1", ["BTC"], "2025-01-01", "2025-01-02", L1_CONFIG, client=fake_client())


def test_run_ladder_l1_cell_matches_accounting_example(l1_result):
    full = one_row(l1_result.ladder, variant="decide_premium", period="full")
    assert (full["level"], full["coin"], full["r_label"], full["tier"], full["legs"]) == ("L1", "BTC", "x", "t", "taker/taker")
    assert full["n_trades"] == 1
    assert full["convergence_pnl"] == pytest.approx(0.002 / 1.5)
    assert full["fee_pnl"] == pytest.approx(-0.002 / 1.5)
    assert full["pnl_usd_1k"] == pytest.approx(0.1)
    assert pd.isna(full["not_run_reason"])
    # the report cell keeps its hourly rows and trade, and runs the no-lag diagnostic beside it
    assert set(l1_result.ladder["variant"]) == {"decide_premium", "no_lag"}
    trade = one_row(l1_result.trades, variant="decide_premium")
    assert trade["perp_side"] == -1 and trade["total"] == pytest.approx(0.0003)
    assert len(l1_result.hourly[l1_result.hourly["variant"] == "decide_premium"]) == 6


def test_run_ladder_loads_and_checks_funding_once_per_run(funding_loads, tmp_path):
    config = dataclasses.replace(L1_CONFIG, rates_annual=(("x", 0.876), ("0%", 0.0)))
    result = run_report(tmp_path, ["BTC"], "2025-01-01", "2025-01-02", config, client=fake_client())
    assert funding_loads == [["BTC"]]
    assert set(result.ladder["r_label"]) == {"x", "0%"}
    l1_frame = pd.read_parquet(tmp_path / "frames" / "L1.parquet")
    assert set(l1_frame.groupby("r_label")["r_8h"].first().round(12)) == {0.0008, 0.0}


def test_run_ladder_l0_has_no_fees_and_both_directions(funding_loads, tmp_path):
    config = LadderConfig(levels=("L0",), rates_annual=(("x", 0.876),), leverages=(2,))
    result = run_report(tmp_path, ["BTC"], "2025-01-01", "2025-01-02", config, client=fake_client())
    ran = result.ladder[result.ladder["not_run_reason"].isna()]
    assert (ran["fee_pnl"] == 0).all()
    assert set(ran["tier"]) == {"none"} and set(ran["legs"]) == {"none"}
    # theta = 0, target 0: delta_4 = -.0001 closes the short and flips to long perp in the same row
    assert 1 in set(result.trades["perp_side"])
    # L0 is paper-ideal: the long perp held at row 5 earns r_8h/8 = .0008/8 on its short spot, the short pays it 3 h
    trades = result.trades[result.trades["variant"] == "decide_premium"].set_index("perp_side")
    assert trades.loc[1, "rate_pnl"] == pytest.approx(0.0001) and trades.loc[-1, "rate_pnl"] == pytest.approx(-0.0003)
    # target +2 bp is above theta = 0: listed as not run, never dropped
    not_run = result.ladder[result.ladder["exit_target"] == 0.0002]
    assert len(not_run) == 1 and "exit_target" in not_run["not_run_reason"].iloc[0]


def test_run_ladder_reports_cells_with_target_above_threshold_as_not_run(funding_loads, tmp_path):
    rebate = FeeTier("rebate", perp_taker=0.0003, perp_maker=-0.00003, spot_taker=0.0003, spot_maker=-0.00003)
    config = LadderConfig(levels=("L1",), rates_annual=(("x", 0.876),), tiers=(rebate,), legs=("maker/maker",),
                          threshold_multiples=(1.0,), exit_targets=(-0.0002, 0.0), leverages=(2, 3))
    result = run_report(tmp_path, ["BTC"], "2025-01-01", "2025-01-02", config, client=fake_client())
    decided = result.ladder[result.ladder["variant"] == "decide_premium"]
    # k = 4 x -.00003 = -.00012: target 0 is above theta, target -.0002 below it
    not_run = decided[decided["exit_target"] == 0.0]
    assert len(not_run) == 2 and not_run["not_run_reason"].notna().all() and not_run["sharpe"].isna().all()
    assert decided.loc[decided["exit_target"] == -0.0002, "not_run_reason"].isna().all()


def test_leverage_above_max_is_not_run_and_liquidated_cells_are_flagged(funding_loads, tmp_path):
    # maxLeverage 40 -> m = 1/80. The short trade's adverse move on the daily bar is 103/98 - 1 = .0510: inside the
    # liquidation distance at L 2 ((1/2 - m)/(1 + m) = .4815), beyond it at L 30 ((1/30 - m)/(1 + m) = .0206)
    config = dataclasses.replace(L1_CONFIG, leverages=(2, 30, 50))
    result = run_report(tmp_path / "a", ["BTC"], "2025-01-01", "2025-01-02", config, client=fake_client())
    decided = result.ladder[result.ladder["variant"] == "decide_premium"]
    too_high = decided[decided["leverage"] == 50]
    assert len(too_high) == 1 and too_high["period"].iloc[0] == "full"
    assert too_high["not_run_reason"].iloc[0] == "leverage above maxLeverage 40"
    assert too_high["sharpe"].isna().all()
    safe, liquidated = (one_row(decided, leverage=leverage, period="full") for leverage in (2, 30))
    assert safe["n_liquidated"] == 0 and not safe["returns_conditional_on_survival"]
    assert liquidated["n_liquidated"] == 1 and liquidated["returns_conditional_on_survival"]
    assert safe["pnl_usd_1k"] == pytest.approx(0.1)          # the feasible cells are unchanged
    risk = json.loads((result.out / "summary.json").read_text(encoding="utf-8"))["per_coin"]["BTC"]["ladder_risk"]
    assert risk["n_cells_returns_conditional_on_survival"] == 2      # decide_premium and no_lag at L 30, period full
    # no runnable leverage: nothing is computed, every row says why
    only_too_high = run_report(tmp_path / "b", ["BTC"], "2025-01-01", "2025-01-02",
                               dataclasses.replace(L1_CONFIG, leverages=(50,)), client=fake_client())
    assert (only_too_high.ladder["not_run_reason"] == "leverage above maxLeverage 40").all()
    assert only_too_high.trades.empty and only_too_high.hourly.empty


def test_run_ladder_takes_the_basis_snapshot_before_any_compute(funding_loads, monkeypatch, tmp_path):
    def broken(client, coins):
        raise RuntimeError("spot contexts unavailable")
    monkeypatch.setattr(ladder, "spot_basis_snapshot", broken)
    with pytest.raises(RuntimeError, match="spot contexts unavailable"):
        run_ladder(["BTC"], "2025-01-01", "2025-01-02", L1_CONFIG, out_dir=str(tmp_path), client=fake_client())
    assert funding_loads == []


def test_run_ladder_without_spot_ctx_has_nan_basis(funding_loads, tmp_path):
    client = fake_client()
    client._spot_meta_and_ctxs = [SPOT_META, []]
    result = run_ladder(["BTC"], "2025-01-01", "2025-01-02", L1_CONFIG, out_dir=str(tmp_path), client=client)
    assert result.basis["spot_mid"].isna().all() and result.basis["basis_bp"].isna().all()


def test_run_ladder_rejects_coin_without_spot_pair(funding_loads, tmp_path):
    with pytest.raises(ValueError, match="xyz:NVDA"):
        run_ladder(["xyz:NVDA"], "2025-01-01", "2025-01-02", L1_CONFIG, out_dir=str(tmp_path), client=fake_client())
    assert funding_loads == []


def test_run_ladder_l2_is_long_spot_only_with_assumed_spreads(funding_loads, tmp_path):
    # bars open 2024-12-31 23:00 .. 2025-01-01 04:00 close at settlements 00:00 .. 05:00
    first_open = DAY0_MS - HOUR_MS
    config = LadderConfig(levels=("L0", "L2"), rates_annual=(("x", 0.876),), tiers=(TIER,), legs=("taker/taker",),
                          threshold_multiples=(1.0,), exit_targets=(0.0,), leverages=(2,),
                          assumed_half_spreads_bp=(0, 1))
    client = fake_client(hourly_candles(first_open, [100] * 6), hourly_candles(first_open, [100] * 6))
    result = run_report(tmp_path, ["BTC"], "2025-01-01", "2025-01-02", config, client=client)
    l2 = result.ladder[result.ladder["level"] == "L2"]
    assert set(l2["variant"]) == {"decide_premium", "decide_exec", "no_lag"}
    assert set(l2["assumed_half_spread_bp"]) == {0, 1}
    assert (result.trades.loc[result.trades["level"] == "L2", "perp_side"] == -1).all()
    # the overlap period puts L0 on the L2 hours
    assert "overlap" in set(result.ladder.loc[result.ladder["level"] == "L0", "period"])
    assert pd.read_parquet(tmp_path / "frames" / "L2.parquet")["spread_assumed"].all()


def test_rate_csv_label_and_values_reach_the_ladder(funding_loads, tmp_path):
    # csv r 109.5 %/yr -> r_8h .001 > i, x* = .0015, delta = p - .0015 = [-.0002, .0028, .0018, .0003, -.0003, -.0002]:
    # the same trade (rows 2-4 short). Per notional: convergence .002 + funding .0006 - rate 3 x .001/8 - fees .002
    # = .000225; on capital at L 2: (.000225 - 3 x .001/8/2) / 1.5 = .000025 -> $0.025 at 1k
    rate_path = tmp_path / "r.csv"
    rate_path.write_text("time,r_annual\n2025-01-01 00:00,1.095\n", encoding="utf-8")
    config = dataclasses.replace(L1_CONFIG, rate_csv=str(rate_path))
    written = run_report(tmp_path / "out", ["BTC"], "2025-01-01", "2025-01-02", config, client=fake_client()).ladder
    csv_row = one_row(written, r_label="csv", variant="decide_premium", period="full")
    assert csv_row["n_trades"] == 1
    assert csv_row["rate_pnl"] == pytest.approx(-0.000375 / 1.5)
    assert csv_row["pnl_usd_1k"] == pytest.approx(0.025)
    assert one_row(written, r_label="x", variant="decide_premium", period="full")["pnl_usd_1k"] == pytest.approx(0.1)


def test_aave_label_runs_on_the_downloaded_rates(monkeypatch, funding_loads, tmp_path):
    # the rate of test_rate_csv_label_and_values_reach_the_ladder, so the same trade and P&L
    table = pd.DataFrame({"r_annual": [1.095]}, index=pd.DatetimeIndex(["2025-01-01"], tz="UTC", name="time"))
    monkeypatch.setattr(ladder, "fetch_borrow_rates", lambda: table)
    config = dataclasses.replace(L1_CONFIG, rates_annual=(), aave=True)
    written = run_report(tmp_path / "out", ["BTC"], "2025-01-01", "2025-01-02", config, client=fake_client()).ladder
    row = one_row(written, r_label="aave", variant="decide_premium", period="full")
    assert set(written["r_label"]) == {"aave"} and row["pnl_usd_1k"] == pytest.approx(0.025)
    saved = frames.load_rate_csv(tmp_path / "out" / ladder.AAVE_RATE_FILE)      # repeatable with --rate-csv
    assert saved.tolist() == [1.095]


def test_short_spot_allowed_at_l2_pays_the_borrow_fee(monkeypatch, tmp_path):
    # mirror of the one-trade case: delta = p - .0013 = [0, -.003, -.002, -.0005, .0001, 0] -> long perp / short spot
    # held at rows 2-4. Borrow 10.95 %/yr = .0001 per 8 h: 3 x -.0001/8 = -.0000375 per notional, -.000025 on capital
    # at L 2; flat prices -> no convergence; L2 credits no r to the short spot
    premiums = [0.0013, -0.0017, -0.0007, 0.0008, 0.0014, 0.0013]
    records = funding_frame_rows("BTC", "2025-01-01", premiums, funding_rate_hourly(np.array(premiums)))
    monkeypatch.setattr(frames, "load_funding", lambda coins, s, e, *, source=None: records)
    monkeypatch.setattr(frames, "load_trades", lambda name, s, e, *, source=None: (_ for _ in ()).throw(
        ValueError(f"{UNKNOWN_COIN_PREFIX}: {name}")))
    first_open = DAY0_MS - HOUR_MS
    client = fake_client(hourly_candles(first_open, [100] * 6), hourly_candles(first_open, [100] * 6))
    config = dataclasses.replace(L1_CONFIG, levels=("L2",), assumed_half_spreads_bp=(0,), allow_short_spot=True,
                                 borrow_annual=0.1095)
    result = run_report(tmp_path, ["BTC"], "2025-01-01", "2025-01-02", config, client=client)
    full = one_row(result.ladder, variant="decide_premium", period="full")
    assert full["n_trades"] == 1 and pd.isna(full["not_run_reason"])
    assert full["borrow_pnl"] == pytest.approx(-0.000025) and full["rate_pnl"] == 0
    trade = one_row(result.trades, variant="decide_premium")
    assert trade["perp_side"] == 1 and trade["borrow_pnl"] == pytest.approx(-0.0000375)


def test_report_folder_files(l1_result):
    out = l1_result.out
    for name in ("ladder.parquet", "trades.csv", "hourly.parquet", "funding_check.csv", "basis.csv", "summary.json",
                 "DISCLAIMER.txt", "frames/L1.parquet", "frames/daily_extremes.parquet"):
        assert (out / name).exists(), name
    assert not list(out.rglob("*.partial")) and not (out / "parts").exists()
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert {"config", "disclaimer", "fee_table_source_url", "hac_lags_rule"} <= set(summary)
    resources = summary["resources"]
    assert resources["wall_s"] > 0 and resources["parent_peak_ws_gb"] > 0.01
    assert resources["worker_peak_ws_gb"] > 0.01                      # workers 1: the parent ran the unit
    coin = summary["per_coin"]["BTC"]
    assert coin["excluded_hours"] == {"n_missing": 0, "n_legacy": 0, "n_mismatch": 0}
    assert coin["report_cell_trades"] == {"n_closed_at_gap": 0, "n_open_at_end": 0}
    assert coin["grid_trades_full_period"]["n_trades"] == 2          # decide_premium + no_lag, leverage 2
    assert coin["ladder_risk"]["max_bootstrap_dropped_fraction"] == pytest.approx(
        l1_result.ladder["bootstrap_dropped_fraction"].max())
    assert coin["ladder_risk"]["sum_n_adverse_unknown"] == 0
    assert coin["data_spans"]["L1"]["rows"] == 6
    assert (l1_result.result.ladder_rows, l1_result.result.not_run_rows, l1_result.result.report_trades) == (
        len(l1_result.ladder), 0, len(l1_result.trades))


def test_load_ladder_reads_columns_and_filters(l1_result):
    rows = load_ladder(str(l1_result.out), columns=["variant", "n_trades"],
                       filters=[("variant", "==", "no_lag"), ("period", "==", "full")])
    assert list(rows.columns) == ["variant", "n_trades"] and len(rows) == 1 and rows["n_trades"].iloc[0] == 1


def test_report_without_report_cells(funding_loads, tmp_path):
    # no taker/taker legs: no report cells, so trades and hourly are empty but keep their columns
    config = dataclasses.replace(L1_CONFIG, legs=("maker/maker",))
    result = run_report(tmp_path, ["BTC"], "2025-01-01", "2025-01-02", config, client=fake_client())
    assert result.trades.empty and "perp_side" in result.trades and "held" in result.hourly
    assert result.hourly.empty
    assert pq.read_schema(tmp_path / "hourly.parquet").remove_metadata() == ladder.HOURLY_SCHEMA
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["per_coin"]["BTC"]["report_cell_trades"] == {"n_closed_at_gap": 0, "n_open_at_end": 0}


def test_summary_has_nulls_for_an_empty_span_and_a_nan_margin(l1_result):
    empty_frame = pd.read_parquet(l1_result.out / "frames" / "L1.parquet").iloc[:0]
    per_coin = {"BTC": {**l1_result.result.per_coin["BTC"], "data_spans": {"L1": ladder._data_span(empty_frame)}}}
    result = dataclasses.replace(l1_result.result, margins={"BTC": float("nan")}, per_coin=per_coin)
    ladder._write_report_files(result, L1_CONFIG, "20250102T000000Z")
    text = (l1_result.out / "summary.json").read_text(encoding="utf-8")
    coin = json.loads(text)["per_coin"]["BTC"]
    assert coin["data_spans"]["L1"] == {"first": None, "last": None, "rows": 0, "tradable_rows": 0}
    assert coin["maintenance_margin"] is None and "NaN" not in text


def test_run_without_coins_writes_an_empty_typed_ladder(funding_loads, tmp_path):
    result = run_report(tmp_path, [], "2025-01-01", "2025-01-02", L1_CONFIG, client=fake_client())
    assert result.ladder.empty and list(result.ladder.columns) == ladder.LADDER_SCHEMA.names
    assert json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))["per_coin"] == {}


def test_config_needs_an_r_label():
    with pytest.raises(ValueError, match="r label"):
        LadderConfig(rates_annual=())


def test_failure_in_the_summary_leaves_no_final_named_file_and_allows_a_rerun(funding_loads, monkeypatch, tmp_path):
    def broken(*args):
        raise RuntimeError("summary failed")
    with monkeypatch.context() as patch:
        patch.setattr(ladder, "_summary", broken)
        with pytest.raises(RuntimeError, match="summary failed"):
            run_ladder(["BTC"], "2025-01-01", "2025-01-02", L1_CONFIG, out_dir=str(tmp_path), client=fake_client())
    for name in ("ladder.parquet", "hourly.parquet", "trades.csv", "frames/L1.parquet"):
        assert not (tmp_path / name).exists() and (tmp_path / f"{name}.partial").exists(), name
    assert not (tmp_path / "summary.json").exists()
    rerun = run_report(tmp_path, ["BTC"], "2025-01-01", "2025-01-02", L1_CONFIG, client=fake_client())
    assert len(rerun.ladder) and not list(tmp_path.rglob("*.partial"))


def test_pool_keeps_at_most_workers_plus_one_units_in_flight(funding_loads, monkeypatch, tmp_path):
    # threads stand in for processes so the patched unit runs; the first unit waits until the second has finished:
    # by then only workers + 1 = 3 units may have been submitted (no finished units piling up behind a slow one)
    real_run_unit, submitted, seen_by_first = ladder._run_unit, [], []
    second_finished = threading.Event()

    class RecordingExecutor(ThreadPoolExecutor):
        def submit(self, fn, unit):
            submitted.append(unit.r_label)
            return super().submit(fn, unit)

    def slow_first(unit):
        if unit.r_label == "r0":
            assert second_finished.wait(timeout=60)
            seen_by_first.append(list(submitted))
        result = real_run_unit(unit)
        if unit.r_label == "r1":
            second_finished.set()
        return result

    monkeypatch.setattr(ladder, "ProcessPoolExecutor", RecordingExecutor)
    monkeypatch.setattr(ladder, "_run_unit", slow_first)
    config = dataclasses.replace(L1_CONFIG, rates_annual=tuple((f"r{k}", 0.876) for k in range(6)))
    result = run_report(tmp_path, ["BTC"], "2025-01-01", "2025-01-02", config, client=fake_client(), workers=2)
    assert seen_by_first == [["r0", "r1", "r2"]] and submitted == [f"r{k}" for k in range(6)]
    assert list(dict.fromkeys(result.ladder["r_label"])) == [f"r{k}" for k in range(6)]


def test_a_worker_process_that_dies_fails_the_run_instead_of_hanging(funding_loads, monkeypatch, tmp_path):
    # a real process pool whose workers exit at once (as on an out-of-memory kill); the run must raise, not wait
    monkeypatch.setattr(ladder, "_run_unit", exit_worker_process)
    config = dataclasses.replace(L1_CONFIG, rates_annual=(("r0", 0.876), ("r1", 0.876)))
    raised = []

    def run():
        try:
            run_ladder(["BTC"], "2025-01-01", "2025-01-02", config, out_dir=str(tmp_path), client=fake_client(),
                       workers=2)
        except BrokenProcessPool as error:
            raised.append(error)

    runner = threading.Thread(target=run, daemon=True)
    runner.start()
    runner.join(timeout=120)
    assert not runner.is_alive(), "run_ladder hung on a dead worker"
    assert len(raised) == 1 and "units in flight (oldest: BTC r0;" in str(raised[0])
    assert not (tmp_path / "ladder.parquet").exists()


def test_worker_processes_run_single_threaded_blas_and_the_parent_keeps_its_environment(funding_loads, monkeypatch,
                                                                                       tmp_path):
    """Workers start with one BLAS/OpenMP thread (OpenBLAS commits per-thread buffers at import, and N workers x all
    cores would oversubscribe); the parent's own variables are as before once the run ends."""
    monkeypatch.setenv("OMP_NUM_THREADS", "7")
    monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
    monkeypatch.delenv("MKL_NUM_THREADS", raising=False)
    monkeypatch.setattr(ladder, "_run_unit", raise_worker_thread_variables)
    config = dataclasses.replace(L1_CONFIG, rates_annual=(("r0", 0.876), ("r1", 0.876)))
    with pytest.raises(RuntimeError) as raised:
        run_ladder(["BTC"], "2025-01-01", "2025-01-02", config, out_dir=str(tmp_path), client=fake_client(), workers=2)
    assert json.loads(str(raised.value)) == {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
    assert (os.environ.get("OPENBLAS_NUM_THREADS"), os.environ["OMP_NUM_THREADS"], os.environ.get("MKL_NUM_THREADS")) \
        == (None, "7", None)


def test_interrupted_run_leaves_no_complete_looking_file(funding_loads, monkeypatch, tmp_path):
    def broken(*args, **kwargs):
        raise RuntimeError("interrupted")
    monkeypatch.setattr(ladder, "summarise_arrays", broken)
    with pytest.raises(RuntimeError, match="interrupted"):
        run_ladder(["BTC"], "2025-01-01", "2025-01-02", L1_CONFIG, out_dir=str(tmp_path), client=fake_client())
    left = {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*") if path.is_file()}
    assert left and all(name.endswith(".partial") for name in left), left
    assert "parts/0.ladder.parquet.partial" in left              # the failed unit's part, kept for inspection


def test_run_ladder_refuses_a_folder_that_holds_a_report(l1_result):
    with pytest.raises(FileExistsError, match="ladder.parquet"):
        run_ladder(["BTC"], "2025-01-01", "2025-01-02", L1_CONFIG, out_dir=str(l1_result.out), client=fake_client())


GOLDEN = Path(__file__).parent / "data" / "ladder_golden.csv.gz"
HAC_COLUMNS = ["sharpe_se", "ann_vol_lr", "sharpe_lr"]
GOLDEN_TRADES = Path(__file__).parent / "data" / "ladder_golden_trades.csv.gz"
GOLDEN_SUMMARY = Path(__file__).parent / "data" / "ladder_golden_summary.json"     # summary.json's per_coin
GOLDEN_CONFIG = LadderConfig(   # small on purpose (the pinned files stay a few KB); still every level and variant
    rates_annual=(("5%", 0.05),), tiers=(FEE_TIERS[0],), legs=("taker/taker",),
    threshold_multiples=(1.0,), exit_targets=(0.0, 0.0002), leverages=(2,), assumed_half_spreads_bp=(2,))
# 4 runnable leverages and one above BTC's maxLeverage 40 (not run): the batching across leverages
GOLDEN_LEVERAGES = Path(__file__).parent / "data" / "ladder_golden_leverages.csv.gz"
GOLDEN_LEVERAGES_TRADES = Path(__file__).parent / "data" / "ladder_golden_leverages_trades.csv.gz"
GOLDEN_LEVERAGES_CONFIG = dataclasses.replace(GOLDEN_CONFIG, leverages=(1, 2, 3, 5, 50))


def golden_run(monkeypatch, out: Path, config=GOLDEN_CONFIG, workers=None) -> SimpleNamespace:
    """300 synthetic hours across the 2025-06-01 split with one Phi-mismatch hour (3 regimes) and one missing hour;
    the full ladder (L0, L1, L2) on a reduced grid, written to `out` (run_report)."""
    n, start = 300, pd.Timestamp("2025-05-20", tz="UTC")
    client = synthetic_btc_client(monkeypatch, n, start, mismatch_hours=[150], missing_hour=200)
    return run_report(out, ["BTC"], start, start + pd.Timedelta(hours=n), config, client=client, workers=workers)


def write_golden(table: pd.DataFrame, path) -> None:
    table.reset_index(drop=True).to_csv(path, index=False, float_format="%.17g")


def test_ladder_numbers_are_pinned(monkeypatch, tmp_path):
    """ladder and trades equal the output of commit e77ee44 (before the performance work) to 1e-12, compared after
    the same CSV round trip (17 significant digits: exact for float64). Regenerated since only for intended changes:
    the ladder columns ann_vol_lr, sharpe_lr, returns_conditional_on_survival added and meets_min_order_1k dropped
    (every other value unchanged); then L0's long-perp trades credited +r (rate_pnl and total of those trades, and
    the return-derived L0 ladder columns moved; L1 and L2 unchanged)."""
    result = golden_run(monkeypatch, tmp_path / "report", workers=1)
    assert_equal_to_golden(result, GOLDEN, GOLDEN_TRADES, tmp_path)


def test_ladder_of_several_leverages_is_pinned(monkeypatch, tmp_path):
    """The golden run at leverages 1, 2, 3, 5 and 50 (> maxLeverage: not run) equals the output of 94b09a7, before
    the metrics were batched across leverages, to the same tolerances."""
    result = golden_run(monkeypatch, tmp_path / "report", GOLDEN_LEVERAGES_CONFIG, workers=1)
    assert set(result.ladder["leverage"]) == {1, 2, 3, 5, 50}
    assert_equal_to_golden(result, GOLDEN_LEVERAGES, GOLDEN_LEVERAGES_TRADES, tmp_path)


def assert_equal_to_golden(result: SimpleNamespace, golden_ladder: Path, golden_trades: Path, tmp_path: Path) -> None:
    """ladder and trades equal the pinned files after the same CSV round trip (17 significant digits: exact for
    float64): rtol 1e-12, the HAC columns 1e-9."""
    for table, golden in ((result.ladder, golden_ladder), (result.trades, golden_trades)):
        write_golden(table, tmp_path / "now.csv.gz")
        now, pinned = pd.read_csv(tmp_path / "now.csv.gz"), pd.read_csv(golden)
        # the HAC columns come from FFT autocovariances: equal to the pinned direct sums only to rounding
        hac = [column for column in HAC_COLUMNS if column in now]
        pd.testing.assert_frame_equal(now.drop(columns=hac), pinned.drop(columns=hac),
                                      check_dtype=False, rtol=1e-12, atol=1e-15)
        pd.testing.assert_frame_equal(now[hac], pinned[hac], check_dtype=False, rtol=1e-9, atol=1e-15)


def flat(tree: dict, prefix: str = "") -> dict:
    """A nested dict as {"a.b.c": leaf}."""
    out = {}
    for key, value in tree.items():
        out.update(flat(value, f"{prefix}{key}.") if isinstance(value, dict) else {f"{prefix}{key}": value})
    return out


def test_summary_per_coin_is_pinned(monkeypatch, tmp_path):
    """summary.json's per_coin totals (collected from the ladder while it streams) equal the output of 94b09a7,
    before the batched metrics: numbers to the ladder goldens' tolerance, the rest exactly."""
    result = golden_run(monkeypatch, tmp_path / "report", workers=1)
    now = flat(json.loads((result.out / "summary.json").read_text(encoding="utf-8"))["per_coin"])
    pinned = flat(json.loads(GOLDEN_SUMMARY.read_text(encoding="utf-8")))
    assert now.keys() == pinned.keys()
    for name, value in pinned.items():
        if isinstance(value, float):
            assert now[name] == pytest.approx(value, rel=1e-12, abs=1e-15), name
        else:
            assert now[name] == value, name


def test_default_grid_fetches_each_coin_leg_candles_once(monkeypatch, tmp_path):
    """5 r labels x 4 assumed spreads = 20 L2 grid points, one fetch per (coin, leg): 300 hours fit one 4000-bar chunk,
    so fetch_candles_chunked issues exactly one request per leg."""
    n, start = 300, pd.Timestamp("2025-05-20", tz="UTC")
    client = synthetic_btc_client(monkeypatch, n, start)
    config = dataclasses.replace(GOLDEN_CONFIG, levels=("L2",), rates_annual=LadderConfig().rates_annual,
                                 assumed_half_spreads_bp=LadderConfig().assumed_half_spreads_bp)
    assert len(config.rates_annual) * len(config.assumed_half_spreads_bp) == 20
    run_ladder(["BTC"], start, start + pd.Timedelta(hours=n), config, out_dir=str(tmp_path), client=client, workers=1)
    hourly = [call[2] for call in client.calls if call[0] == "fetch_candles" and call[5] == "1h"]
    assert sorted(hourly) == sorted(["BTC", "@142"])
    l2_frame = pd.read_parquet(tmp_path / "frames" / "L2.parquet")
    assert l2_frame.groupby(["r_label", "assumed_half_spread_bp"]).ngroups == 20


def test_rate_csv_starting_after_the_window_fails_before_any_hourly_candle_fetch(funding_loads, tmp_path):
    rate_path = tmp_path / "r.csv"
    rate_path.write_text("time,r_annual\n2025-01-01 03:00,1.095\n", encoding="utf-8")
    config = dataclasses.replace(L1_CONFIG, levels=("L1", "L2"), rate_csv=str(rate_path), assumed_half_spreads_bp=(0,))
    client = fake_client(hourly_candles(DAY0_MS - HOUR_MS, [100] * 6), hourly_candles(DAY0_MS - HOUR_MS, [100] * 6))
    with pytest.raises(ValueError, match="precedes the first rate row"):
        run_ladder(["BTC"], "2025-01-01", "2025-01-02", config, out_dir=str(tmp_path / "out"), client=client)
    assert not [call for call in client.calls if call[0] == "fetch_candles" and call[5] == "1h"]


def test_worker_processes_write_the_same_files(monkeypatch, tmp_path):
    config = dataclasses.replace(GOLDEN_CONFIG, rates_annual=(("interest", 0.1095), ("5%", 0.05)))
    serial = golden_run(monkeypatch, tmp_path / "serial", config, workers=1)
    pooled = golden_run(monkeypatch, tmp_path / "pooled", config, workers=2)
    pd.testing.assert_frame_equal(pooled.ladder, serial.ladder)
    pd.testing.assert_frame_equal(pooled.hourly, serial.hourly)
    assert (pooled.out / "trades.csv").read_bytes() == (serial.out / "trades.csv").read_bytes()
    for level in ("L0", "L1", "L2"):
        path = Path("frames") / f"{level}.parquet"
        pd.testing.assert_frame_equal(pd.read_parquet(pooled.out / path), pd.read_parquet(serial.out / path))
    # small units: one row group each (row groups never span units), in unit order
    assert pq.ParquetFile(serial.out / "ladder.parquet").metadata.num_row_groups == 2
    assert list(dict.fromkeys(serial.ladder["r_label"])) == ["interest", "5%"]
