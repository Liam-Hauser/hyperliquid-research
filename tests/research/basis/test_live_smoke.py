"""Read-only smoke test against the PUBLIC Hyperliquid info API. Skipped unless RUN_LIVE_TESTS=1."""
import os

import pytest

from research.basis.universe import discover_markets
from research.data.hl_market_client import HyperliquidMarketClient

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("RUN_LIVE_TESTS") != "1",
                       reason="set RUN_LIVE_TESTS=1 to run the read-only live API smoke test"),
]


def test_discover_markets_against_the_public_api():
    markets = discover_markets(HyperliquidMarketClient(min_interval_s=0.4, max_retries=4, cache=True))
    assert any(m.dex == "xyz" and m.live for m in markets)
