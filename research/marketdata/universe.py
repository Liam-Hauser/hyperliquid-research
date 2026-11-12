"""Pick which perps to collect: list live native + HIP-3 perps with their 24 h notional
volume, and choose ``n`` of them spread as evenly as possible on a log-volume scale.

HIP-4 outcome markets are deliberately not a universe here: they are expiring binary
contracts priced in [0, 1], not perps."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

from research.data.universe import discover_markets

UNIVERSES = ("native", "hip3")


@dataclass(frozen=True)
class CoinVolume:
    name: str            # wire name: bare for native ("BTC"), dex-prefixed for HIP-3 ("xyz:NVDA")
    universe: str        # "native" or "hip3"
    # Rolling 24 h notional volume (metaAndAssetCtxs dayNtlVlm), in the dex's collateral token:
    # USDC for native perps; a HIP-3 dex may use another (USD-pegged) token, so cross-dex
    # comparisons are approximately, not exactly, in USD.
    day_ntl_vlm: float


def _volume(value) -> float:
    return float(value) if value not in (None, "") else 0.0


def list_perp_volumes(client, universes: Iterable[str] = UNIVERSES) -> list[CoinVolume]:
    """Live perps (not delisted, 24 h volume > 0) of the requested universes, in API order.
    One `metaAndAssetCtxs` call for native; `perpDexs` + one call per builder dex for HIP-3."""
    universes = tuple(dict.fromkeys(universes))
    unknown = [u for u in universes if u not in UNIVERSES]
    if unknown:
        raise ValueError(f"unknown universe(s): {', '.join(unknown)} (supported: {', '.join(UNIVERSES)})")
    coins: list[CoinVolume] = []
    if "native" in universes:
        meta, ctxs = client.meta_and_asset_ctxs()
        for asset, ctx in zip(meta["universe"], ctxs):
            volume = _volume(ctx.get("dayNtlVlm"))
            if not asset.get("isDelisted", False) and volume > 0:
                coins.append(CoinVolume(asset["name"], "native", volume))
    if "hip3" in universes:
        coins.extend(CoinVolume(m.name, "hip3", m.day_ntl_vlm) for m in discover_markets(client) if m.live)
    return coins


def _check_bound(name: str, value: float | None) -> None:
    if value is not None and not (math.isfinite(value) and value >= 0):
        raise ValueError(f"{name} must be a finite number >= 0, got {value}")


def select_volume_ladder(
    coins: Iterable[CoinVolume],
    n: int,
    *,
    min_volume_usd: float | None = None,
    max_volume_usd: float | None = None,
    exclude: Iterable[str] = (),
) -> list[CoinVolume]:
    """Choose ``n`` coins spanning the volume range as evenly as possible in log volume.

    After filtering (``exclude``, ``min_volume_usd`` <= volume <= ``max_volume_usd``), the
    most and least traded coins are always picked; the remaining picks are the distinct coins
    that minimise the summed squared log-distance to ``n`` evenly log-spaced targets between
    those two (an exact DP over the sorted pool, so crowded targets never reuse a coin).
    Returns highest volume first. Ties in volume break by name, so the result is deterministic.
    If the filtered pool has ``n`` or fewer coins, all of them are returned."""
    if n < 2:
        raise ValueError(f"n must be at least 2 to span a volume range, got {n}")
    _check_bound("min_volume_usd", min_volume_usd)
    _check_bound("max_volume_usd", max_volume_usd)
    if min_volume_usd is not None and max_volume_usd is not None and min_volume_usd > max_volume_usd:
        raise ValueError(f"min_volume_usd {min_volume_usd} is above max_volume_usd {max_volume_usd}")

    excluded = set(exclude)
    pool = sorted(
        (c for c in coins
         if c.name not in excluded and c.day_ntl_vlm > 0
         and (min_volume_usd is None or c.day_ntl_vlm >= min_volume_usd)
         and (max_volume_usd is None or c.day_ntl_vlm <= max_volume_usd)),
        key=lambda c: (c.day_ntl_vlm, c.name),
    )
    if len(pool) < 2:
        raise ValueError(f"only {len(pool)} coin(s) left after filters; need at least 2")
    if len(pool) <= n:
        return pool[::-1]

    x = [math.log(c.day_ntl_vlm) for c in pool]
    m = len(pool)
    step = (x[-1] - x[0]) / (n - 1)
    targets = [x[0] + j * step for j in range(n)]
    inf = math.inf
    # cost[i] = best total for targets 0..j with target j placed on coin i; back[j][i] = coin for target j-1.
    cost = [inf] * m
    cost[0] = 0.0                       # target 0 is pinned to the least traded coin
    back: list[list[int]] = [[-1] * m]
    for j in range(1, n):
        new = [inf] * m
        choice = [-1] * m
        best, best_i = inf, -1
        for i in range(1, m):
            if cost[i - 1] < best:      # prefix minimum over coins strictly below i
                best, best_i = cost[i - 1], i - 1
            if best < inf:
                new[i] = best + (x[i] - targets[j]) ** 2
                choice[i] = best_i
        cost = new
        back.append(choice)
    picked = [m - 1]                    # target n-1 is pinned to the most traded coin
    for j in range(n - 1, 0, -1):
        picked.append(back[j][picked[-1]])
    return [pool[i] for i in picked]    # built top-down: highest volume first
