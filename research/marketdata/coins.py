"""What a coin's wire name says about it: spot pair, HIP-3 builder-dex perp or native perp."""

from __future__ import annotations


def is_spot(coin: str) -> bool:
    """Spot wire names are "@<index>" or "BASE/QUOTE" (e.g. "PURR/USDC"); perps never are."""
    return coin.startswith("@") or "/" in coin


def dex_of(coin: str) -> str:
    """The builder dex of a HIP-3 perp ("xyz:NVDA" -> "xyz"); "" for native perps and spot pairs."""
    dex, colon, _ = coin.partition(":")
    return dex if colon and not is_spot(coin) else ""


def kind_of(coin: str) -> str:
    """"spot", "hip3" or "native"."""
    return "spot" if is_spot(coin) else "hip3" if dex_of(coin) else "native"


def ticker_of(coin: str) -> str:
    """The ticker without its dex prefix ("xyz:NVDA" -> "NVDA", "BTC" -> "BTC")."""
    return coin.partition(":")[2] if dex_of(coin) else coin


def wire_coin(dex: str, ticker: str) -> str:
    """The coin name on the wire: "xyz:NVDA" for a HIP-3 perp, bare "BTC" for a native perp (dex "")."""
    return f"{dex}:{ticker}" if dex else ticker
