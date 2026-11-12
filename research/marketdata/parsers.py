"""Pure parsers for Hyperliquid websocket messages (bbo and trades channels).

Turns decoded websocket JSON into typed records with prices and sizes already
converted to fixed-point integers. No I/O, no database access.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from research.marketdata.units import PX_SCALE, SZ_SCALE, from_fixed, to_fixed

logger = logging.getLogger(__name__)

DATA_CHANNELS = ("bbo", "trades")


class HyperliquidWsError(Exception):
    """Raised when the websocket reports an error channel message."""


@dataclass(frozen=True)
class BboRecord:
    coin: str
    server_time: int
    bid_px: int | None
    bid_sz: int | None
    bid_n: int | None
    ask_px: int | None
    ask_sz: int | None
    ask_n: int | None


@dataclass(frozen=True)
class TradeRecord:
    coin: str
    tid: int
    server_time: int
    side: str
    px: int
    sz: int
    hash: str | None
    buyer: str | None
    seller: str | None


def _integer(value: Any, what: str) -> int:
    """tid / time / n must be JSON integers: bools, strings and fractional or
    non-finite numbers are rejected (never truncated); an integral float is exact."""
    if isinstance(value, bool):
        raise TypeError(f"{what} must be an integer, got {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise ValueError(f"{what} must be an integer, got {value!r}")


def _non_negative(value: int, what: str) -> int:
    """Prices, sizes and order counts are never negative on the wire; reject garbage."""
    if value < 0:
        raise ValueError(f"negative {what}: {value}")
    return value


_noise_warned: set[tuple[str, str]] = set()   # (coin, field) already reported


def _wire_fixed(value: Any, scale: int, coin: str, field: str) -> int:
    """Exact fixed point; float noise printed by the exchange (seen live: W level size
    "1289066.8999999999" = 1289066.9) is snapped to its true value and reported once per coin+field."""
    try:
        return to_fixed(value, scale)
    except ValueError:
        fixed = to_fixed(value, scale, float_noise_ok=True)   # still raises if it is not just noise
        if (coin, field) not in _noise_warned:
            _noise_warned.add((coin, field))
            logger.warning("%s %s %r had exchange float noise; stored as %s (reported once per coin)",
                           coin, field, value, from_fixed(fixed, scale))
        return fixed


def _parse_level(level: dict[str, Any] | None, coin: str = "?") -> tuple[int | None, int | None, int | None]:
    """Return (px, sz, n) for one bbo side; a null side yields all None."""
    if level is None:
        return None, None, None
    return (
        _non_negative(_wire_fixed(level["px"], PX_SCALE, coin, "px"), "px"),
        _non_negative(_wire_fixed(level["sz"], SZ_SCALE, coin, "sz"), "sz"),
        _non_negative(_integer(level["n"], "n"), "n"),
    )


def _parse_bbo(data: dict[str, Any]) -> BboRecord:
    bid, ask = data["bbo"]
    bid_px, bid_sz, bid_n = _parse_level(bid, data.get("coin", "?"))
    ask_px, ask_sz, ask_n = _parse_level(ask, data.get("coin", "?"))
    return BboRecord(
        coin=data["coin"],
        server_time=_integer(data["time"], "time"),
        bid_px=bid_px,
        bid_sz=bid_sz,
        bid_n=bid_n,
        ask_px=ask_px,
        ask_sz=ask_sz,
        ask_n=ask_n,
    )


def _parse_trade(trade: dict[str, Any]) -> TradeRecord:
    users = trade.get("users") or []
    return TradeRecord(
        coin=trade["coin"],
        tid=_integer(trade["tid"], "tid"),
        server_time=_integer(trade["time"], "time"),
        side=trade["side"],
        px=_non_negative(_wire_fixed(trade["px"], PX_SCALE, trade.get("coin", "?"), "trade px"), "px"),
        sz=_non_negative(_wire_fixed(trade["sz"], SZ_SCALE, trade.get("coin", "?"), "trade sz"), "sz"),
        hash=trade.get("hash"),
        buyer=users[0] if len(users) > 0 else None,
        seller=users[1] if len(users) > 1 else None,
    )


def parse_book_top(msg: dict[str, Any]) -> BboRecord | None:
    """Top of book of an ``l2Book`` message as a BboRecord (an empty side -> all None);
    None for any other channel. Used to seed the BBO on (re)subscribe, because the
    ``bbo`` channel only sends on a change and sends nothing on subscribe."""
    if msg.get("channel") != "l2Book":
        return None
    data = msg["data"]
    bids, asks = data["levels"]
    bid_px, bid_sz, bid_n = _parse_level(bids[0] if bids else None, data.get("coin", "?"))
    ask_px, ask_sz, ask_n = _parse_level(asks[0] if asks else None, data.get("coin", "?"))
    return BboRecord(
        coin=data["coin"],
        server_time=_integer(data["time"], "time"),
        bid_px=bid_px,
        bid_sz=bid_sz,
        bid_n=bid_n,
        ask_px=ask_px,
        ask_sz=ask_sz,
        ask_n=ask_n,
    )


def parse_message(msg: dict[str, Any]) -> list[BboRecord | TradeRecord]:
    """Parse one decoded websocket message into records.

    bbo -> one BboRecord; trades -> one TradeRecord per element; error ->
    raises HyperliquidWsError; any other channel (subscriptionResponse, pong,
    l2Book -- see ``parse_book_top`` -- ...) -> [].
    """
    channel = msg.get("channel")
    if channel == "bbo":
        return [_parse_bbo(msg["data"])]
    if channel == "trades":
        return [_parse_trade(t) for t in msg["data"]]
    if channel == "error":
        raise HyperliquidWsError(str(msg.get("data")))
    return []
