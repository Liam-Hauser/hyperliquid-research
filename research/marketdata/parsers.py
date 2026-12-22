"""Pure parsers for Hyperliquid websocket messages (bbo, trades and activeAssetCtx channels).

Turns decoded websocket JSON into typed records with prices and sizes already
converted to fixed-point integers. No I/O, no database access.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

from research.marketdata.units import SCALES, Grid, from_fixed, on_grid

logger = logging.getLogger(__name__)

ASSET_CTX_CHANNEL = "activeAssetCtx"
DATA_CHANNELS = ("bbo", "trades", ASSET_CTX_CHANNEL)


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


@dataclass(slots=True, frozen=True)
class AssetCtxRecord:
    """One ``activeAssetCtx`` update: oracle/mark/mid/impact prices at 1e-8, open interest at SZ_SCALE,
    premium and funding at RATE_SCALE. The exchange sends no time, so the writer stamps ``local_recv_time``."""
    coin: str
    oracle_px: int
    mark_px: int
    mid_px: int | None
    impact_bid_px: int | None
    impact_ask_px: int | None
    premium: int | None
    funding: int
    open_interest: int


# The stored value columns of a ctx row (the record's fields after ``coin``): one list for the collector's row,
# the research read and the export.
CTX_VALUES = tuple(f.name for f in fields(AssetCtxRecord) if f.name != "coin")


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


def exchange_fixed(value: str, coin: str, grid: Grid | None, kind: str, field: str) -> int:
    """Any exchange-printed decimal as fixed point at ``SCALES[kind]``, the one rule for all of them: checked
    against the coin's grid (``grid=None``: the storage grid only); anything but an exact match is reported
    once per coin+field (and stored, see ``on_grid``)."""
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
    px = exchange_fixed(level["px"], coin, grid, "px", "px")
    sz = exchange_fixed(level["sz"], coin, grid, "sz", "sz")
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
    px = exchange_fixed(trade["px"], coin, grid, "px", "trade px")
    sz = exchange_fixed(trade["sz"], coin, grid, "sz", "trade sz")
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


def _ctx_fixed(value: str, coin: str, field: str, *, kind: str | None = None, grid: Grid | None = None,
               signed: bool = False) -> int:
    """One ``ctx`` field (``field`` a SCALES key) through ``exchange_fixed``. Oracle and impact
    prices need not sit on the tick grid, so only open interest (a sum of sizes, ``kind="sz"``) gets the coin's
    grid. Prices and open interest must not be negative; rates (``signed``) may be. ValueError for null: the stored
    column of a field that is always sent takes none (``_optional_ctx_fixed`` is for the others)."""
    if value is None:
        raise ValueError(f"{field} is null")
    fixed = exchange_fixed(value, coin, grid, kind or field, field)
    if fixed < 0 and not signed:
        raise ValueError(f"negative {field}: {value!r}")
    return fixed


def _optional_ctx_fixed(value: str | None, coin: str, field: str, *, signed: bool = False) -> int | None:
    return None if value is None else _ctx_fixed(value, coin, field, signed=signed)


def _parse_asset_ctx(data: dict[str, Any], grids: Mapping[str, Grid]) -> AssetCtxRecord:
    ctx = data["ctx"]
    coin = data["coin"]
    impact_bid, impact_ask = ctx.get("impactPxs") or (None, None)
    return AssetCtxRecord(
        coin=coin,
        oracle_px=_ctx_fixed(ctx["oraclePx"], coin, "oracle_px"),
        mark_px=_ctx_fixed(ctx["markPx"], coin, "mark_px"),
        mid_px=_optional_ctx_fixed(ctx.get("midPx"), coin, "mid_px"),
        impact_bid_px=_optional_ctx_fixed(impact_bid, coin, "impact_bid_px"),
        impact_ask_px=_optional_ctx_fixed(impact_ask, coin, "impact_ask_px"),
        premium=_optional_ctx_fixed(ctx.get("premium"), coin, "premium", signed=True),
        funding=_ctx_fixed(ctx["funding"], coin, "funding", signed=True),
        open_interest=_ctx_fixed(ctx["openInterest"], coin, "open_interest", kind="sz", grid=grids.get(coin)),
    )


def parse_book_top(msg: dict[str, Any], grids: Mapping[str, Grid]) -> BboRecord:
    """Top of book of an ``l2Book`` message as a BboRecord (an empty side -> all None). Used to
    seed the BBO on (re)subscribe, because the ``bbo`` channel only sends on a change and sends
    nothing on subscribe."""
    data = msg["data"]
    bids, asks = data["levels"]
    return _bbo_record(data, bids[0] if bids else None, asks[0] if asks else None, grids)


def parse_message(msg: dict[str, Any], grids: Mapping[str, Grid]) -> list[BboRecord | TradeRecord | AssetCtxRecord]:
    """Parse one decoded websocket message into records; ``grids`` maps coin -> its price/size grid
    (a coin missing from it is checked against the 1e-8 storage grid only).

    bbo -> one BboRecord; trades -> one TradeRecord per element; activeAssetCtx -> one AssetCtxRecord
    (premium, midPx and impactPxs may be null or absent; open interest follows the size float-noise rule); error ->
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
    if channel == ASSET_CTX_CHANNEL:
        return [_parse_asset_ctx(msg["data"], grids)]
    if channel == "error":
        raise HyperliquidWsError(str(msg.get("data")))
    return []
