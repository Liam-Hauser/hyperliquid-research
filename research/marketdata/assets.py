"""Sync native Hyperliquid perp metadata into the `assets` table: resolve
requested coins against the live `meta` universe (rejecting unknown or
delisted ones before any write) and upsert them, returning coin -> assets.id."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from research.marketdata.schema import Asset


def sync_perp_assets(session: Session, client, coins: list[str], now_ms: int) -> dict[str, int]:
    """Upsert the given native perps by (asset_type='perpetual', name). Flushes, does not commit."""
    universe = client.meta()["universe"]
    by_name = {entry["name"]: (index, entry) for index, entry in enumerate(universe)}

    unknown = [c for c in coins if c not in by_name]
    delisted = [c for c in coins if c in by_name and by_name[c][1].get("isDelisted", False)]
    if unknown or delisted:
        parts = []
        if unknown:
            parts.append(f"unknown coins: {', '.join(unknown)}")
        if delisted:
            parts.append(f"delisted coins: {', '.join(delisted)}")
        raise ValueError("; ".join(parts))

    existing = {
        a.name: a
        for a in session.execute(
            select(Asset).where(Asset.asset_type == "perpetual", Asset.name.in_(coins))
        ).scalars()
    }
    result: dict[str, int] = {}
    for coin in coins:
        index, entry = by_name[coin]
        only_isolated = bool(entry.get("onlyIsolated", False))
        asset = existing.get(coin)
        if asset is None:
            asset = Asset(
                name=coin,
                asset_type="perpetual",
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
