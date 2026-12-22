"""The realism ladder: every cell of the grid over coins x levels x r x fee tier x legs x threshold multiple x exit
target x leverage (x assumed half-spread at L2), its report folder and the `arb-backtest` command.

Levels (spec "The realism ladder"): L0 no fees, theta = 0, both directions, short spot earns r (the paper's Table 1);
L1 fee tier per leg, theta = m k, both directions, short spot earns no r (as at L2); L2 hourly perp and spot closes
as marks, theta_h = m k(tier, legs, spreads_h), long spot only unless short spot is allowed (then with a borrow fee,
and no r). Variants: decide_premium (delta from the published premium),
decide_exec (L2 only, delta from the executable perp/spot spread, a diagnostic) and no_lag (the look-ahead
diagnostic, report cells only, never ranked). No cell is selected: the whole grid is reported.

The report folder (run_ladder writes it; each (coin, r label) unit's worker writes its rows to part files under
parts/, which the parent appends to the big files in unit order and deletes, so memory does not grow with the grid;
the big files are written as <name>.partial and renamed only when the run completes):
  ladder.parquet       every cell x leverage x period (row groups of at most ROW_GROUP_ROWS rows); millions of rows:
                       read slices with load_ladder(out_dir, columns=[...], filters=[("coin", "==", "BTC")]) or
                       duckdb ("SELECT ... FROM 'ladder.parquet' WHERE ..."), not the whole file into pandas
  trades.csv, hourly.parquet   the report cells' trades and hourly P&L rows
  frames/<level>.parquet, frames/daily_extremes.parquet   the exact inputs per grid point
  funding_check.csv, basis.csv, summary.json, DISCLAIMER.txt, aave_rate.csv (with the r label aave)
"""
from __future__ import annotations

import json
import math
import os
import shutil
import time
from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from itertools import islice

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from research.cli_types import csv_list, number, utc_time
from research.data.aave_rates import fetch_borrow_rates
from research.data.hl_market_client import HyperliquidMarketClient
from research.marketdata.procstats import peak_rss_mb
from research.perp_arb.accounting import (
    COMPONENTS,
    HOURLY_COLUMNS,
    TRADE_COLUMNS,
    hourly_arrays,
    hourly_frame,
    market_arrays,
    trade_arrays,
    trades_frame,
)
from research.perp_arb.fees import FEE_TABLE_RETRIEVED, FEE_TABLE_SOURCE_URL, FEE_TIERS, LEG_COMBOS, FeeTier, round_trip_cost
from research.perp_arb.frames import (
    HOUR,
    check_assumed_half_spread,
    daily_extremes,
    excluded_hour_counts,
    executable_base,
    funding_base,
    load_checked_funding,
    load_rate_csv,
    maintenance_margin,
    max_leverages,
    measured_spreads,
    with_assumed_half_spread,
    with_rate,
)
from research.perp_arb.funding_function import deviation, funding_regimes, rate_8h_from_annual
from research.perp_arb.metrics import (
    BOOTSTRAP_RESAMPLES,
    SPLIT_DATE,
    PerpBars,
    capital_returns,
    leverage_not_run_reason,
    margin_cost,
    period_masks,
    summarise_arrays,
    worst_adverse_moves,
)
from research.perp_arb.pairs import DEFAULT_COINS, SPOT_PAIRS, THIN_COINS, spot_basis_snapshot
from research.perp_arb.strategy import ExitTargetAboveThreshold, StrategyParams, held_positions
from research.timeutil import format_utc, parse_time

LEVELS = ("L0", "L1", "L2")
CONSTANT_RATES = (("interest", 0.1095), ("0%", 0.0), ("5%", 0.05), ("10%", 0.10), ("15%", 0.15))
AAVE_LABEL = "aave"
AAVE_RATE_FILE = "aave_rate.csv"
BOOTSTRAP_PERIODS = ("full", "in_sample", "out_of_sample")
REPORT_LEGS = "taker/taker"
CELL_COLUMNS = ["level", "variant", "coin", "r_label", "tier", "legs", "threshold_multiple", "exit_target", "leverage",
                "assumed_half_spread_bp", "period"]
# the columns that tell report cells apart in hourly.parquet / trades.csv (one row set per coin and these)
REPORT_KEY_COLUMNS = ["level", "variant", "r_label", "assumed_half_spread_bp"]
TRADES_CSV_COLUMNS = [*TRADE_COLUMNS, "adverse_move", *REPORT_KEY_COLUMNS]
LADDER_FILE, HOURLY_FILE, TRADES_FILE = "ladder.parquet", "hourly.parquet", "trades.csv"
PARTIAL = ".partial"
PARTS_DIR = "parts"            # the workers' part files while a run is in progress (left behind by a failed run)
ROW_GROUP_ROWS = 65_536        # ladder rows built and written at a time (~25 MB of columns)
# summarise_arrays' keys and the trade counts per period, in ladder column order, with their dtypes
_INT_METRICS = {"hac_lags", "block_length", "n_trades", "n_liquidated", "n_adverse_unknown", "n_closed_at_gap",
                "n_open_at_end"}
METRIC_COLUMNS = [
    "ann_return", "ann_vol", "ann_vol_lr", "sharpe", "sharpe_lr", "sharpe_se", "sharpe_ci_low", "sharpe_ci_high",
    "bootstrap_dropped_fraction", "hac_lags", "block_length", "max_drawdown", "n_trades", "mean_hold_hours",
    "p90_hold_hours", "longest_hold_hours", "worst_trade", "time_in_trade", *COMPONENTS, "margin_pnl",
    "liquidation_distance", "worst_adverse_move", "n_liquidated", "returns_conditional_on_survival",
    "n_adverse_unknown", "pnl_usd_1k", "ann_pnl_usd_1k", "pnl_usd_10k", "ann_pnl_usd_10k", "leg_notional_usd_1k",
    "n_closed_at_gap", "n_open_at_end"]
_METRIC_DTYPES = {name: np.int64 if name in _INT_METRICS else np.bool_ if name == "returns_conditional_on_survival"
                  else np.float64 for name in METRIC_COLUMNS}
_LABEL = pa.dictionary(pa.int32(), pa.string())      # one copy of each distinct string
_LABEL_COLUMNS = {"level", "variant", "coin", "r_label", "tier", "legs", "period"}
LADDER_SCHEMA = pa.schema(
    [(name, _LABEL if name in _LABEL_COLUMNS else pa.float64()) for name in CELL_COLUMNS]
    + [(name, pa.from_numpy_dtype(dtype)) for name, dtype in _METRIC_DTYPES.items()]
    + [("not_run_reason", _LABEL)])
_HOURLY_TYPES = {"time": pa.timestamp("us", tz="UTC"), "coin": pa.large_string(), "held": pa.int8(),
                 "gap": pa.bool_(), "level": pa.large_string(), "variant": pa.large_string(),
                 "r_label": pa.large_string()}
# explicit, so a unit without report rows (or an all-null first frame) cannot fix a wrong schema for the file
HOURLY_SCHEMA = pa.schema([(name, _HOURLY_TYPES.get(name, pa.float64()))
                           for name in [*HOURLY_COLUMNS, *REPORT_KEY_COLUMNS]])
DAY_MS = 86_400_000
DISCLAIMER = (
    "Research backtest, not advice and not a forecast. Maker legs are assumed filled at the touch without adverse "
    "selection (optimistic). L0/L1 are first order in the premium and trade a smoothed hourly average premium, "
    "not an executable price. Assumed spreads (spread_assumed) are assumptions, not measurements. No cell is "
    "selected: the whole grid is shown, and the out-of-sample split is the only guard against choosing the best "
    "cell after the fact. A row with returns_conditional_on_survival True had trades whose worst adverse move "
    "exceeds the perp leg's liquidation distance: its returns assume those trades survived. Leverages above a "
    "coin's maxLeverage are not run. ann_vol and sharpe treat hours as iid; ann_vol_lr and sharpe_lr use the "
    "long-run (autocorrelation-aware) variance."
)
HAC_LAGS_RULE = "max(floor(4 (n/100)^(2/9)), ceil(mean hold hours)), at most n - 1 (Newey-West, Bartlett weights)"
BLOCK_LENGTH_RULE = "max(round(n^(1/3)), ceil(2 x mean hold hours)), at most n (moving blocks, non-circular)"


@dataclass(frozen=True)
class LadderConfig:
    levels: tuple[str, ...] = LEVELS
    rates_annual: tuple[tuple[str, float], ...] = CONSTANT_RATES
    aave: bool = False                          # adds the r label "aave" (daily Aave borrow rates, downloaded)
    rate_csv: str | None = None                 # adds an r label "csv"
    tiers: tuple[FeeTier, ...] = FEE_TIERS
    legs: tuple[str, ...] = tuple(LEG_COMBOS)
    threshold_multiples: tuple[float, ...] = (1.0, 1.5, 2.0)
    exit_targets: tuple[float, ...] = (-0.0002, 0.0, 0.0002)
    leverages: tuple[float, ...] = (1, 2, 3, 5)
    assumed_half_spreads_bp: tuple[float, ...] = (0, 1, 2, 5)
    allow_short_spot: bool = False
    borrow_annual: float = 0.0

    def __post_init__(self):
        unknown = [level for level in self.levels if level not in LEVELS]
        if unknown or not self.levels:
            raise ValueError(f"levels must be a non-empty subset of {', '.join(LEVELS)}, got {self.levels}")
        if self.borrow_annual and not self.allow_short_spot:
            raise ValueError("borrow_annual applies only with allow_short_spot")
        if not self.rates_annual and not self.aave and self.rate_csv is None:
            raise ValueError("at least one r label is needed: rates_annual, aave or rate_csv")
        for half_spread_bp in self.assumed_half_spreads_bp:
            check_assumed_half_spread(half_spread_bp / 1e4)


@dataclass
class LadderResult:
    """The small tables of a run; the ladder, trades, hourly rows and frames are in out_dir (load_ladder).
    per_coin: the summary.json totals collected while the files were written (no file is read back)."""
    out_dir: str
    funding_check: pd.DataFrame
    regimes: pd.DataFrame
    extremes: pd.DataFrame
    basis: pd.DataFrame
    margins: dict[str, float]        # maintenance margin per coin (summary.json)
    coins: tuple[str, ...]
    start: str                       # the run window, UTC ISO
    end: str
    ladder_rows: int
    not_run_rows: int
    report_trades: int
    per_coin: dict[str, dict]
    resources: dict[str, float | None]   # wall_s, parent_peak_ws_gb, worker_peak_ws_gb (summary.json)


@dataclass
class _UnitResult:
    """What a worker returns for one unit (a few KB through the pipe): its part files' path prefix, the summary
    totals of their rows (_row_totals), their row counts and the worker process's peak working set."""
    coin: str
    parts: str
    totals: dict[str, dict]
    counts: dict[str, int]
    peak_ws_gb: float | None


@dataclass(frozen=True)
class _Unit:
    """What a worker needs for one coin and r label: the coin's input frames before the r assumption and the assumed
    spread (frames.funding_base / executable_base rows), from which the worker builds each level's frame in turn."""
    coin: str
    r_label: str
    r: float | pd.Series                     # annual constant or hourly r_annual series (the "csv" label)
    funding: pd.DataFrame                    # L0 and L1 base
    executable: pd.DataFrame | None          # L2 base, None when L2 is not run
    executable_bars: PerpBars | None         # L2's own adverse-move bars
    extremes: PerpBars                       # daily adverse-move bars (L0, L1)
    overlap_start: pd.Timestamp | None
    margin: float
    leverage_reasons: dict[float, str | None]
    config: LadderConfig
    parts: str                               # path prefix of the unit's part files: <out_dir>/parts/<unit index>


@dataclass(frozen=True)
class _Level:
    """One coin's market frame for one level, r and assumed spread, and how that level trades it."""
    name: str
    coin: str
    r_label: str
    assumed_half_spread_bp: float
    frame: pd.DataFrame
    extremes: PerpBars              # the adverse-move bars
    directions: str
    borrow_8h: float
    overlap_start: pd.Timestamp | None


def _strategy_cells(level: str, config: LadderConfig) -> list[tuple[FeeTier | None, str, float, float]]:
    """(tier, legs, m, exit target) per cell; L0 has no fees (tier None, legs "none", m NaN, theta 0)."""
    if level == "L0":
        return [(None, "none", math.nan, target) for target in config.exit_targets]
    return [(tier, legs, m, target) for tier in config.tiers for legs in config.legs
            for m in config.threshold_multiples for target in config.exit_targets]


def _cell_key(tier: FeeTier | None, legs: str, m: float, target: float) -> tuple[float, float, float]:
    """(m, k_fees, target): fixes theta (given the frame's spreads), so cells with the same key share one position
    path, P&L and every metric. L0 (tier None): (0, 0, target)."""
    if tier is None:
        return 0.0, 0.0, target
    return m, round_trip_cost(tier, legs), target


def _is_report_cell(level: str, tier: FeeTier | None, legs: str, m: float, target: float, config: LadderConfig) -> bool:
    if target != 0:
        return False
    return level == "L0" or (tier == config.tiers[0] and legs == REPORT_LEGS and m == 1.0)


def _adverse_bars(frame: pd.DataFrame) -> PerpBars:
    """L2's own hourly perp bars for worst_adverse_moves: a row's bar opens one hour before its settlement."""
    bars = frame[["time", "perp_high", "perp_low"]].dropna(subset=["perp_high", "perp_low"])
    return PerpBars.from_frame(bars.rename(columns={"perp_high": "high", "perp_low": "low"})
                               .assign(time=lambda f: f["time"] - HOUR))


def _period_ranges(masks: dict[str, np.ndarray]) -> list[tuple[str, int, int]]:
    """(period, first row, end row) per period mask: every period is one run of rows (times are sorted and a Phi
    regime is one run by construction), so a period is a slice. ValueError if a mask is not one run."""
    ranges = []
    for period, mask in masks.items():
        rows = np.flatnonzero(mask)
        first, end = (int(rows[0]), int(rows[-1]) + 1) if len(rows) else (0, 0)
        if end - first != len(rows):
            raise ValueError(f"period {period} is not one run of rows")
        ranges.append((period, first, end))
    return ranges


class _MetricRows:
    """The metric rows (METRIC_COLUMNS) of one level frame and variant, one per key x runnable leverage x period, in
    preallocated column arrays (capacity: at most that many rows); the ladder rows index into them."""

    def __init__(self, capacity: int):
        self.columns: dict[str, np.ndarray] = {name: np.zeros(max(capacity, 1), dtype) for name, dtype in _METRIC_DTYPES.items()}
        self.count = 0

    def reserve(self, count: int) -> int:
        """The first of `count` new rows."""
        self.count += count
        return self.count - count

    def put(self, rows: np.ndarray, metrics: dict) -> None:
        """Each metric (one value per row, or one for all) into `rows`."""
        if metrics.keys() != self.columns.keys():
            raise ValueError(f"metric keys differ from METRIC_COLUMNS: {sorted(metrics.keys() ^ self.columns.keys())}")
        for name, values in metrics.items():
            self.columns[name][rows] = values


def _period_rows(hourly: dict[str, np.ndarray], trades: dict[str, np.ndarray], adverse: np.ndarray,
                 leverages: Sequence[float], margin: float, periods: list[tuple[str, int, int]],
                 rows: _MetricRows) -> None:
    """One key's metric rows (leverage, then period: row first + leverage index x periods + period index): per
    period, metrics.summarise_arrays of every leverage at once; a period counts the trades that enter in it. Only
    the capital returns and the margin financing depend on the leverage, one row of them per leverage."""
    held = hourly["held"]
    leverage_column = np.asarray(leverages, dtype=float)[:, np.newaxis]
    financing = margin_cost(held, hourly["r_8h"], leverage_column)
    returns = capital_returns(hourly["total"], financing, leverage_column)
    first, last = trades["entry_row"], trades["last_row"] + 1                     # a trade's rows [first, last)
    first_row = rows.reserve(len(leverages) * len(periods))
    leverage_rows = first_row + len(periods) * np.arange(len(leverages))
    for position, (period, a, b) in enumerate(periods):
        own = (first >= a) & (first < b)
        metrics = summarise_arrays(
            returns[:, a:b], {name: hourly[name][a:b] for name in COMPONENTS}, held[a:b], financing[:, a:b],
            trades["hours"][own], trades["perp_side"][own], first[own] - a, np.minimum(last[own], b) - a, adverse[own],
            leverages=leverage_column[:, 0], maintenance_margin=margin, bootstrap=period in BOOTSTRAP_PERIODS)
        rows.put(leverage_rows + position, {**metrics, "n_closed_at_gap": int(trades["closed_at_gap"][own].sum()),
                                            "n_open_at_end": int(trades["open_at_end"][own].sum())})


def _label_column(dictionary: Sequence[str], codes: np.ndarray) -> pa.DictionaryArray:
    """Rows as codes into a list of distinct strings (code -1: null)."""
    return pa.DictionaryArray.from_arrays(pa.array(codes, pa.int32(), mask=codes < 0),
                                          pa.array(list(dictionary), pa.string()))


def _cell_labels(names: list[str], cell_of_row: np.ndarray) -> pa.DictionaryArray:
    """A per-cell label (tier, legs) on every row of its cell."""
    dictionary = list(dict.fromkeys(names))
    return _label_column(dictionary, np.array([dictionary.index(name) for name in names], np.int32)[cell_of_row])


def _run_level(level: _Level, variant: str, config: LadderConfig, margin: float,
               leverage_reasons: dict[float, str | None], report_only: bool, parts: _UnitParts) -> None:
    """Every cell of one level frame and variant as ladder rows (LADDER_SCHEMA), written to `parts` in slices of at
    most ROW_GROUP_ROWS rows (a level of a regime-heavy coin has ~600k rows); report cells' hourly rows and trades
    go to `parts` too. held, the P&L and every metric are computed once per (m, k_fees, target), which fixes
    theta, and shared by the cells (tiers and legs) with the same round-trip fee: each cell x leverage x period row
    indexes the key's metric rows. leverage_reasons: per leverage (config order) its not-run
    reason or None; a not-run leverage gets one "full" row and no compute. Positions, P&L and trades are arrays;
    frames are built only for the report cells."""
    frame = level.frame
    signal = frame["exec_premium"] if variant == "decide_exec" else frame["premium"]
    delta = deviation(signal.to_numpy(dtype=float), frame["r_8h"].to_numpy(dtype=float))
    tradable = frame["tradable"].to_numpy(dtype=bool)
    periods = _period_ranges(period_masks(pd.DatetimeIndex(frame["time"]), frame["regime_id"].to_numpy(),
                                          level.overlap_start))
    spreads = ((frame["spot_half_spread"].to_numpy(), frame["perp_half_spread"].to_numpy()) if level.name == "L2"
               else (0.0, 0.0))
    cells = [(cell, _cell_key(*cell), _is_report_cell(level.name, *cell, config))
             for cell in _strategy_cells(level.name, config)]
    if report_only:
        cells = [(cell, key, report) for cell, key, report in cells if report]
    # only the report cells' hourly rows and trades are kept: one 31k-row hourly frame per key would hold ~3 MB each
    report_keys = {key for _, key, report in cells if report}
    runnable = [leverage for leverage, reason in leverage_reasons.items() if reason is None]
    market = market_arrays(frame, "prices" if level.name == "L2" else "premium") if runnable else None
    rows = _MetricRows(len({key for _, key, _ in cells}) * len(runnable) * len(periods))
    computed: dict[tuple, tuple] = {}         # key -> (not-run reason, first metric row, hourly, trades)
    for (tier, legs, _, target), key, _ in cells:
        if market is None or key in computed:        # no market: no runnable leverage
            continue
        multiple, fees_k, _ = key
        threshold = 0.0 if tier is None else multiple * round_trip_cost(tier, legs, *spreads)
        try:
            held = held_positions(delta, tradable, threshold, StrategyParams(
                exit_target=target, directions=level.directions, lag=variant != "no_lag"))
        except ExitTargetAboveThreshold as error:
            computed[key] = (str(error), -1, None, None)
            continue
        hourly = hourly_arrays(market, held, fees_k / 2, borrow_8h=level.borrow_8h,
                               short_spot_earns_r=level.name == "L0")
        trades = trade_arrays(hourly, market.time_ms)
        adverse = worst_adverse_moves(
            level.extremes, market.time_ms[trades["entry_row"]], market.time_ms[trades["last_row"]],
            trades["open_at_end"], trades["perp_side"])
        kept = ((hourly_frame(market, hourly),
                 trades_frame(market.times, market.coin, trades).assign(adverse_move=adverse))
                if key in report_keys else (None, None))
        computed[key] = (None, rows.count, *kept)
        _period_rows(hourly, trades, adverse, runnable, margin, periods, rows)

    # one block of rows per cell x leverage: its periods' metric rows, or one "full" row with its not-run reason
    n_periods = len(periods)
    block_cell, block_leverage, block_count, block_first, block_reason = [], [], [], [], []
    reasons: dict[str, int] = {}
    ids = {"level": level.name, "variant": variant, "r_label": level.r_label,
           "assumed_half_spread_bp": level.assumed_half_spread_bp}
    for position, (_, key, report) in enumerate(cells):
        # no runnable leverage: nothing computed, every leverage has its own reason
        cell_reason, first, hourly, trades = computed.get(key, (None, -1, None, None))
        for leverage, reason in leverage_reasons.items():
            reason = reason or cell_reason
            block_cell.append(position)
            block_leverage.append(leverage)
            if reason is not None:
                block_count.append(1)
                block_first.append(-1)
                block_reason.append(reasons.setdefault(reason, len(reasons)))
            else:
                block_count.append(n_periods)
                block_first.append(first + runnable.index(leverage) * n_periods)
                block_reason.append(-1)
        if report and hourly is not None:
            parts.write_report(hourly.assign(**ids), trades.assign(**ids))
    blocks = {"cell": np.array(block_cell, np.int32), "leverage": np.array(block_leverage, float),
              "count": np.array(block_count, np.int64), "first": np.array(block_first, np.int64),
              "reason": np.array(block_reason, np.int32)}
    labels = {"level": [level.name], "variant": [variant], "coin": [level.coin], "r_label": [level.r_label],
              "period": [name for name, _, _ in periods], "not_run_reason": list(reasons)}
    cell_values = [cell for cell, _, _ in cells]
    cell_columns = {"tier": ["none" if tier is None else tier.name for tier, *_ in cell_values],
                    "legs": [legs for _, legs, _, _ in cell_values],
                    "threshold_multiple": np.array([m for *_, m, _ in cell_values], dtype=float),
                    "exit_target": np.array([target for *_, target in cell_values], dtype=float)}
    ends = np.cumsum(blocks["count"])
    n = int(ends[-1]) if len(ends) else 0
    for start in range(0, n, ROW_GROUP_ROWS):
        parts.write_ladder(_ladder_slice(np.arange(start, min(start + ROW_GROUP_ROWS, n)), blocks, ends, labels,
                                         cell_columns, rows, level.assumed_half_spread_bp))


def _ladder_slice(row_numbers: np.ndarray, blocks: dict[str, np.ndarray], ends: np.ndarray, labels: dict[str, list],
                  cell_columns: dict, rows: _MetricRows, assumed_half_spread_bp: float) -> pa.Table:
    """Ladder rows `row_numbers` of one level frame and variant (LADDER_SCHEMA): row r is in block b (ends: the
    blocks' cumulative row counts) at offset r - start of b, which is its period (or "full" for a not-run row)."""
    block = np.searchsorted(ends, row_numbers, side="right")
    offset = row_numbers - (ends[block] - blocks["count"][block])
    ran = blocks["reason"][block] < 0
    source = np.where(ran, blocks["first"][block] + offset, 0)
    cell = blocks["cell"][block]
    constant = np.zeros(len(row_numbers), dtype=np.int32)
    full = labels["period"].index("full")
    columns = {
        **{name: _label_column(labels[name], constant) for name in ("level", "variant", "coin", "r_label")},
        "tier": _cell_labels(cell_columns["tier"], cell), "legs": _cell_labels(cell_columns["legs"], cell),
        "threshold_multiple": pa.array(cell_columns["threshold_multiple"][cell]),
        "exit_target": pa.array(cell_columns["exit_target"][cell]),
        "leverage": pa.array(blocks["leverage"][block]),
        "assumed_half_spread_bp": pa.array(np.full(len(row_numbers), assumed_half_spread_bp, dtype=float)),
        "period": _label_column(labels["period"], np.where(ran, offset, full).astype(np.int32)),
        **{name: pa.array(values[source], mask=~ran) for name, values in rows.columns.items()},
        "not_run_reason": _label_column(labels["not_run_reason"], blocks["reason"][block]),
    }
    return pa.Table.from_arrays(list(columns.values()), schema=LADDER_SCHEMA)


def default_workers() -> int:
    """Half the logical CPUs: about one per physical core. Measured: a worker process peaks at 0.35 GB private at
    8760 synthetic hourly rows with L2 on the default grid (0.29 GB at 4380 rows); every run records its own parent
    and worker peaks in summary.json ("resources"), which is where the 31k-hour live grid's numbers are."""
    return max(1, (os.cpu_count() or 2) // 2)


def _levels(unit: _Unit):
    """The unit's level frames one at a time, in order (L0, L1, then L2 per assumed spread): each is built from the
    unit's base frames by column assignment on a copy and dropped before the next."""
    config = unit.config
    funding = with_rate(unit.funding, unit.r)
    for name in ("L0", "L1"):
        if name in config.levels:
            yield _Level(name, unit.coin, unit.r_label, math.nan, funding, unit.extremes, "both", 0.0,
                         unit.overlap_start)
    del funding
    if unit.executable is not None and unit.executable_bars is not None:
        executable = with_rate(unit.executable, unit.r)
        directions = "both" if config.allow_short_spot else "long_spot"
        for half_spread_bp in config.assumed_half_spreads_bp:
            yield _Level("L2", unit.coin, unit.r_label, float(half_spread_bp),
                         with_assumed_half_spread(executable, half_spread_bp / 1e4), unit.executable_bars, directions,
                         rate_8h_from_annual(config.borrow_annual), unit.overlap_start)


def _part_path(parts: str, name: str) -> str:
    """A unit's part file: <out_dir>/parts/<unit index>.<report file name>.partial."""
    return f"{parts}.{name}{PARTIAL}"


class _UnitParts:
    """One unit's part files, written by its worker as the rows are made: ladder rows (LADDER_SCHEMA; slices are
    gathered into row groups of up to ROW_GROUP_ROWS rows, so a small level does not make a small row group), the
    report cells' hourly rows (HOURLY_SCHEMA) and trades (trades.csv rows, no header); `totals` and `counts` sum
    what was written (the parent merges them into the coin's summary totals without reading the rows back)."""

    def __init__(self, parts: str, first_leverage: float):
        self._first_leverage = first_leverage
        self.totals = _row_totals()
        self.counts = {"ladder_rows": 0, "not_run_rows": 0, "report_trades": 0}
        self._ladder = pq.ParquetWriter(_part_path(parts, LADDER_FILE), LADDER_SCHEMA)
        self._ladder_slices: list[pa.Table] = []
        self._hourly = pq.ParquetWriter(_part_path(parts, HOURLY_FILE), HOURLY_SCHEMA)
        self._trades = open(_part_path(parts, TRADES_FILE), "w", encoding="utf-8", newline="")

    def write_ladder(self, table: pa.Table) -> None:
        if sum(piece.num_rows for piece in self._ladder_slices) + table.num_rows > ROW_GROUP_ROWS:
            self._write_row_group()
        self._ladder_slices.append(table)
        _add_ladder_totals(self.totals, table, self._first_leverage)
        self.counts["ladder_rows"] += table.num_rows
        self.counts["not_run_rows"] += table.num_rows - table["not_run_reason"].null_count

    def write_report(self, hourly: pd.DataFrame, trades: pd.DataFrame) -> None:
        self._hourly.write_table(pa.Table.from_pandas(hourly, schema=HOURLY_SCHEMA, preserve_index=False))
        trades.to_csv(self._trades, header=False, index=False, columns=TRADES_CSV_COLUMNS)
        self.counts["report_trades"] += len(trades)
        for name in self.totals["report_cell_trades"]:
            self.totals["report_cell_trades"][name] += int(trades[name.removeprefix("n_")].sum())

    def __enter__(self) -> _UnitParts:
        return self

    def _write_row_group(self) -> None:
        if self._ladder_slices:
            self._ladder.write_table(pa.concat_tables(self._ladder_slices), row_group_size=ROW_GROUP_ROWS)
            self._ladder_slices = []

    def __exit__(self, error_type, error, traceback) -> None:
        if error_type is None:
            self._write_row_group()
        self._ladder.close()
        self._hourly.close()
        self._trades.close()


def _run_unit(unit: _Unit) -> _UnitResult:
    """Every level frame of one coin and r label, in order, written to the unit's part files (a worker process runs
    one unit); returns only their paths, totals and this process's peak working set."""
    with _UnitParts(unit.parts, unit.config.leverages[0]) as parts:
        for level in _levels(unit):
            variants = ("decide_premium", "decide_exec") if level.name == "L2" else ("decide_premium",)
            for variant in variants:
                _run_level(level, variant, unit.config, unit.margin, unit.leverage_reasons, False, parts)
            _run_level(level, "no_lag", unit.config, unit.margin, unit.leverage_reasons, True, parts)
    return _UnitResult(unit.coin, unit.parts, parts.totals, parts.counts, _peak_ws_gb())


def _peak_ws_gb() -> float | None:
    peak_mb = peak_rss_mb()
    return None if peak_mb is None else peak_mb / 1024


def _rates(config: LadderConfig) -> list[tuple[str, float | pd.Series]]:
    rates: list[tuple[str, float | pd.Series]] = list(config.rates_annual)
    if config.aave:
        rates.append((AAVE_LABEL, fetch_borrow_rates()["r_annual"]))
    if config.rate_csv is not None:
        rates.append(("csv", load_rate_csv(config.rate_csv)))
    return rates


def _by_coin(frame: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """A funding_base / executable_base frame split into one frame per coin."""
    return {coin: rows.reset_index(drop=True) for coin, rows in frame.groupby("coin", sort=True)}


# OpenBLAS commits buffers per thread when numpy is imported (measured on 12 logical CPUs: 0.46 GB private per worker
# before any compute, 0.09 GB with one thread), and `workers` processes x every core would oversubscribe the CPUs;
# the metrics' BLAS calls are small
WORKER_THREAD_VARIABLES = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS")


@contextmanager
def _single_threaded_blas_in_workers() -> Iterator[None]:
    """The worker processes started inside get one BLAS/OpenMP thread (spawned workers import numpy after they
    start, so the variables take effect there); the parent's own variables are restored afterwards."""
    saved = {name: os.environ.get(name) for name in WORKER_THREAD_VARIABLES}
    os.environ.update(dict.fromkeys(WORKER_THREAD_VARIABLES, "1"))
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _ordered_results(executor: ProcessPoolExecutor, units: Sequence[_Unit], window: int) -> Iterator[_UnitResult]:
    """The units' results in unit order, computed by the executor with at most `window` units in flight (submitted
    and their result not yet taken by the caller): the next unit is submitted when the caller asks for the next
    result, so a slow unit holds back the rest instead of letting finished units pile up (their part files on disk).
    The first `window` units are submitted at once. A taken result is referenced by nothing here (its future is
    dropped first). A worker process that dies (killed, e.g. out of memory) raises BrokenProcessPool naming the
    oldest unit in flight instead of waiting forever."""
    remaining = iter(units)
    pending = deque((unit, executor.submit(_run_unit, unit)) for unit in islice(remaining, window))

    def results():
        while pending:
            unit, future = pending.popleft()
            try:
                result = future.result()
            except BrokenProcessPool as error:
                raise BrokenProcessPool(f"a worker process died while computing the units in flight (oldest: "
                                        f"{unit.coin} {unit.r_label}; killed, e.g. out of memory; try fewer "
                                        f"--workers): {error}") from error
            del future
            yield result
            del result
            for unit in remaining:
                pending.append((unit, executor.submit(_run_unit, unit)))
                break
    return results()


class _ParquetPart:
    """A Parquet file written one table at a time (one row group each) under <path>.partial; the schema is the first
    table's. Without any table it is written as an empty table without columns."""

    def __init__(self, path: str):
        self.partial = path + PARTIAL
        self._writer: pq.ParquetWriter | None = None

    def write(self, table: pa.Table) -> None:
        if self._writer is None:
            self._writer = pq.ParquetWriter(self.partial, table.schema)
        self._writer.write_table(table, row_group_size=max(table.num_rows, 1))

    def __enter__(self) -> _ParquetPart:
        return self

    def __exit__(self, error_type, error, traceback) -> None:
        if self._writer is not None:
            self._writer.close()
        elif error_type is None:
            pq.write_table(pa.table({}), self.partial)


def _frame_table(frame: pd.DataFrame) -> pa.Table:
    return pa.Table.from_pandas(frame, preserve_index=False)


def _row_totals() -> dict[str, dict]:
    """The summary.json totals of ladder and report rows before any row is written (_UnitParts adds to them per
    unit, _write_units merges the units' into their coin's)."""
    return {"report_cell_trades": {"n_closed_at_gap": 0, "n_open_at_end": 0},
            "grid_trades_full_period": {"n_trades": 0, "n_closed_at_gap": 0, "n_open_at_end": 0},
            "ladder_risk": {"max_bootstrap_dropped_fraction": math.nan, "sum_n_adverse_unknown": 0,
                            "n_cells_returns_conditional_on_survival": 0}}


def _coin_totals() -> dict:
    """A coin's summary.json totals before any row is written (_write_frames and _write_units add to them)."""
    return {**_row_totals(), "data_spans": {}, "spread_assumed_share_of_l2_tradable_hours": None}


def _merge_row_totals(totals: dict, unit_totals: dict[str, dict]) -> None:
    """A unit's _row_totals added into its coin's: max_* by the NaN-ignoring max, the rest summed."""
    for group, values in unit_totals.items():
        for name, value in values.items():
            total = totals[group][name]
            totals[group][name] = float(np.fmax(total, value)) if name.startswith("max_") else total + value


def _data_span(frame: pd.DataFrame) -> dict:
    """First and last hour, rows and tradable rows of one coin's frame at one grid point (null times if empty)."""
    return {"first": _json_time(frame["time"].min()), "last": _json_time(frame["time"].max()),
            "rows": len(frame), "tradable_rows": int(frame["tradable"].sum())}


def _write_frames(out_dir: str, config: LadderConfig, rates: list[tuple[str, float | pd.Series]], coins: list[str],
                  funding_by_coin: dict[str, pd.DataFrame], executable_by_coin: dict[str, pd.DataFrame],
                  totals: dict[str, dict]) -> list[str]:
    """frames/<level>.parquet, the exact inputs of every grid point, one piece (r label[, assumed spread], coin) at a
    time in that order; each coin's first grid point gives its data span in totals. Returns the .partial paths."""
    coins = sorted(coins)
    written = []
    for name in ("L0", "L1"):
        if name in config.levels:
            with _ParquetPart(os.path.join(out_dir, "frames", f"{name}.parquet")) as part:
                for position, (label, r) in enumerate(rates):
                    for coin in coins:
                        piece = with_rate(funding_by_coin[coin], r).assign(r_label=label)
                        if position == 0:
                            totals[coin]["data_spans"][name] = _data_span(piece)
                        part.write(_frame_table(piece))
            written.append(part.partial)
    if executable_by_coin:
        with _ParquetPart(os.path.join(out_dir, "frames", "L2.parquet")) as part:
            for position, (label, r) in enumerate(rates):
                rated = {coin: with_rate(executable_by_coin[coin], r) for coin in coins}
                for spread_position, half_spread_bp in enumerate(config.assumed_half_spreads_bp):
                    for coin in coins:
                        piece = with_assumed_half_spread(rated[coin], half_spread_bp / 1e4).assign(
                            r_label=label, assumed_half_spread_bp=float(half_spread_bp))
                        if position == spread_position == 0:
                            totals[coin]["data_spans"]["L2"] = _data_span(piece)
                            # spread_assumed is the same at every grid point, so the first one gives the share
                            tradable = piece[piece["tradable"]]
                            totals[coin]["spread_assumed_share_of_l2_tradable_hours"] = (
                                float(tradable["spread_assumed"].mean()) if len(tradable) else None)
                        part.write(_frame_table(piece))
        written.append(part.partial)
    return written


def _add_ladder_totals(totals: dict, ladder: pa.Table, first_leverage: float) -> None:
    """A unit's ladder rows added to its coin's totals: grid trades over the run period-full rows at the first
    leverage, and the risk columns over every row."""
    rows = ladder.select(["period", "leverage", "not_run_reason", "n_trades", "n_closed_at_gap", "n_open_at_end",
                          "bootstrap_dropped_fraction", "n_adverse_unknown",
                          "returns_conditional_on_survival"]).to_pandas()
    full = rows[rows["period"] == "full"]
    ran_full = full[full["not_run_reason"].isna() & (full["leverage"] == first_leverage)]
    for name, total in totals["grid_trades_full_period"].items():
        totals["grid_trades_full_period"][name] = total + int(ran_full[name].sum())
    risk = totals["ladder_risk"]
    risk["max_bootstrap_dropped_fraction"] = float(np.fmax(risk["max_bootstrap_dropped_fraction"],
                                                           rows["bootstrap_dropped_fraction"].max()))
    risk["sum_n_adverse_unknown"] += int(rows["n_adverse_unknown"].sum())
    risk["n_cells_returns_conditional_on_survival"] += int(full["returns_conditional_on_survival"].eq(True).sum())


def _append_parquet(writer: pq.ParquetWriter, path: str) -> None:
    """A part file's row groups appended one at a time (the parent holds one row group, not the part)."""
    with pq.ParquetFile(path) as part:
        for index in range(part.num_row_groups):
            writer.write_table(part.read_row_group(index), row_group_size=ROW_GROUP_ROWS)


def _write_units(out_dir: str, results: Iterable[_UnitResult],
                 totals: dict[str, dict]) -> tuple[list[str], dict[str, int], float | None]:
    """Each unit's part files appended to ladder.parquet, hourly.parquet and trades.csv (bytes, after the header)
    as the unit arrives, in unit order, then deleted; its totals merged into its coin's. Returns the .partial paths,
    the row counts and the largest peak working set (GB) the units' processes reported."""
    counts = {"ladder_rows": 0, "not_run_rows": 0, "report_trades": 0}
    peak_ws_gb = None
    ladder_partial, hourly_partial, trades_partial = (os.path.join(out_dir, name) + PARTIAL
                                                      for name in (LADDER_FILE, HOURLY_FILE, TRADES_FILE))
    with (pq.ParquetWriter(ladder_partial, LADDER_SCHEMA) as ladder,
          pq.ParquetWriter(hourly_partial, HOURLY_SCHEMA) as hourly,
          open(trades_partial, "wb") as trades):
        trades.write(pd.DataFrame(columns=TRADES_CSV_COLUMNS).to_csv(index=False).encode("utf-8"))
        for unit in results:
            _append_parquet(ladder, _part_path(unit.parts, LADDER_FILE))
            _append_parquet(hourly, _part_path(unit.parts, HOURLY_FILE))
            with open(_part_path(unit.parts, TRADES_FILE), "rb") as part:
                shutil.copyfileobj(part, trades)
            for name in (LADDER_FILE, HOURLY_FILE, TRADES_FILE):
                os.remove(_part_path(unit.parts, name))
            _merge_row_totals(totals[unit.coin], unit.totals)
            counts = {name: count + unit.counts[name] for name, count in counts.items()}
            if unit.peak_ws_gb is not None:
                peak_ws_gb = max(peak_ws_gb or 0.0, unit.peak_ws_gb)
    return [ladder_partial, hourly_partial, trades_partial], counts, peak_ws_gb


def run_ladder(coins: Sequence[str], start, end, config: LadderConfig = LadderConfig(), *, out_dir: str,
               source=None, client=None, workers: int | None = None, generated_at: str | None = None) -> LadderResult:
    """Run every cell for coins in [start, end), write the report folder out_dir (module docstring) and return its
    small tables. FileExistsError if out_dir already holds a ladder.parquet.

    Reads funding through load_funding (source: None = the database, or an export folder) and collected trades for
    the L2 spreads; fetches candles, meta and spotMeta read-only from the API. Writes only to out_dir.
    ladder.parquet (load_ladder): one row per cell x leverage x period (CELL_COLUMNS, METRIC_COLUMNS,
    not_run_reason); a cell whose exit target is above its entry threshold, and every leverage above the coin's
    maxLeverage (or liquidated on entry), has one "full" row per leverage with not_run_reason and null metrics.
    returns_conditional_on_survival marks rows with liquidated trades (their returns assume survival).
    hourly.parquet / trades.csv: the report cells only (first tier, taker/taker, m 1, target 0; L0 target 0), per
    notional, with REPORT_KEY_COLUMNS. Rows are in unit order (coins as given, then r labels), whatever `workers`.
    workers: processes for the (coin, r label) units, default default_workers() (1 = in this process); the files
    do not depend on it. Memory: each worker writes its unit's rows to part files under out_dir/parts (removed when
    the run completes, left for inspection when it fails) and returns only their totals; the parent appends the
    parts row group by row group, with at most workers + 1 units in flight. summary.json's "resources" records the
    run's wall time and the parent's and workers' peak working sets. generated_at: summary.json's stamp (default:
    now, UTC).
    """
    started_s = time.monotonic()
    generated_at = generated_at or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    if os.path.exists(os.path.join(out_dir, LADDER_FILE)):
        raise FileExistsError(f"{out_dir} already holds a report ({LADDER_FILE})")
    client = client or HyperliquidMarketClient(max_retries=2, max_weight_per_min=600, cache=True)
    coins = list(coins)
    # first: validates the pairs (fail fast) and takes the snapshot before the long compute
    basis = spot_basis_snapshot(client, coins)
    max_leverage = max_leverages(client, coins)
    margins = {coin: maintenance_margin(max_leverage[coin]) for coin in coins}
    start_ms, end_ms = parse_time(start), parse_time(end)
    extremes = daily_extremes(client, coins, start_ms - DAY_MS, end_ms)
    checked = load_checked_funding(coins, start, end, source=source)
    rates = _rates(config)
    funding = funding_base(checked)
    for _, r in rates:
        if isinstance(r, pd.Series):
            with_rate(funding, r)                    # an hour before the first r row fails here, not in a worker
    funding_check = excluded_hour_counts(funding, checked)
    funding_by_coin = _by_coin(funding)
    executable_by_coin = {}
    if "L2" in config.levels:
        spreads = measured_spreads(coins, start, end, source=source)
        executable_by_coin = _by_coin(executable_base(funding, client, spreads))
    del funding

    units: list[_Unit] = []        # one per coin and r label: independent, so they run in parallel processes
    parts_dir = os.path.join(out_dir, PARTS_DIR)
    for coin in coins:
        executable = executable_by_coin[coin] if executable_by_coin else None
        overlap_start = executable_bars = None
        if executable is not None:
            tradable_times = executable.loc[executable["tradable"], "time"]
            overlap_start = tradable_times.min() if len(tradable_times) else None
            executable_bars = _adverse_bars(executable)
        coin_extremes = PerpBars.from_frame(extremes[extremes["coin"] == coin])
        leverage_reasons = {leverage: leverage_not_run_reason(leverage, max_leverage[coin], margins[coin])
                            for leverage in config.leverages}
        for label, r in rates:
            units.append(_Unit(coin, label, r, funding_by_coin[coin], executable, executable_bars, coin_extremes,
                               overlap_start, margins[coin], leverage_reasons, config,
                               os.path.join(parts_dir, str(len(units)))))
    workers = min(workers or default_workers(), len(units))
    os.makedirs(os.path.join(out_dir, "frames"), exist_ok=True)
    for label, r in rates:
        if label == AAVE_LABEL and isinstance(r, pd.Series):      # the download, so --rate-csv can repeat the run
            r.to_csv(os.path.join(out_dir, AAVE_RATE_FILE))
    os.makedirs(parts_dir, exist_ok=True)
    totals = {coin: _coin_totals() for coin in coins}
    if workers > 1:
        with _single_threaded_blas_in_workers(), ProcessPoolExecutor(workers) as executor:
            # one more unit than workers: none idles while the parent appends a finished unit's parts
            results = _ordered_results(executor, units, workers + 1)      # the frames are written while they compute
            partials = _write_frames(out_dir, config, rates, coins, funding_by_coin, executable_by_coin, totals)
            unit_partials, counts, worker_peak_ws_gb = _write_units(out_dir, results, totals)
    else:
        partials = _write_frames(out_dir, config, rates, coins, funding_by_coin, executable_by_coin, totals)
        unit_partials, counts, worker_peak_ws_gb = _write_units(out_dir, map(_run_unit, units), totals)
    resources = {"wall_s": time.monotonic() - started_s, "parent_peak_ws_gb": _peak_ws_gb(),
                 "worker_peak_ws_gb": worker_peak_ws_gb}
    result = LadderResult(
        out_dir=out_dir, funding_check=funding_check, regimes=funding_regimes(checked), extremes=extremes,
        basis=basis, margins=margins, coins=tuple(coins),
        start=format_utc(start_ms, "%Y-%m-%dT%H:%M:%SZ"), end=format_utc(end_ms, "%Y-%m-%dT%H:%M:%SZ"),
        **counts, per_coin=totals, resources=resources)
    _write_report_files(result, config, generated_at)
    # last: a run that fails anywhere before this leaves only .partial big files, and can be rerun into out_dir
    for partial in [*partials, *unit_partials]:
        os.replace(partial, partial.removesuffix(PARTIAL))
    shutil.rmtree(parts_dir)                 # empty unless a failed earlier run into out_dir left parts behind
    return result


def load_ladder(out_dir: str, filters=None, columns: list[str] | None = None) -> pd.DataFrame:
    """The ladder.parquet of a report folder: every column or `columns`, of the rows passing `filters` (pyarrow
    filters, e.g. [("coin", "==", "BTC"), ("period", "==", "full")]), read without the rest. Label columns
    (level, variant, coin, r_label, tier, legs, period, not_run_reason) are categoricals that may carry categories
    absent from the rows read (a filtered read keeps the file's dictionaries): group with observed=True or call
    .cat.remove_unused_categories(). A metric of a not-run row is NaN (None in returns_conditional_on_survival)."""
    return pq.read_table(os.path.join(out_dir, LADDER_FILE), columns=columns, filters=filters).to_pandas()


def _json_time(value) -> str | None:
    return None if pd.isna(value) else pd.Timestamp(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_safe(value):
    """NaN/inf -> None (JSON null) and numpy scalars -> Python, so the dump cannot fail at the end of a long run."""
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _summary(result: LadderResult, config: LadderConfig, generated_at: str) -> dict:
    """summary.json: the run's settings and rules, and per coin its excluded hours, margin and the totals collected
    while the files were written (result.per_coin)."""
    counts = result.funding_check.set_index("coin")
    per_coin = {coin: {
        "excluded_hours": {name: int(counts.loc[coin, name]) for name in ("n_missing", "n_legacy", "n_mismatch")},
        **result.per_coin[coin],
        "maintenance_margin": result.margins.get(coin),
    } for coin in result.coins}
    return {
        "generated_at": generated_at, "coins": list(result.coins), "start": result.start, "end": result.end,
        "config": asdict(config),
        "fee_table_source_url": FEE_TABLE_SOURCE_URL, "fee_table_retrieved": FEE_TABLE_RETRIEVED,
        "hac_lags_rule": HAC_LAGS_RULE, "block_length_rule": BLOCK_LENGTH_RULE,
        "bootstrap_resamples": BOOTSTRAP_RESAMPLES, "bootstrap_periods": list(BOOTSTRAP_PERIODS),
        "out_of_sample_from": SPLIT_DATE,
        "report_cells": f"first tier ({config.tiers[0].name}), {REPORT_LEGS}, m 1, exit target 0 (L0: target 0); "
                        "hourly.parquet and trades.csv hold only these; report_cell_trades counts them",
        "per_coin_counts": "report_cell_trades: the report cells' trades (trades.csv). grid_trades_full_period: summed "
                           f"over every run ladder row with period full at leverage {config.leverages[0]} (every "
                           "level, variant and cell; cells that share a round-trip fee repeat the same trades). "
                           "ladder_risk: max of bootstrap_dropped_fraction and sum of n_adverse_unknown over all "
                           "of the coin's ladder rows (every period and leverage, so the sum repeats trades); "
                           "n_cells_returns_conditional_on_survival counts the period-full rows (cell x leverage) "
                           "with a liquidated trade, whose returns assume the trade survived",
        "assumptions": {
            "l2_long_spot_only": not config.allow_short_spot,
            "short_spot_borrow_annual": config.borrow_annual if config.allow_short_spot else None,
            "maker_legs_filled_at_touch_without_adverse_selection": True,
            "short_spot_proceeds_not_used_as_collateral": True,
            "short_spot_earns_r_at_l0_only": True,
            "legacy_regime_hours_excluded_not_repriced": True,
            "l2_spreads_assumed_where_spread_assumed": True,
            "l0_l1_first_order_in_premium_on_hourly_average": True,
            "decisions_lag_one_hour_except_no_lag_diagnostic": True,
        },
        "per_coin": per_coin,
        "resources": {**result.resources, "note": "wall_s: run_ladder until the summary (with the candle fetch); "
                      "peak working sets in GB: the parent process, and the largest of the processes that ran the "
                      "units (the parent itself with workers 1)"},
        "disclaimer": DISCLAIMER,
    }


def _write_report_files(result: LadderResult, config: LadderConfig, generated_at: str) -> None:
    """The small files of the report folder, written before the streamed ones are renamed: funding_check.csv
    (regimes with the per-coin excluded-hour counts), basis.csv, frames/daily_extremes.parquet, summary.json and
    DISCLAIMER.txt."""
    out_dir = result.out_dir
    result.regimes.merge(result.funding_check, on="coin", how="left").to_csv(
        os.path.join(out_dir, "funding_check.csv"), index=False)
    result.basis.to_csv(os.path.join(out_dir, "basis.csv"), index=False)
    result.extremes.to_parquet(os.path.join(out_dir, "frames", "daily_extremes.parquet"), index=False)
    # built before the file is opened: a failure leaves no summary.json
    summary = json.dumps(_json_safe(_summary(result, config, generated_at)), indent=2, allow_nan=False, default=str)
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as handle:
        handle.write(summary)
    with open(os.path.join(out_dir, "DISCLAIMER.txt"), "w", encoding="utf-8") as handle:
        handle.write(DISCLAIMER + "\n")


def run_arb_backtest(args) -> None:
    if args.start >= args.end:
        raise SystemExit("--start must be before --end")
    coins = list(dict.fromkeys([*args.coins, *(THIN_COINS if args.thin else ())]))
    config = LadderConfig(levels=tuple(args.levels), rate_csv=args.rate_csv, aave=AAVE_LABEL in args.rates,
                          rates_annual=tuple(rate for rate in CONSTANT_RATES if rate[0] in args.rates),
                          allow_short_spot=args.allow_short_spot, borrow_annual=args.borrow_annual_pct / 100)
    generated_at = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = os.path.join(args.out_dir, generated_at)
    result = run_ladder(coins, args.start, args.end, config, out_dir=out_dir, source=args.source,
                        workers=args.workers, generated_at=generated_at)
    print(f"wrote {out_dir}/  {result.ladder_rows} ladder rows ({result.not_run_rows} not run), "
          f"{result.report_trades} report-cell trades")


def add_arb_backtest_parser(subparsers) -> None:
    p = subparsers.add_parser("arb-backtest", help="perp vs Hyperliquid spot arbitrage backtest grid (writes arb_output/)")
    p.add_argument("--coins", type=csv_list(SPOT_PAIRS, "coins"), default=list(DEFAULT_COINS),
                   help=f"comma-separated perps with a spot pair (default {','.join(DEFAULT_COINS)})")
    p.add_argument("--thin", action="store_true", help=f"also the thin coins {','.join(THIN_COINS)}")
    p.add_argument("--start", type=utc_time, required=True, help="inclusive start, UTC")
    p.add_argument("--end", type=utc_time, required=True, help="exclusive end, UTC")
    p.add_argument("--levels", type=csv_list(LEVELS, "levels"), default=list(LEVELS))
    rate_labels = [label for label, _ in CONSTANT_RATES]
    p.add_argument("--rates", type=csv_list([*rate_labels, AAVE_LABEL], "rates"), default=rate_labels,
                   help=f"interest rates to run (default {','.join(rate_labels).replace('%', '%%')}); {AAVE_LABEL}: "
                        "the daily mean Aave borrow rate of USDC, USDT and DAI (the paper's r), from DefiLlama")
    p.add_argument("--rate-csv", help="CSV with columns time, r_annual: adds the r label 'csv'")
    p.add_argument("--allow-short-spot", action="store_true", help="L2 may short spot (long perp), paying the borrow fee")
    p.add_argument("--borrow-annual-pct", type=number(float, lo=0), default=0.0,
                   help="borrow fee of short spot, %%/yr (only with --allow-short-spot)")
    p.add_argument("--source", help="export folder to read funding and trades from (default: the database, read only)")
    p.add_argument("--out-dir", default="arb_output")
    p.add_argument("--workers", type=number(int, lo=1), default=None,
                   help="processes for the (coin, r) units (default: half the logical CPUs; each peaks at ~0.35 GB "
                        "at a year of hours, measured; every run records its peaks in summary.json resources; "
                        "1 = none)")
    p.set_defaults(func=run_arb_backtest)
