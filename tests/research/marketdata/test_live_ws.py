"""Read-only smoke test against the PUBLIC Hyperliquid websocket (no database). Skipped unless RUN_LIVE_TESTS=1."""
import os
import threading
import time

import pytest

from research.marketdata.parsers import BboRecord, TradeRecord, parse_message
from research.marketdata.ws_client import HyperliquidWsClient

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("RUN_LIVE_TESTS") != "1",
                       reason="set RUN_LIVE_TESTS=1 to run the read-only live websocket smoke test"),
]

LISTEN_S = 15


def test_btc_bbo_and_trades_parse_from_the_public_websocket():
    messages: list[dict] = []
    client = HyperliquidWsClient(
        on_message=lambda msg, _recv_ms: messages.append(msg), on_connect=lambda _ms: None,
        on_subscribed=lambda *_: None, on_disconnect=lambda _info: None)
    client.subscribe("bbo", "BTC")
    client.subscribe("trades", "BTC")

    stop = threading.Event()
    thread = threading.Thread(target=client.run, args=(stop,), daemon=True)
    thread.start()
    time.sleep(LISTEN_S)
    stop.set()
    thread.join(timeout=10)
    assert not thread.is_alive()

    records = [r for msg in list(messages) for r in parse_message(msg, {})]
    assert any(isinstance(r, BboRecord) for r in records)
    assert any(isinstance(r, TradeRecord) for r in records)
