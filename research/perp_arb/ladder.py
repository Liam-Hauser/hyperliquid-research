"""The realism ladder: every cell of the grid over coins x levels x r x fee tier x legs x threshold multiple x exit
target x leverage (x assumed half-spread at L2), its report folder and the `arb-backtest` command.

Levels (spec "The realism ladder"): L0 no fees, theta = 0, both directions, short spot earns r (the paper's Table 1);
L1 fee tier per leg, theta = m k, both directions, short spot earns no r (as at L2); L2 hourly perp and spot closes
as marks, theta_h = m k(tier, legs, spreads_h), long spot only unless short spot is allowed (then with a borrow fee,
and no r). Variants: decide_premium (delta from the published premium),
decide_exec (L2 only, delta from the executable perp/spot spread, a diagnostic) and no_lag (the look-ahead
diagnostic, report cells only, never ranked). No cell is selected: the whole grid is reported.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from concurrent.futures import ProcessPoolExecutor
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from research.cli_types import csv_list, number, utc_time
from research.data.hl_market_client import HyperliquidMarketClient
from research.perp_arb.accounting import (
    COMPONENTS, HOURLY_COLUMNS, TRADE_COLUMNS, hourly_arrays, hourly_frame, market_arrays, trade_arrays, trades_frame,
)
from research.perp_arb.fees import FEE_TABLE_RETRIEVED, FEE_TABLE_SOURCE_URL, FEE_TIERS, LEG_COMBOS, FeeTier, round_trip_cost
from research.perp_arb.frames import (
    HOUR, check_assumed_half_spread, daily_extremes, excluded_hour_counts, executable_base, funding_base,
    load_checked_funding, load_rate_csv, maintenance_margin, max_leverages, measured_spreads, with_assumed_half_spread,
    with_rate,
)
from research.perp_arb.funding_function import deviation, funding_regimes, rate_8h_from_annual
from research.perp_arb.metrics import (
    BOOTSTRAP_RESAMPLES, SPLIT_DATE, PerpBars, capital_returns, leverage_not_run_reason, margin_cost, period_masks,
    summarise_arrays, worst_adverse_moves,
)
from research.perp_arb.pairs import DEFAULT_COINS, SPOT_PAIRS, THIN_COINS, spot_basis_snapshot
from research.perp_arb.strategy import ExitTargetAboveThreshold, StrategyParams, held_positions
from research.timeutil import format_utc, parse_time

LEVELS = ("L0", "L1", "L2")
BOOTSTRAP_PERIODS = ("full", "in_sample", "out_of_sample")
REPORT_LEGS = "taker/taker"
CELL_COLUMNS = ["level", "variant", "coin", "r_label", "tier", "legs", "threshold_multiple", "exit_target", "leverage",
                "assumed_half_spread_bp", "period"]
# the columns that tell report cells apart in hourly.parquet / trades.csv (one row set per coin and these)
REPORT_KEY_COLUMNS = ["level", "variant", "r_label", "assumed_half_spread_bp"]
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
    rates_annual: tuple[tuple[str, float], ...] = (("interest", 0.1095), ("0%", 0.0), ("5%", 0.05),
                                                  ("10%", 0.10), ("15%", 0.15))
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
        for half_spread_bp in self.assumed_half_spreads_bp:
            check_assumed_half_spread(half_spread_bp / 1e4)


@dataclass
class LadderResult:
    ladder: pd.DataFrame
    trades: pd.DataFrame
    hourly: pd.DataFrame
    frames: dict[str, pd.DataFrame]
    funding_check: pd.DataFrame
    regimes: pd.DataFrame
    extremes: pd.DataFrame
    basis: pd.DataFrame
    margins: dict[str, float]        # maintenance margin per coin (summary.json)
    coins: tuple[str, ...]
    start: str                       # the run window, UTC ISO
    end: str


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


def _period_rows(hourly: dict[str, np.ndarray], trades: dict[str, np.ndarray], adverse: np.ndarray,
                 leverages: Sequence[float], margin: float,
                 periods: list[tuple[str, int, int]]) -> dict[float, list[dict]]:
    """Per leverage, metrics.summarise_arrays per period on slices; a period counts the trades that enter in it.
    Only the capital returns and the margin financing depend on the leverage; the rest is extracted once."""
    components = {name: hourly[name] for name in COMPONENTS}
    held, r_8h = hourly["held"], hourly["r_8h"]
    first, last = trades["entry_row"], trades["last_row"] + 1                     # a trade's rows [first, last)
    slices = []
    for period, a, b in periods:
        own = (first >= a) & (first < b)
        slices.append((period, a, b, {name: values[a:b] for name, values in components.items()},
                       trades["hours"][own], trades["perp_side"][own], first[own] - a, np.minimum(last[own], b) - a,
                       adverse[own], {"n_closed_at_gap": int(trades["closed_at_gap"][own].sum()),
                                      "n_open_at_end": int(trades["open_at_end"][own].sum())}))
    by_leverage = {}
    for leverage in leverages:
        financing = margin_cost(held, r_8h, leverage)
        returns = capital_returns(hourly["total"], financing, leverage)
        by_leverage[leverage] = [
            {"period": period, **summarise_arrays(returns[a:b], period_components, held[a:b], financing[a:b], *trade,
                                                  leverage=leverage, maintenance_margin=margin,
                                                  bootstrap=period in BOOTSTRAP_PERIODS), **counts}
            for period, a, b, period_components, *trade, counts in slices]
    return by_leverage


def _run_level(level: _Level, variant: str, config: LadderConfig, margin: float,
               leverage_reasons: dict[float, str | None], report_only: bool, out: dict[str, list]) -> None:
    """Every cell of one level frame and variant: rows into out["ladder"], report cells' hourly rows and trades into
    out["hourly"] / out["trades"]. held, the P&L and every metric are computed once per (m, k_fees, target), which
    fixes theta, and shared by the cells (tiers and legs) with the same round-trip fee. leverage_reasons: per
    leverage (config order) its not-run reason or None; a not-run leverage gets one "full" row and no compute.
    Positions, P&L and trades are arrays; frames are built only for the report cells."""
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
    # only the report cells' hourly rows and trades are kept: one 31k-row hourly frame per key would hold ~3 MB each
    report_keys = {key for _, key, report in cells if report}
    runnable = [leverage for leverage, reason in leverage_reasons.items() if reason is None]
    market = market_arrays(frame, "prices" if level.name == "L2" else "premium") if runnable else None
    computed: dict[tuple, tuple] = {}
    for (tier, legs, m, target), key, report in cells:
        if report_only and not report:
            continue
        multiple, fees_k, _ = key
        if runnable and key not in computed:
            threshold = 0.0 if tier is None else multiple * round_trip_cost(tier, legs, *spreads)
            try:
                held = held_positions(delta, tradable, threshold, StrategyParams(
                    exit_target=target, directions=level.directions, lag=variant != "no_lag"))
            except ExitTargetAboveThreshold as error:
                computed[key] = (str(error), None, None, {})
            else:
                hourly = hourly_arrays(market, held, fees_k / 2, borrow_8h=level.borrow_8h,
                                       short_spot_earns_r=level.name == "L0")
                trades = trade_arrays(hourly, market.time_ms)
                adverse = worst_adverse_moves(
                    level.extremes, market.time_ms[trades["entry_row"]], market.time_ms[trades["last_row"]],
                    trades["open_at_end"], trades["perp_side"])
                metrics = _period_rows(hourly, trades, adverse, runnable, margin, periods)
                kept = ((hourly_frame(market, hourly),
                         trades_frame(market.times, market.coin, trades).assign(adverse_move=adverse))
                        if key in report_keys else (None, None))
                computed[key] = (None, *kept, metrics)
        cell = {"level": level.name, "variant": variant, "coin": level.coin, "r_label": level.r_label,
                "tier": "none" if tier is None else tier.name, "legs": legs, "threshold_multiple": m,
                "exit_target": target, "assumed_half_spread_bp": level.assumed_half_spread_bp}
        # no runnable leverage: nothing computed, every leverage has its own reason
        cell_reason, hourly, trades, metrics = computed.get(key, (None, None, None, {}))
        for leverage, reason in leverage_reasons.items():
            reason = reason or cell_reason
            if reason is not None:
                out["ladder"].append({**cell, "leverage": leverage, "period": "full", "not_run_reason": reason})
            else:
                out["ladder"].extend({**cell, "leverage": leverage, **row} for row in metrics[leverage])
        if report and hourly is not None:
            ids = {name: cell[name] for name in REPORT_KEY_COLUMNS}
            out["hourly"].append(hourly.assign(**ids))
            out["trades"].append(trades.assign(**ids))


def default_workers() -> int:
    """Half the logical CPUs: about one per physical core, and each process holds ~0.4 GB at 31k hourly rows
    (measured), so the default leaves memory for the rest of a laptop."""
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
    if unit.executable is not None:
        executable = with_rate(unit.executable, unit.r)
        directions = "both" if config.allow_short_spot else "long_spot"
        for half_spread_bp in config.assumed_half_spreads_bp:
            yield _Level("L2", unit.coin, unit.r_label, half_spread_bp,
                         with_assumed_half_spread(executable, half_spread_bp / 1e4), unit.executable_bars, directions,
                         rate_8h_from_annual(config.borrow_annual), unit.overlap_start)


def _run_unit(unit: _Unit) -> dict[str, list]:
    """Every level frame of one coin and r label, in order (a worker process runs one unit)."""
    out: dict[str, list] = {"ladder": [], "hourly": [], "trades": []}
    for level in _levels(unit):
        variants = ("decide_premium", "decide_exec") if level.name == "L2" else ("decide_premium",)
        for variant in variants:
            _run_level(level, variant, unit.config, unit.margin, unit.leverage_reasons, False, out)
        _run_level(level, "no_lag", unit.config, unit.margin, unit.leverage_reasons, True, out)
    return out


def _rates(config: LadderConfig) -> list[tuple[str, float | pd.Series]]:
    rates: list[tuple[str, float | pd.Series]] = list(config.rates_annual)
    if config.rate_csv is not None:
        rates.append(("csv", load_rate_csv(config.rate_csv)))
    return rates


def _by_coin(frame: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """A funding_base / executable_base frame split into one frame per coin."""
    return {coin: rows.reset_index(drop=True) for coin, rows in frame.groupby("coin", sort=True)}


def _stack(frames: list[pd.DataFrame], columns: list[str]) -> pd.DataFrame:
    """The report cells' rows; without report cells (no taker/taker, m 1 or target 0 in the grid) an empty table
    with the same columns."""
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=[*columns, *REPORT_KEY_COLUMNS])


def run_ladder(coins: Sequence[str], start, end, config: LadderConfig = LadderConfig(), *, source=None,
               client=None, workers: int | None = None) -> LadderResult:
    """Run every cell for coins in [start, end) and return the tables of the report (write_arb_report).

    Reads funding through load_funding (source: None = the database, or an export folder) and collected trades for
    the L2 spreads; fetches candles, meta and spotMeta read-only from the API. Never writes anywhere.
    ladder: one row per cell x leverage x period (CELL_COLUMNS + every summarise key + n_closed_at_gap,
    n_open_at_end, not_run_reason); a cell whose exit target is above its entry threshold, and every leverage above
    the coin's maxLeverage (or liquidated on entry), has one "full" row per leverage with not_run_reason and no
    metrics. returns_conditional_on_survival marks rows with liquidated trades (their returns assume survival).
    hourly / trades: the report cells only (first tier, taker/taker, m 1, target 0; L0 target 0), per notional,
    with REPORT_KEY_COLUMNS.
    workers: processes for the (coin, r label) units, default default_workers() (1 = in this process); the result
    does not depend on it.
    """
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

    units = []        # one per coin and r label: independent, so they run in parallel processes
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
                               overlap_start, margins[coin], leverage_reasons, config))
    workers = min(workers or default_workers(), len(units))
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            done = list(pool.map(_run_unit, units))
    else:
        done = [_run_unit(unit) for unit in units]
    out = {name: [item for unit_out in done for item in unit_out[name]] for name in ("ladder", "hourly", "trades")}

    frames_out = {}
    for name in ("L0", "L1"):
        if name in config.levels:
            frames_out[name] = pd.concat([with_rate(funding_by_coin[coin], r).assign(r_label=label)
                                          for label, r in rates for coin in sorted(coins)], ignore_index=True)
    if executable_by_coin:
        pieces = []
        for label, r in rates:
            rated = {coin: with_rate(executable_by_coin[coin], r) for coin in sorted(coins)}
            pieces += [with_assumed_half_spread(rated[coin], bp / 1e4).assign(r_label=label, assumed_half_spread_bp=bp)
                       for bp in config.assumed_half_spreads_bp for coin in sorted(coins)]
        frames_out["L2"] = pd.concat(pieces, ignore_index=True)
    ladder = pd.DataFrame(out["ladder"])
    ladder = ladder[[*CELL_COLUMNS, *[name for name in ladder.columns if name not in CELL_COLUMNS]]]
    if "not_run_reason" not in ladder:
        ladder["not_run_reason"] = None
    return LadderResult(
        ladder=ladder, trades=_stack(out["trades"], [*TRADE_COLUMNS, "adverse_move"]),
        hourly=_stack(out["hourly"], HOURLY_COLUMNS), frames=frames_out,
        funding_check=funding_check,
        regimes=funding_regimes(checked),
        extremes=extremes, basis=basis, margins=margins, coins=tuple(coins),
        start=format_utc(start_ms, "%Y-%m-%dT%H:%M:%SZ"), end=format_utc(end_ms, "%Y-%m-%dT%H:%M:%SZ"),
    )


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


def _first_grid_point(rows: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    """The rows of the first value of each column (one r label / assumed spread) so spans count hours once."""
    for name in columns:
        if len(rows):
            rows = rows[rows[name] == rows[name].iloc[0]]
    return rows


def _summary(result: LadderResult, config: LadderConfig, generated_at: str) -> dict:
    counts = result.funding_check.set_index("coin")
    trades = result.trades
    ladder = result.ladder
    per_coin = {}
    for coin in result.coins:
        coin_trades = trades[trades["coin"] == coin]
        coin_ladder = ladder[ladder["coin"] == coin]
        ran_full = coin_ladder[coin_ladder["not_run_reason"].isna() & (coin_ladder["period"] == "full")
                               & (coin_ladder["leverage"] == config.leverages[0])]
        spans = {}
        for level, frame in result.frames.items():
            rows = _first_grid_point(frame[frame["coin"] == coin],
                                     ["r_label", "assumed_half_spread_bp"] if level == "L2" else ["r_label"])
            spans[level] = {"first": _json_time(rows["time"].min()), "last": _json_time(rows["time"].max()),
                            "rows": len(rows), "tradable_rows": int(rows["tradable"].sum())}
        spread_assumed_share = None
        if "L2" in result.frames:
            l2 = result.frames["L2"]
            tradable = l2[(l2["coin"] == coin) & l2["tradable"]]
            spread_assumed_share = float(tradable["spread_assumed"].mean()) if len(tradable) else None
        per_coin[coin] = {
            "excluded_hours": {name: int(counts.loc[coin, name]) for name in ("n_missing", "n_legacy", "n_mismatch")},
            "report_cell_trades": {"n_closed_at_gap": int(coin_trades["closed_at_gap"].sum()),
                                   "n_open_at_end": int(coin_trades["open_at_end"].sum())},
            "grid_trades_full_period": {name: int(ran_full[name].sum()) if name in ran_full else 0
                                        for name in ("n_trades", "n_closed_at_gap", "n_open_at_end")},
            "ladder_risk": {
                "max_bootstrap_dropped_fraction": coin_ladder["bootstrap_dropped_fraction"].max()
                if "bootstrap_dropped_fraction" in coin_ladder else None,
                "sum_n_adverse_unknown": int(coin_ladder["n_adverse_unknown"].sum())
                if "n_adverse_unknown" in coin_ladder else 0,
                "n_cells_returns_conditional_on_survival": int(
                    coin_ladder.loc[coin_ladder["period"] == "full", "returns_conditional_on_survival"].eq(True).sum())
                if "returns_conditional_on_survival" in coin_ladder else 0,
            },
            "data_spans": spans,
            "spread_assumed_share_of_l2_tradable_hours": spread_assumed_share,
            "maintenance_margin": result.margins.get(coin),
        }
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
        "disclaimer": DISCLAIMER,
    }


def write_arb_report(out_dir: str, result: LadderResult, config: LadderConfig, generated_at: str) -> None:
    """The report folder: ladder.csv, trades.csv, hourly.parquet, funding_check.csv (regimes with the per-coin
    excluded-hour counts), basis.csv, frames/<level>.parquet and frames/daily_extremes.parquet (the exact inputs),
    summary.json and DISCLAIMER.txt."""
    os.makedirs(os.path.join(out_dir, "frames"), exist_ok=True)
    result.ladder.to_csv(os.path.join(out_dir, "ladder.csv"), index=False)
    result.trades.to_csv(os.path.join(out_dir, "trades.csv"), index=False)
    result.hourly.to_parquet(os.path.join(out_dir, "hourly.parquet"), index=False)
    result.regimes.merge(result.funding_check, on="coin", how="left").to_csv(
        os.path.join(out_dir, "funding_check.csv"), index=False)
    result.basis.to_csv(os.path.join(out_dir, "basis.csv"), index=False)
    for level, frame in result.frames.items():
        frame.to_parquet(os.path.join(out_dir, "frames", f"{level}.parquet"), index=False)
    result.extremes.to_parquet(os.path.join(out_dir, "frames", "daily_extremes.parquet"), index=False)
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as handle:
        json.dump(_json_safe(_summary(result, config, generated_at)), handle, indent=2, allow_nan=False, default=str)
    with open(os.path.join(out_dir, "DISCLAIMER.txt"), "w", encoding="utf-8") as handle:
        handle.write(DISCLAIMER + "\n")


def run_arb_backtest(args) -> None:
    if args.start >= args.end:
        raise SystemExit("--start must be before --end")
    coins = list(dict.fromkeys([*args.coins, *(THIN_COINS if args.thin else ())]))
    config = LadderConfig(levels=tuple(args.levels), rate_csv=args.rate_csv, allow_short_spot=args.allow_short_spot,
                          borrow_annual=args.borrow_annual_pct / 100)
    generated_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    result = run_ladder(coins, args.start, args.end, config, source=args.source, workers=args.workers)
    out_dir = os.path.join(args.out_dir, generated_at)
    write_arb_report(out_dir, result, config, generated_at)
    not_run = int(result.ladder["not_run_reason"].notna().sum())
    print(f"wrote {out_dir}/  {len(result.ladder)} ladder rows ({not_run} not run), {len(result.trades)} report-cell trades")


def add_arb_backtest_parser(subparsers) -> None:
    p = subparsers.add_parser("arb-backtest", help="perp vs Hyperliquid spot arbitrage backtest grid (writes arb_output/)")
    p.add_argument("--coins", type=csv_list(SPOT_PAIRS, "coins"), default=list(DEFAULT_COINS),
                   help=f"comma-separated perps with a spot pair (default {','.join(DEFAULT_COINS)})")
    p.add_argument("--thin", action="store_true", help=f"also the thin coins {','.join(THIN_COINS)}")
    p.add_argument("--start", type=utc_time, required=True, help="inclusive start, UTC")
    p.add_argument("--end", type=utc_time, required=True, help="exclusive end, UTC")
    p.add_argument("--levels", type=csv_list(LEVELS, "levels"), default=list(LEVELS))
    p.add_argument("--rate-csv", help="CSV with columns time, r_annual: adds the r label 'csv'")
    p.add_argument("--allow-short-spot", action="store_true", help="L2 may short spot (long perp), paying the borrow fee")
    p.add_argument("--borrow-annual-pct", type=number(float, lo=0), default=0.0,
                   help="borrow fee of short spot, %%/yr (only with --allow-short-spot)")
    p.add_argument("--source", help="export folder to read funding and trades from (default: the database, read only)")
    p.add_argument("--out-dir", default="arb_output")
    p.add_argument("--workers", type=number(int, lo=1), default=None,
                   help="processes for the (coin, r) units (default: half the logical CPUs, ~0.4 GB each; 1 = none)")
    p.set_defaults(func=run_arb_backtest)
