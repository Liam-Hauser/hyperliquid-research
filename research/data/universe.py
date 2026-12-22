"""Discover which builder-dex markets exist and which are live.

Live = not delisted AND traded volume > 0 today. Hyperliquid keeps delisted
markets in `meta.universe` and OMITS the `isDelisted` key on live ones, so the
flag is read with a default of False. Delisted markets still return candle
history, which is why historical screening can include them."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MarketInfo:
    dex: str
    ticker: str
    name: str            # wire name, "dex:ticker" == assets.name
    delisted: bool
    live: bool           # not delisted and dayNtlVlm > 0 at discovery time
    day_ntl_vlm: float
    open_interest_usd: float
    mark_px: float
    sz_decimals: int


def _f(x) -> float:
    return float(x) if x not in (None, "") else 0.0


def discover_markets(client, include_delisted: bool = False) -> list[MarketInfo]:
    """One `perpDexs` call plus one `metaAndAssetCtxs` call per builder dex."""
    markets: list[MarketInfo] = []
    for entry in client.perp_dexs():
        if entry is None:          # index 0: the native dex's placeholder
            continue
        dex = entry["name"]
        meta, ctxs = client.meta_and_asset_ctxs(dex)
        for asset, ctx in zip(meta["universe"], ctxs, strict=True):
            name = asset["name"]
            if ":" not in name:
                continue
            delisted = bool(asset.get("isDelisted", False))
            vlm = _f(ctx.get("dayNtlVlm"))
            mark = _f(ctx.get("markPx"))
            live = (not delisted) and vlm > 0
            if not (live or include_delisted):
                continue
            markets.append(MarketInfo(
                dex=dex, ticker=name.split(":", 1)[1], name=name, delisted=delisted, live=live,
                day_ntl_vlm=vlm, open_interest_usd=_f(ctx.get("openInterest")) * mark, mark_px=mark,
                sz_decimals=int(asset.get("szDecimals", 0)),
            ))
    return markets
