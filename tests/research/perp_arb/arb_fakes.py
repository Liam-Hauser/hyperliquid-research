"""The one set of fakes for the perp_arb tests: a client that serves canned payloads and records its calls."""
import pandas as pd

from research.marketdata.coins import wire_coin

HOUR_MS = 3_600_000
FUNDING_SETTLE_DELAY_MS = 48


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

    def spot_meta(self):
        self.calls.append(("spot_meta",))
        return self._spot_meta_and_ctxs[0]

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
    zeros = {name: 0.0 for name in ("convergence_pnl", "funding_pnl", "rate_pnl", "borrow_pnl", "fee_pnl", "spread_pnl")}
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
