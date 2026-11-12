"""Sync Hyperliquid perp metadata into the `assets` table: resolve requested coins against
the live universes (rejecting unknown or delisted ones before any write) and upsert them,
returning coin -> assets.id.

Native perps have bare names ("BTC"), asset_type 'perpetual' and asset_index = position in
`meta`. HIP-3 builder-dex perps have dex-prefixed names ("xyz:NVDA"), asset_type 'hip3' and
asset_index = 100000 + perp_dex_index * 10000 + position in that dex's `meta` -- the
convention of the sibling market_making_hyperliquid `assets` model."""

from __future__ import annotations

import logging

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from research.marketdata.schema import Asset
from research.marketdata.stablecoins import is_spot

logger = logging.getLogger(__name__)

SPOT_INDEX_BASE = 10000
HIP3_INDEX_BASE = 100000
HIP3_DEX_STRIDE = 10000


def _resolve(client, coins: list[str]) -> dict[str, tuple[str, int, dict]]:
    """coin -> (asset_type, asset_index, universe entry) for every coin found; missing coins absent.
    Builder-dex endpoints are only called when a prefixed coin is requested."""
    found: dict[str, tuple[str, int, dict]] = {}
    spot = [c for c in coins if is_spot(c)]
    coins = [c for c in coins if not is_spot(c)]
    if spot:
        # Spot pairs (e.g. a stablecoin vs USDC): asset_index = 10000 + spotMeta universe index,
        # sz_decimals from the base token (sibling repo convention).
        meta = client.spot_meta()
        sz = {t["index"]: t["szDecimals"] for t in meta["tokens"]}
        for entry in meta["universe"]:
            found[entry["name"]] = ("spot", SPOT_INDEX_BASE + entry["index"],
                                    {"szDecimals": sz[entry["tokens"][0]], "maxLeverage": None})
    if any(":" not in c for c in coins):
        for index, entry in enumerate(client.meta()["universe"]):
            found[entry["name"]] = ("perpetual", index, entry)
    dexes = list(dict.fromkeys(c.split(":", 1)[0] for c in coins if ":" in c))
    if dexes:
        dex_index = {e["name"]: i for i, e in enumerate(client.perp_dexs()) if e is not None}
        for dex in dexes:
            if dex not in dex_index:
                continue
            base = HIP3_INDEX_BASE + dex_index[dex] * HIP3_DEX_STRIDE
            for index, entry in enumerate(client.meta(dex)["universe"]):
                found[entry["name"]] = ("hip3", base + index, entry)
    return found


class NoAvailableCoins(ValueError):
    """Every requested coin is unknown or delisted (a configuration problem, not a transient failure)."""


def find_unavailable(client, coins: list[str]) -> tuple[list[str], list[str]]:
    """(unknown, delisted) among ``coins`` against the live metadata; read-only, no database."""
    by_name = _resolve(client, coins)
    unknown = [c for c in coins if c not in by_name]
    delisted = [c for c in coins if c in by_name and by_name[c][2].get("isDelisted", False)]
    return unknown, delisted


def sync_perp_assets(session: Session, client, coins: list[str], now_ms: int,
                     skip_unavailable: bool = False) -> dict[str, int]:
    """Upsert the given native and/or HIP-3 perps by (asset_type, name). Flushes, does not commit.

    Unknown or delisted coins raise ValueError, unless ``skip_unavailable``: then they are logged at
    WARNING by name and left out of the result (a restarted campaign keeps going without them);
    it still raises if no coin is left."""
    by_name = _resolve(client, coins)

    unknown = [c for c in coins if c not in by_name]
    delisted = [c for c in coins if c in by_name and by_name[c][2].get("isDelisted", False)]
    if skip_unavailable and (unknown or delisted):
        if unknown:
            logger.warning("skipping unknown coins: %s", ", ".join(unknown))
        if delisted:
            logger.warning("skipping delisted coins: %s", ", ".join(delisted))
        dropped = {*unknown, *delisted}
        coins = [c for c in coins if c not in dropped]
        if not coins:
            raise NoAvailableCoins("no available coins left: "
                             f"unknown: {', '.join(unknown) or '-'}; delisted: {', '.join(delisted) or '-'}")
    elif unknown or delisted:
        parts = []
        if unknown:
            parts.append(f"unknown coins: {', '.join(unknown)}")
        if delisted:
            parts.append(f"delisted coins: {', '.join(delisted)}")
        raise ValueError("; ".join(parts))

    existing = {
        a.name: a
        for a in session.execute(
            select(Asset).where(tuple_(Asset.asset_type, Asset.name).in_(
                [(by_name[c][0], c) for c in coins]))
        ).scalars()
    }
    result: dict[str, int] = {}
    for coin in coins:
        kind, index, entry = by_name[coin]
        only_isolated = bool(entry.get("onlyIsolated", False))
        asset = existing.get(coin)
        if asset is None:
            asset = Asset(
                name=coin,
                asset_type=kind,
                asset_index=index,
                sz_decimals=entry["szDecimals"],
                max_leverage=entry["maxLeverage"],
                only_isolated=only_isolated,
                is_delisted=False,
                is_active=True,
                first_seen_at=now_ms,
                synced_at=now_ms,
            )
            session.add(asset)
            existing[coin] = asset
        else:
            asset.asset_index = index
            asset.sz_decimals = entry["szDecimals"]
            asset.max_leverage = entry["maxLeverage"]
            asset.only_isolated = only_isolated
            asset.synced_at = now_ms
    session.flush()
    for coin in coins:
        result[coin] = existing[coin].id
    return result
