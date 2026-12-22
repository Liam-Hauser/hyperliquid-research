"""Which stablecoin each coin is priced in, and the Hyperliquid spot pair that prices it in USDC.

Native perps and most HIP-3 dexes settle in USDC; some HIP-3 dexes use another stablecoin
(USDH, USDE, USDT0, ...) as collateral, so their prices are in that stablecoin. The collector
also collects each such stablecoin's spot pair against USDC (e.g. USDH/USDC, wire name "@230")
so prices can be converted to USDC. A few spot pairs are quoted in another stablecoin too (HYPE/USDH).
The database keeps raw prices only.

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
    spot_quote: dict[str, str] = field(default_factory=dict)      # spot pair's wire name -> the token it is quoted in

    def stable_of(self, coin: str) -> str:
        """"?" for a spot pair or a perp's dex that is not in the map."""
        if is_spot(coin):
            return USDC if coin in self.pair_of.values() else self.spot_quote.get(coin, "?")
        return self.dex_stable.get(dex_of(coin), "?")

    def label(self, pair: str) -> str:
        """"USDH/USDC" for a stablecoin pair; any other name unchanged."""
        return next((f"{stable}/{USDC}" for stable, p in self.pair_of.items() if p == pair), pair)

    def pair_for(self, coin: str) -> str | None:
        """The spot pair needed to convert ``coin``'s prices to USDC (None if already USDC, or unknown)."""
        return self.pair_of.get(self.stable_of(coin))


NO_QUOTES = StableMap({}, {})      # nothing looked up: every coin's stablecoin is "?"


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
    quote = {u["name"]: u["tokens"][1] for u in spot["universe"]}
    pair_of = {tokens[t]: pairs[(t, usdc)] for t in {*collateral.values(), *quote.values()}
               if t != usdc and t in tokens and (t, usdc) in pairs}
    return StableMap({dex: tokens.get(t, "?") for dex, t in collateral.items()}, pair_of,
                     {name: tokens.get(t, "?") for name, t in quote.items()})


def resolve_quotes(client, coins: list[str]) -> StableMap:
    """``load_stablecoins`` narrowed to what ``coins`` need. Raises ValueError if a requested coin's
    stablecoin has no spot pair against USDC."""
    stables = load_stablecoins(client)
    dex_stable = {dex_of(c): stables.stable_of(c) for c in coins if not is_spot(c)}
    spot_quote = {c: stables.stable_of(c) for c in coins if is_spot(c)}
    needed = sorted({*dex_stable.values(), *spot_quote.values()} - {USDC})
    missing = [s for s in needed if s not in stables.pair_of]
    if missing:
        raise ValueError(f"no {USDC} spot pair to convert from: {', '.join(missing)}")
    return StableMap(dex_stable, {s: stables.pair_of[s] for s in needed}, spot_quote)
