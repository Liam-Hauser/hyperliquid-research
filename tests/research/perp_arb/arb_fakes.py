"""The one set of fakes for the perp_arb tests: a client that serves canned payloads and records its calls."""
import json
import os

import numpy as np
import pandas as pd

from research.marketdata.coins import wire_coin
from research.perp_arb import frames, ladder
from research.perp_arb.frames import UNKNOWN_COIN_PREFIX
from research.perp_arb.funding_function import funding_rate_hourly

HOUR_MS = 3_600_000
DAY_MS = 86_400_000
FUNDING_SETTLE_DELAY_MS = 48
DAY0_MS = 1_735_689_600_000     # 2025-01-01 00:00 UTC
SPOT_META = {"tokens": [{"index": 0, "name": "USDC"}, {"index": 197, "name": "UBTC"}],
             "universe": [{"name": "@142", "tokens": [197, 0], "index": 142}]}


class FakeClient:
    def __init__(self, meta=None, spot_meta_and_ctxs=None, perp_ctxs=None, candles=None):
        self._meta = meta
        self._spot_meta_and_ctxs = spot_meta_and_ctxs
        self._perp_ctxs = perp_ctxs
        self._candles = candles or {}
        self.calls: list[tuple] = []

    def meta(self, dex=None):
        self.calls.append(("meta", dex))
        return self._meta

    def spot_meta_and_asset_ctxs(self):
        self.calls.append(("spot_meta_and_asset_ctxs",))
        return self._spot_meta_and_ctxs

    def meta_and_asset_ctxs(self, dex=None):
        self.calls.append(("meta_and_asset_ctxs", dex))
        return [self._meta, self._perp_ctxs]

    def fetch_candles(self, dex, ticker, start_ms, end_ms, interval="1h"):
        self.calls.append(("fetch_candles", dex, ticker, start_ms, end_ms, interval))
        rows = self._candles.get((wire_coin(dex, ticker), interval), [])
        return [row for row in rows if start_ms <= row["t"] <= end_ms]


def funding_frame_rows(coin: str, start, premiums, funding_rates) -> pd.DataFrame:
    """A load_funding-shaped frame: one row per hour from `start`, settled 48 ms past the hour."""
    first = pd.Timestamp(start, tz="UTC") if pd.Timestamp(start).tzinfo is None else pd.Timestamp(start)
    times = [first + pd.Timedelta(hours=k, milliseconds=FUNDING_SETTLE_DELAY_MS) for k in range(len(premiums))]
    return pd.DataFrame({"time": times, "coin": coin, "funding_rate": list(map(float, funding_rates)),
                         "premium": list(map(float, premiums))})


def candle(t_ms: int, o, h, l, c) -> dict:
    """A candleSnapshot wire record: string prices, hourly bar."""
    return {"t": t_ms, "T": t_ms + HOUR_MS - 1, "o": str(o), "h": str(h), "l": str(l), "c": str(c), "v": "1.0", "n": 1}


def market_frame(premiums, funding_rates, *, r_8h=0.0, tradable=None, coin="BTC", start="2025-01-01",
                 **extra_columns) -> pd.DataFrame:
    """A one-coin market frame (frames.FRAME_COLUMNS) on an hourly grid; tradable defaults to premium and funding
    both present. Extra columns (perp_close, spot_half_spread, ...) are added as given."""
    premium = pd.Series(premiums, dtype=float)
    funding_rate = pd.Series(funding_rates, dtype=float)
    if tradable is None:
        tradable = premium.notna() & funding_rate.notna()
    tradable = pd.Series(tradable, dtype=bool)
    times = pd.date_range(pd.Timestamp(start, tz="UTC"), periods=len(premium), freq="h", name="time")
    return pd.DataFrame({"time": times, "coin": coin, "premium": premium, "funding_rate": funding_rate,
                         "fits": tradable, "regime_id": 0, "r_8h": float(r_8h), "tradable": tradable,
                         **{name: pd.Series(values, dtype=float) for name, values in extra_columns.items()}})


def hourly_rows(totals, held=None, *, r_8h=0.0, start="2025-01-01", coin="BTC") -> pd.DataFrame:
    """An accounting.HOURLY_COLUMNS-shaped frame for one coin; every P&L component is 0 except `total`."""
    n = len(totals)
    held = [0] * n if held is None else held
    times = pd.date_range(pd.Timestamp(start, tz="UTC"), periods=n, freq="h")
    zeros = dict.fromkeys(("convergence_pnl", "funding_pnl", "rate_pnl", "borrow_pnl", "fee_pnl", "spread_pnl"), 0.0)
    return pd.DataFrame({"time": times, "coin": coin, "held": pd.Series(held, dtype="int8"), "r_8h": float(r_8h),
                         **zeros, "total": pd.Series(totals, dtype=float), "gap": False})


def hourly_candles(first_open_ms: int, closes) -> list[dict]:
    """One hourly candleSnapshot record per close, from `first_open_ms`; open = high = low = close except high/low
    straddle the close by 1 so the L2 adverse-move columns are distinguishable."""
    return [candle(first_open_ms + k * HOUR_MS, close, float(close) + 1, float(close) - 1, close)
            for k, close in enumerate(closes)]


def trade_rows(coin: str, times, px, sides, replay=None, connection_id=None) -> pd.DataFrame:
    """A load_trades-shaped frame (the columns the spread estimator reads): time (UTC), coin, tid, side, px, sz,
    replay, connection_id (one connection, 1, unless given)."""
    n = len(px)
    return pd.DataFrame({"time": pd.to_datetime(list(times), utc=True), "coin": coin, "tid": range(n),
                         "side": list(sides), "px": list(map(float, px)), "sz": 1.0,
                         "replay": [False] * n if replay is None else list(replay),
                         "connection_id": [1] * n if connection_id is None else list(connection_id)})


def fake_client(hourly_perp=None, hourly_spot=None) -> FakeClient:
    """BTC against spot @142, one daily bar on 2025-01-01, and hourly bars when given."""
    candles = {("BTC", "1d"): [candle(DAY0_MS, 100, 103, 98, 101)]}
    if hourly_perp is not None:
        candles[("BTC", "1h")] = hourly_perp
        candles[("@142", "1h")] = hourly_spot
    return FakeClient(meta={"universe": [{"name": "BTC", "maxLeverage": 40}]},
                      spot_meta_and_ctxs=[SPOT_META, [{"coin": "@142", "midPx": "100.1", "markPx": "100.0"}]],
                      perp_ctxs=[{"oraclePx": "100.0"}], candles=candles)


def use_client(monkeypatch, client):
    """Make `run_ladder` build `client` as its API client."""
    monkeypatch.setattr(ladder, "HyperliquidMarketClient", lambda **options: client)
    return client


def synthetic_btc_client(monkeypatch, n_hours: int, start: pd.Timestamp, *, mismatch_hours=(), missing_hour=None):
    """Patch the data loaders of `frames` with `n_hours` of seeded BTC funding (an AR(1) premium and Phi-exact
    rates; optionally rates off by 1e-6 at `mismatch_hours`, each a Phi regime change in and out, and one hour
    dropped at `missing_hour`) and make `run_ladder` use (and return) a fake client with matching hourly perp/spot bars and daily bars. No
    network, no database."""
    rng = np.random.default_rng(7)
    premium = np.empty(n_hours)
    premium[0] = 1e-4
    for t in range(1, n_hours):
        premium[t] = 1e-4 + 0.9 * (premium[t - 1] - 1e-4) + rng.normal(0, 6e-4)
    premium = np.round(premium, 7)
    rates = funding_rate_hourly(premium)
    rates[list(mismatch_hours)] += 1e-6
    records = funding_frame_rows("BTC", start, premium, rates)
    if missing_hour is not None:
        records = records.drop(index=missing_hour).reset_index(drop=True)
    monkeypatch.setattr(frames, "load_funding", lambda coins, s, e, *, source=None: records)
    monkeypatch.setattr(frames, "load_trades", lambda name, s, e, *, source=None: (_ for _ in ()).throw(
        ValueError(f"{UNKNOWN_COIN_PREFIX}: {name}")))
    start_ms = int(start.timestamp() * 1000)
    oracle = 100 * np.exp(np.cumsum(rng.normal(0, 0.003, n_hours)))
    perp = np.round(oracle * (1 + premium + rng.normal(0, 2e-4, n_hours)), 4)
    spot = np.round(oracle * (1 + rng.normal(0, 3e-4, n_hours)), 4)
    client = fake_client(hourly_candles(start_ms - HOUR_MS, perp), hourly_candles(start_ms - HOUR_MS, spot))
    client._candles[("BTC", "1d")] = [candle(start_ms + k * DAY_MS - DAY_MS, 100, 100 + k % 5, 95 - k % 3, 100)
                                      for k in range(n_hours // 24 + 2)]
    return use_client(monkeypatch, client)


def exit_worker_process(unit):
    """A stand-in for ladder._run_unit that ends its process at once, as an out-of-memory kill would (module level,
    so a worker process can import it)."""
    os._exit(3)


def raise_worker_thread_variables(unit):
    """A stand-in for ladder._run_unit that fails with the worker process's BLAS/OpenMP thread variables as JSON."""
    raise RuntimeError(json.dumps({name: os.environ.get(name) for name in
                                   ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS")}))
