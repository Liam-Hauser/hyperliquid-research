"""Which stablecoin each perp is priced in, and the Hyperliquid spot pair that prices it in USDC.

Native perps and most HIP-3 dexes settle in USDC; some HIP-3 dexes use another stablecoin
(USDH, USDE, USDT0, ...) as collateral, so their prices are in that stablecoin. The collector
also collects each such stablecoin's spot pair against USDC (e.g. USDH/USDC, wire name "@230")
so the dashboard can show prices converted to USDC. The database keeps raw prices only.
"""

from __future__ import annotations

from dataclasses import dataclass, field

USDC = "USDC"


@dataclass(frozen=True)
class QuoteInfo:
    stable_of: dict[str, str]                 # coin -> stablecoin it is priced in
    pair_of: dict[str, str]                   # non-USDC stablecoin -> spot pair wire name vs USDC
    labels: dict[str, str] = field(default_factory=dict)   # spot wire name -> "USDH/USDC"

    @property
    def pair_coins(self) -> list[str]:
        return list(dict.fromkeys(self.pair_of.values()))

    def pair_for(self, coin: str) -> str | None:
        """The spot pair needed to convert ``coin``'s prices to USDC (None if already USDC)."""
        stable = self.stable_of.get(coin)
        return None if stable in (None, USDC) else self.pair_of.get(stable)


def _dex(coin: str) -> str:
    return coin.split(":", 1)[0] if ":" in coin else ""


def resolve_quotes(client, coins: list[str]) -> QuoteInfo:
    """Stablecoin per coin and the USDC spot pair for each non-USDC one.

    API calls: ``spotMeta`` once, native ``meta`` if a native coin is asked, one ``meta`` per
    distinct HIP-3 dex asked. Raises ValueError if a stablecoin has no spot pair against USDC."""
    spot = client.spot_meta()
    tokens = {t["index"]: t["name"] for t in spot["tokens"]}
    usdc = next((i for i, name in tokens.items() if name == USDC), None)
    if usdc is None:
        raise ValueError(f"spotMeta lists no {USDC} token")
    collateral: dict[str, str] = {}
    for dex in dict.fromkeys(_dex(c) for c in coins if not is_spot(c)):
        meta = client.meta(dex or None)
        collateral[dex] = tokens.get(meta.get("collateralToken", usdc), "?")
    stable_of = {c: collateral[_dex(c)] for c in coins if not is_spot(c)}
    by_tokens = {tuple(u["tokens"]): u["name"] for u in spot["universe"]}
    by_name = {name: i for i, name in tokens.items()}
    pair_of, labels, missing = {}, {}, []
    for stable in sorted(set(stable_of.values()) - {USDC}):
        pair = by_tokens.get((by_name.get(stable), usdc))
        if pair is None:
            missing.append(stable)
            continue
        pair_of[stable] = pair
        labels[pair] = f"{stable}/{USDC}"
    if missing:
        raise ValueError(f"no {USDC} spot pair to convert from: {', '.join(missing)}")
    return QuoteInfo(stable_of, pair_of, labels)


def is_spot(coin: str) -> bool:
    """Spot wire names are "@<index>" or "BASE/QUOTE" (e.g. "PURR/USDC"); perps never are."""
    return coin.startswith("@") or "/" in coin
