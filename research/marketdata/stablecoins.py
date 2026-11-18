"""Which stablecoin each coin is priced in, and the Hyperliquid spot pair that prices it in USDC.

Native perps and most HIP-3 dexes settle in USDC; some HIP-3 dexes use another stablecoin
(USDH, USDE, USDT0, ...) as collateral, so their prices are in that stablecoin. The collector
also collects each such stablecoin's spot pair against USDC (e.g. USDH/USDC, wire name "@230")
so prices can be converted to USDC. The database keeps raw prices only.

``load_stablecoins`` is the one lookup; everything else is a view of its ``StableMap``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from research.marketdata.coins import dex_of, is_spot

USDC = "USDC"


@dataclass(frozen=True)
class StableMap:
    dex_stable: dict[str, str]     # dex ("" = native) -> stablecoin its perps are priced in ("?" if unknown token)
    pair_of: dict[str, str]        # non-USDC stablecoin -> its spot pair's wire name against USDC

    def stable_of(self, coin: str) -> str:
        """Spot pairs are priced in USDC; a perp of a dex not in the map is "?"."""
        return USDC if is_spot(coin) else self.dex_stable.get(dex_of(coin), "?")

    def label(self, pair: str) -> str:
        """"USDH/USDC" for a stablecoin pair; any other name unchanged."""
        return next((f"{stable}/{USDC}" for stable, p in self.pair_of.items() if p == pair), pair)


def load_stablecoins(client) -> StableMap:
    """API calls: ``spotMeta``, ``perpDexs`` and one ``meta`` per dex (native included)."""
    spot = client.spot_meta()
    tokens = {t["index"]: t["name"] for t in spot["tokens"]}
    usdc = next((i for i, name in tokens.items() if name == USDC), None)
    if usdc is None:
        raise ValueError(f"spotMeta lists no {USDC} token")
    dexes = ["", *(entry["name"] for entry in client.perp_dexs() if entry is not None)]
    collateral = {dex: client.meta(dex or None).get("collateralToken", usdc) for dex in dexes}
    pairs = {tuple(u["tokens"]): u["name"] for u in spot["universe"]}
    pair_of = {tokens[t]: pairs[(t, usdc)] for t in set(collateral.values())
               if t != usdc and t in tokens and (t, usdc) in pairs}
    return StableMap({dex: tokens.get(t, "?") for dex, t in collateral.items()}, pair_of)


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

    def stable(self, coin: str) -> str:
        """The stablecoin ``coin`` is priced in: "USDC" for a labelled spot pair, "-" if unknown."""
        return self.stable_of.get(coin) or (USDC if coin in self.labels else "-")

    def label(self, coin: str) -> str:
        """"USDH/USDC" for a stablecoin pair's wire name; any other name unchanged."""
        return self.labels.get(coin, coin)


NO_QUOTES = QuoteInfo({}, {})


def resolve_quotes(client, coins: list[str]) -> QuoteInfo:
    """``load_stablecoins`` narrowed to ``coins`` (spot pairs skipped). Raises ValueError if a requested
    coin's stablecoin has no spot pair against USDC."""
    stables = load_stablecoins(client)
    stable_of = {c: stables.stable_of(c) for c in coins if not is_spot(c)}
    needed = sorted(set(stable_of.values()) - {USDC})
    missing = [s for s in needed if s not in stables.pair_of]
    if missing:
        raise ValueError(f"no {USDC} spot pair to convert from: {', '.join(missing)}")
    pair_of = {s: stables.pair_of[s] for s in needed}
    return QuoteInfo(stable_of, pair_of, {p: stables.label(p) for p in pair_of.values()})
