"""The perp <-> Hyperliquid spot pairs the arbitrage backtester can trade, checked against the live spotMeta.

Spot pairs are wire names "@<index>" quoted in USDC; Unit-wrapped bases (UBTC, ...) are the spot leg of the
native perp of the same coin. HYPE is native on spot (not wrapped).
"""
from collections.abc import Sequence
from dataclasses import dataclass

import pandas as pd

QUOTE_TOKEN = "USDC"


@dataclass(frozen=True)
class SpotPair:
    coin: str          # the perp's coin name
    pair: str          # spot wire name "@<index>"
    base_token: str
    wrapped: bool


SPOT_PAIRS: dict[str, SpotPair] = {p.coin: p for p in (
    SpotPair("BTC", "@142", "UBTC", True),
    SpotPair("ETH", "@151", "UETH", True),
    SpotPair("SOL", "@156", "USOL", True),
    SpotPair("HYPE", "@107", "HYPE", False),
    SpotPair("ZEC", "@272", "UZEC", True),
    SpotPair("XMR", "@1193", "HXMR", True),
    SpotPair("NEAR", "@496", "ONEAR", True),
    SpotPair("PUMP", "@188", "UPUMP", True),
    SpotPair("XPL", "@210", "UXPL", True),
)}
DEFAULT_COINS = ("BTC", "ETH", "SOL", "HYPE", "ZEC")
THIN_COINS = ("XMR", "NEAR", "PUMP", "XPL")


def spot_pair_of(coin: str) -> SpotPair:
    try:
        return SPOT_PAIRS[coin]
    except KeyError:
        raise ValueError(f"no Hyperliquid spot pair known for {coin!r}; known: {', '.join(SPOT_PAIRS)}") from None


def validate_spot_pairs(spot_meta: dict, coins: Sequence[str]) -> None:
    """Raise ValueError naming the coin whose table row disagrees with spotMeta: pair missing, base token not
    the expected name, or quote not USDC (the table is curated by hand and token indices can be re-listed)."""
    token_name = {token["index"]: token["name"] for token in spot_meta["tokens"]}
    universe = {entry["name"]: entry for entry in spot_meta["universe"]}
    for coin in coins:
        row = spot_pair_of(coin)
        entry = universe.get(row.pair)
        if entry is None:
            raise ValueError(f"{coin}: spot pair {row.pair} is not in spotMeta")
        base, quote = (token_name.get(index) for index in entry["tokens"])
        if (base, quote) != (row.base_token, QUOTE_TOKEN):
            raise ValueError(f"{coin}: spot pair {row.pair} is {base}/{quote} in spotMeta, "
                             f"expected {row.base_token}/{QUOTE_TOKEN}")


def spot_basis_snapshot(client, coins: Sequence[str]) -> pd.DataFrame:
    """Now: spot mid vs perp oracle price per coin. Columns: coin, pair, base_token, wrapped, spot_mid, oracle_px,
    basis_bp = (spot_mid / oracle_px - 1) * 1e4. Read-only; floats (a display snapshot, nothing is stored)."""
    spot_meta, spot_ctxs = client.spot_meta_and_asset_ctxs()
    validate_spot_pairs(spot_meta, coins)
    spot_ctx = {ctx["coin"]: ctx for ctx in spot_ctxs}
    perp_meta, perp_ctxs = client.meta_and_asset_ctxs()
    perp_ctx = {asset["name"]: ctx for asset, ctx in zip(perp_meta["universe"], perp_ctxs)}
    rows = []
    for coin in coins:
        row = spot_pair_of(coin)
        ctx = spot_ctx[row.pair]
        spot_mid = float(ctx.get("midPx") or ctx["markPx"])
        oracle_px = float(perp_ctx[coin]["oraclePx"])
        rows.append({"coin": coin, "pair": row.pair, "base_token": row.base_token, "wrapped": row.wrapped,
                     "spot_mid": spot_mid, "oracle_px": oracle_px, "basis_bp": (spot_mid / oracle_px - 1) * 1e4})
    return pd.DataFrame(rows)
