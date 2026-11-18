"""Pure parsers for Hyperliquid websocket messages (bbo and trades channels).

Turns decoded websocket JSON into typed records with prices and sizes already
converted to fixed-point integers. No I/O, no database access.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from research.marketdata.units import SCALES, Grid, from_fixed, on_grid

logger = logging.getLogger(__name__)

DATA_CHANNELS = ("bbo", "trades")


class HyperliquidWsError(Exception):
    """Raised when the websocket reports an error channel message."""


@dataclass(slots=True)
class BboRecord:
    coin: str
    server_time: int
    bid_px: int | None
    bid_sz: int | None
    bid_n: int | None
    ask_px: int | None
    ask_sz: int | None
    ask_n: int | None


@dataclass(slots=True)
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


_warned: set[tuple[str, str, str]] = set()   # (coin, field, verdict) already reported


def _fixed(value: str, coin: str, grid: Grid | None, kind: Literal["px", "sz"], field: str) -> int:
    """A wire price/size as fixed point, checked against the coin's grid; anything but an exact
    match is reported once per coin+field (and stored, see ``on_grid``)."""
    fixed, verdict = on_grid(value, SCALES[kind], grid, kind)
    if verdict != "exact" and (key := (coin, field, verdict)) not in _warned:
        _warned.add(key)
        if verdict == "snapped":
            logger.warning("%s %s %r had exchange float noise; stored as %s (reported once per coin)",
                           coin, field, value, from_fixed(fixed, SCALES[kind]))
        else:
            logger.warning("%s %s %r is off %s's grid; stored unchanged (reported once per coin)",
                           coin, field, value, coin)
    return fixed


_NO_LEVEL = (None, None, None)


def _parse_level(level: dict[str, Any] | None, coin: str, grid: Grid | None) -> tuple[int | None, int | None, int | None]:
    """Return (px, sz, n) for one bbo side; a null side yields all None."""
    if level is None:
        return _NO_LEVEL
    px = _fixed(level["px"], coin, grid, "px", "px")
    sz = _fixed(level["sz"], coin, grid, "sz", "sz")
    n = _integer(level["n"], "n")
    if px < 0 or sz < 0 or n < 0:   # never negative on the wire; reject garbage
        raise ValueError(f"negative px, sz or n in {level!r}")
    return px, sz, n


def _bbo_record(data: dict[str, Any], bid: dict[str, Any] | None, ask: dict[str, Any] | None,
                grids: Mapping[str, Grid]) -> BboRecord:
    coin = data["coin"]
    grid = grids.get(coin)
    return BboRecord(coin, _integer(data["time"], "time"), *_parse_level(bid, coin, grid),
                     *_parse_level(ask, coin, grid))


def _parse_trade(trade: dict[str, Any], grids: Mapping[str, Grid]) -> TradeRecord:
    coin = trade["coin"]
    grid = grids.get(coin)
    px = _fixed(trade["px"], coin, grid, "px", "trade px")
    sz = _fixed(trade["sz"], coin, grid, "sz", "trade sz")
    if px < 0 or sz < 0:
        raise ValueError(f"negative px or sz in {trade!r}")
    users = trade.get("users") or []
    return TradeRecord(
        coin=coin,
        tid=_integer(trade["tid"], "tid"),
        server_time=_integer(trade["time"], "time"),
        side=trade["side"],
        px=px,
        sz=sz,
        hash=trade.get("hash"),
        buyer=users[0] if len(users) > 0 else None,
        seller=users[1] if len(users) > 1 else None,
    )


def parse_book_top(msg: dict[str, Any], grids: Mapping[str, Grid]) -> BboRecord:
    """Top of book of an ``l2Book`` message as a BboRecord (an empty side -> all None). Used to
    seed the BBO on (re)subscribe, because the ``bbo`` channel only sends on a change and sends
    nothing on subscribe."""
    data = msg["data"]
    bids, asks = data["levels"]
    return _bbo_record(data, bids[0] if bids else None, asks[0] if asks else None, grids)


def parse_message(msg: dict[str, Any], grids: Mapping[str, Grid]) -> list[BboRecord | TradeRecord]:
    """Parse one decoded websocket message into records; ``grids`` maps coin -> its price/size grid
    (a coin missing from it is checked against the 1e-8 storage grid only).

    bbo -> one BboRecord; trades -> one TradeRecord per element; error ->
    raises HyperliquidWsError; any other channel (subscriptionResponse, pong,
    l2Book -- see ``parse_book_top`` -- ...) -> [].
    """
    channel = msg.get("channel")
    if channel == "bbo":
        data = msg["data"]
        bid, ask = data["bbo"]
        return [_bbo_record(data, bid, ask, grids)]
    if channel == "trades":
        return [_parse_trade(t, grids) for t in msg["data"]]
    if channel == "error":
        raise HyperliquidWsError(str(msg.get("data")))
    return []
