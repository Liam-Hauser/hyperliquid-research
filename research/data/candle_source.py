"""Where candles come from. Both sources return rows in the shape
research.data.repository.candle_series returns:
    {"server_time": <bar OPEN ms>, "open", "high", "low", "close", "volume"}

ApiCandleSource fetches straight from the public info API into memory and never
touches a database. DbCandleSource backfills into the shared reference database
through the existing idempotent backfill and reads back through the repository;
it WRITES to that database, so it is only ever used when the owner runs
`screen --source db` deliberately."""

from __future__ import annotations

from research.data.backfill import backfill_candles
from research.data.candle_fetch import fetch_candles_chunked
from research.data.repository import candle_series, resolve_asset_id
from research.data.universe import MarketInfo


def _normalise(record: dict) -> dict:
    return {"server_time": int(record["t"]), "open": float(record["o"]), "high": float(record["h"]),
            "low": float(record["l"]), "close": float(record["c"]), "volume": float(record["v"])}


class ApiCandleSource:
    def __init__(self, client, interval: str = "1h"):
        self._client = client
        self._interval = interval
        self._cache: dict[tuple[str, int, int], list[dict]] = {}

    def candles(self, market: MarketInfo, start_ms: int, end_ms: int) -> list[dict]:
        key = (market.name, start_ms, end_ms)
        if key not in self._cache:
            raw = fetch_candles_chunked(self._client, market.dex, market.ticker, start_ms, end_ms,
                                        self._interval)
            rows = [_normalise(r) for r in raw]
            # The API's endTime is inclusive on bar open; the repository query is half-open [start, end).
            self._cache[key] = [r for r in rows if start_ms <= r["server_time"] < end_ms]
        return self._cache[key]


class DbCandleSource:
    """Backfill-then-read against the reference database."""

    def __init__(self, session, client, interval: str = "1h"):
        self._session, self._client, self._interval = session, client, interval

    def candles(self, market: MarketInfo, start_ms: int, end_ms: int) -> list[dict]:
        backfill_candles(self._session, self._client, market.dex, market.ticker, start_ms, end_ms,
                         self._interval)
        self._session.commit()
        coin_id = resolve_asset_id(self._session, market.dex, market.ticker)
        if coin_id is None:
            raise RuntimeError(f"no asset row for {market.name} after its backfill")
        return candle_series(self._session, coin_id, start_ms, end_ms, self._interval)
