"""General, venue-general Hyperliquid REST client -- any dex, any ticker.
No pair-discovery logic here (that concept belonged to the removed live
bot); just the raw endpoints research needs for backfill."""

from __future__ import annotations

import requests

MAINNET_API_URL = "https://api.hyperliquid.xyz/info"


class HyperliquidMarketClient:
    def __init__(self, base_url: str = MAINNET_API_URL, session: requests.Session | None = None):
        self.base_url = base_url
        self.session = session or requests.Session()

    def _post(self, payload: dict) -> dict | list:
        response = self.session.post(self.base_url, json=payload, timeout=30)
        response.raise_for_status()
        return response.json()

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
            "coin": f"{dex}:{ticker}",
            "startTime": start_ms,
            "endTime": end_ms,
        })

    def fetch_candles(self, dex: str, ticker: str, start_ms: int, end_ms: int,
                       interval: str = "1h") -> list[dict]:
        return self._post({
            "type": "candleSnapshot",
            "req": {"coin": f"{dex}:{ticker}", "interval": interval,
                     "startTime": start_ms, "endTime": end_ms},
        })
