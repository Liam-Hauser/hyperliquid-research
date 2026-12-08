"""General, venue-general Hyperliquid REST client -- any dex, any ticker.
No pair-discovery logic here (that concept belonged to the removed live
bot); just the raw endpoints research needs for backfill.

Pacing (by request weight; candleSnapshot is charged for the bars it returns), retry/backoff (429s,
connection errors, timeouts) and an in-process response cache are OPT-IN constructor options (all off by
default), so existing callers and tests keep their exact behaviour; the basis screener turns them on."""

from __future__ import annotations

import json
import time
from collections import deque

import requests

from research.marketdata.coins import wire_coin

MAINNET_API_URL = "https://api.hyperliquid.xyz/info"


# Hyperliquid's info rate limit is by request WEIGHT (1,200 per minute per IP): 20 for most requests, plus 1 per 60
# bars RETURNED for candleSnapshot (charged after the response: a chunk before a market listed returns nothing)
REQUEST_WEIGHT = 20.0
CANDLE_BARS_PER_WEIGHT = 60


class HyperliquidMarketClient:
    def __init__(self, base_url: str = MAINNET_API_URL, session: requests.Session | None = None, *,
                 min_interval_s: float = 0.0, max_retries: int = 0, cache: bool = False,
                 max_weight_per_min: float | None = None, timeout_s: float = 30, sleep=time.sleep, clock=time.monotonic):
        self.base_url = base_url
        self.session = session or requests.Session()
        self.min_interval_s = min_interval_s
        self.max_retries = max_retries
        self._cache: dict[str, dict | list] | None = {} if cache else None
        self._sleep = sleep
        self._clock = clock
        self._last_request_at: float | None = None
        self.max_weight_per_min = max_weight_per_min
        self.timeout_s = timeout_s
        self._weights: deque[tuple[float, float]] = deque()
        self._weight_used = 0.0   # running total for self._weights, so _wait_for_weight never rescans it

    def _pace(self) -> None:
        if self.min_interval_s <= 0:
            return
        if self._last_request_at is not None:
            wait = self.min_interval_s - (self._clock() - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
        self._last_request_at = self._clock()

    def _wait_for_weight(self) -> None:
        """Sliding 60 s window: sleep until a request's base weight fits in the per-minute budget, then charge it."""
        if self.max_weight_per_min is None:
            return
        while True:
            now = self._clock()
            while self._weights and now - self._weights[0][0] >= 60:
                self._weight_used -= self._weights.popleft()[1]
            if not self._weights or self._weight_used + REQUEST_WEIGHT <= self.max_weight_per_min:
                break
            self._sleep(self._weights[0][0] + 60 - now + 0.01)
        self._charge(REQUEST_WEIGHT)

    def _charge(self, weight: float) -> None:
        self._weights.append((self._clock(), weight))
        self._weight_used += weight

    def _post(self, payload: dict) -> dict | list:
        """POST with optional cache, pacing, and retry (with exponential backoff) on HTTP 429,
        connection errors and timeouts. Other HTTP errors are raised immediately."""
        key = None
        if self._cache is not None:
            key = json.dumps(payload, sort_keys=True)
            if key in self._cache:
                return self._cache[key]
        for attempt in range(self.max_retries + 1):
            self._wait_for_weight()
            self._pace()
            try:
                response = self.session.post(self.base_url, json=payload, timeout=self.timeout_s)
            except (requests.ConnectionError, requests.Timeout):
                if attempt < self.max_retries:
                    self._sleep(2 ** attempt)
                    continue
                raise
            if response.status_code == 429 and attempt < self.max_retries:
                self._sleep(2 ** attempt)   # 1s, 2s, 4s, ... -- the live API returns 429 when hit quickly
                continue
            response.raise_for_status()
            data = response.json()
            break
        if self.max_weight_per_min is not None and payload.get("type") == "candleSnapshot":
            self._charge(len(data) / CANDLE_BARS_PER_WEIGHT)
        if key is not None:
            self._cache[key] = data
        return data

    def perp_dexs(self) -> list:
        """Index 0 is always null (the native dex's placeholder); builder dexes follow."""
        return self._post({"type": "perpDexs"})

    def meta(self, dex: str | None = None) -> dict:
        """Universe metadata for one dex; `dex` is omitted from the payload for the native perp dex."""
        payload: dict = {"type": "meta"}
        if dex is not None:
            payload["dex"] = dex
        return self._post(payload)

    def spot_meta(self) -> dict:
        """{"tokens": [...], "universe": [...]}: spot tokens and pairs. A pair's wire name is
        universe[i].name ("PURR/USDC" or "@<index>"); tokens[k].index is the token id."""
        return self._post({"type": "spotMeta"})

    def spot_meta_and_asset_ctxs(self) -> list:
        """[spotMeta, assetCtxs]. NOT index-aligned: key each ctx by ctx["coin"] (the pair's wire name, "@142"),
        never by its position in spotMeta["universe"]."""
        return self._post({"type": "spotMetaAndAssetCtxs"})

    def meta_and_asset_ctxs(self, dex: str | None = None) -> list:
        """[meta, assetCtxs] for one dex (None = the native perp dex, `dex` omitted
        from the payload). meta["universe"][i] lines up with assetCtxs[i]; delisted
        markets stay in the universe and may lack an `isDelisted` key when live."""
        payload: dict = {"type": "metaAndAssetCtxs"}
        if dex is not None:
            payload["dex"] = dex
        return self._post(payload)

    def get_universe_asset(self, dex: str, ticker: str) -> dict | None:
        """Coin name on the wire for a HIP-3 dex is already dex-prefixed
        (e.g. "para:BIRD") -- match on that, matching what Hyperliquid
        itself returns, not a bare ticker."""
        meta = self._post({"type": "meta", "dex": dex})
        wire_name = f"{dex}:{ticker}"
        for asset in meta["universe"]:
            if asset["name"] == wire_name:
                return asset
        return None

    def get_perp_dex_index(self, dex: str) -> int:
        """Index 0 of perpDexs is always null (the native dex's placeholder)
        -- builder dex indices start at 1."""
        perp_dexs = self._post({"type": "perpDexs"})
        for i, entry in enumerate(perp_dexs):
            if entry is not None and entry.get("name") == dex:
                return i
        raise ValueError(f"dex {dex!r} not found in perpDexs")

    def get_index_in_meta(self, dex: str, ticker: str) -> int:
        meta = self._post({"type": "meta", "dex": dex})
        wire_name = f"{dex}:{ticker}"
        for i, asset in enumerate(meta["universe"]):
            if asset["name"] == wire_name:
                return i
        raise ValueError(f"{wire_name!r} not found in {dex}'s universe")

    def fetch_funding_history(self, dex: str, ticker: str, start_ms: int, end_ms: int) -> list[dict]:
        return self._post({
            "type": "fundingHistory",
            "coin": wire_coin(dex, ticker),
            "startTime": start_ms,
            "endTime": end_ms,
        })

    def fetch_candles(self, dex: str, ticker: str, start_ms: int, end_ms: int,
                       interval: str = "1h") -> list[dict]:
        return self._post({
            "type": "candleSnapshot",
            "req": {"coin": wire_coin(dex, ticker), "interval": interval,
                     "startTime": start_ms, "endTime": end_ms},
        })


def default_client(max_retries: int = 2) -> HyperliquidMarketClient:
    """The client for one-off market-data lookups: paced to stay well inside the rate limit."""
    return HyperliquidMarketClient(max_retries=max_retries, min_interval_s=0.2)
