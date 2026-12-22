"""The perp <-> Hyperliquid spot pairs the arbitrage backtester can trade, checked against the live spotMeta.

Spot pairs are wire names "@<index>" quoted in USDC; Unit-wrapped bases (UBTC, ...) are the spot leg of the
native perp of the same coin. HYPE is native on spot (not wrapped).
"""
import argparse
from collections.abc import Sequence
from dataclasses import dataclass

import pandas as pd

from research.data.candle_fetch import INTERVAL_MS, fetch_candles_chunked
from research.data.hl_market_client import default_client
from research.timeutil import now_ms, parse_time

QUOTE_TOKEN = "USDC"
WRAPPER_PREFIXES = ("U", "H", "O", "X")
K_SCALE = 1000                     # a `k` perp (kPEPE) quotes 1000 units of the token
MAX_MID_DEVIATION = 0.01
SPOT_HISTORY_START = "2023-01-01"  # daily spot candles are requested from here to find a pair's first bar
DISCOVERY_COLUMNS = ["coin", "pair", "base_token", "quote", "match", "scale", "perp_mid", "spot_mid", "deviation_bp",
                     "within_band", "perp_volume_usd_24h", "spot_volume_usd_24h", "first_spot_bar", "spot_age_days", "in_curated"]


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
    """Raise ValueError naming the coin and pair whose table row disagrees with spotMeta: pair missing, a token
    index missing from spotMeta tokens, base/quote not the expected names (quote USDC), or the base related to the
    perp name otherwise than the table's `wrapped` flag says (the table is curated by hand and token indices can be
    re-listed)."""
    token_name = {token["index"]: token["name"] for token in spot_meta["tokens"]}
    universe = {entry["name"]: entry for entry in spot_meta["universe"]}
    for coin in coins:
        row = spot_pair_of(coin)
        entry = universe.get(row.pair)
        if entry is None:
            raise ValueError(f"{coin}: spot pair {row.pair} is not in spotMeta")
        missing = [index for index in entry["tokens"] if index not in token_name]
        if missing:
            raise ValueError(f"{coin}: spot pair {row.pair} lists token index {missing[0]}, which is not in "
                             "spotMeta tokens")
        base, quote = (token_name[index] for index in entry["tokens"])
        if (base, quote) != (row.base_token, QUOTE_TOKEN):
            raise ValueError(f"{coin}: spot pair {row.pair} is {base}/{quote} in spotMeta, "
                             f"expected {row.base_token}/{QUOTE_TOKEN}")
        matched = _match_base_token(coin, base)
        if matched is None or matched[0] != ("wrapper" if row.wrapped else "exact"):
            how = "an unrelated" if matched is None else f"a {matched[0]}"
            raise ValueError(f"{coin}: spot pair {row.pair} base {base} is {how} match for {coin}, but the table "
                             f"says wrapped={row.wrapped}")


def spot_basis_snapshot(client, coins: Sequence[str]) -> pd.DataFrame:
    """Now: spot mid vs perp oracle price per coin. Columns: coin, pair, base_token, wrapped, spot_mid, oracle_px,
    basis_bp = (spot_mid / oracle_px - 1) * 1e4. Read-only; floats (a display snapshot, nothing is stored). A pair
    without a spot context has NaN spot_mid and basis_bp."""
    spot_meta, spot_ctxs = client.spot_meta_and_asset_ctxs()
    validate_spot_pairs(spot_meta, coins)
    spot_ctx = {ctx["coin"]: ctx for ctx in spot_ctxs}
    perp_meta, perp_ctxs = client.meta_and_asset_ctxs()
    perp_ctx = {asset["name"]: ctx for asset, ctx in zip(perp_meta["universe"], perp_ctxs, strict=True)}
    rows = []
    for coin in coins:
        row = spot_pair_of(coin)
        ctx = spot_ctx.get(row.pair)
        spot_mid = _mid_px(ctx) if ctx else float("nan")
        oracle_px = float(perp_ctx[coin]["oraclePx"])
        rows.append({"coin": coin, "pair": row.pair, "base_token": row.base_token, "wrapped": row.wrapped,
                     "spot_mid": spot_mid, "oracle_px": oracle_px, "basis_bp": (spot_mid / oracle_px - 1) * 1e4})
    return pd.DataFrame(rows)


def _match_base_token(perp_name: str, base_token: str) -> tuple[str, int] | None:
    """How a spot base token relates to a perp name: (match, scale) or None."""
    if base_token == perp_name:
        return "exact", 1
    if base_token[:1] in WRAPPER_PREFIXES and base_token[1:] == perp_name:
        return "wrapper", 1
    if perp_name.startswith("k") and len(perp_name) > 1:
        unit = perp_name[1:]
        if base_token == unit or (base_token[:1] in WRAPPER_PREFIXES and base_token[1:] == unit):
            return "k", K_SCALE
    return None


def _mid_px(ctx: dict) -> float:
    """midPx, else markPx, of a perp or spot asset context; NaN when neither is a positive price."""
    px = float(ctx.get("midPx") or ctx.get("markPx") or 0)
    return px if px > 0 else float("nan")


def discover_pairs(client) -> pd.DataFrame:
    """Every live native perp x every Hyperliquid spot pair whose base token matches its name and whose spot mid is
    within MAX_MID_DEVIATION of the perp mid (`within_band`), plus every curated pair whatever its mid (never hidden:
    a missing spot context gives NaN mids and within_band False). DISCOVERY_COLUMNS; sorted by spot 24 h volume,
    descending. `quote` is the spot pair's quote token: USDC pairs trade like the curated ones, others (USDT0, USDE,
    ...) need a conversion the backtester does not do. Read-only; promoting a candidate is an edit to SPOT_PAIRS."""
    spot_meta, spot_ctxs = client.spot_meta_and_asset_ctxs()
    spot_ctx = {ctx["coin"]: ctx for ctx in spot_ctxs}      # never index-aligned with the spot universe
    token_name = {token["index"]: token["name"] for token in spot_meta["tokens"]}
    perp_meta, perp_ctxs = client.meta_and_asset_ctxs()
    now = now_ms()
    rows = []
    for asset, perp in zip(perp_meta["universe"], perp_ctxs, strict=True):
        coin = asset["name"]
        perp_mid = float("nan") if asset.get("isDelisted") else _mid_px(perp)
        for entry in spot_meta["universe"]:
            base_token, quote = (token_name[index] for index in entry["tokens"])
            curated = coin in SPOT_PAIRS and SPOT_PAIRS[coin].pair == entry["name"]
            matched = _match_base_token(coin, base_token)
            if matched is None and not curated:
                continue
            match, scale = matched or ("unmatched", 1)
            ctx = spot_ctx.get(entry["name"])
            spot_mid = _mid_px(ctx) if ctx else float("nan")
            ratio = scale * spot_mid / perp_mid
            within_band = abs(ratio - 1) <= MAX_MID_DEVIATION      # False for NaN
            if not (within_band or curated):
                continue
            bars = fetch_candles_chunked(client, "", entry["name"], parse_time(SPOT_HISTORY_START), now, interval="1d")
            first_bar_ms = int(bars[0]["t"]) if bars else None
            rows.append({
                "coin": coin, "pair": entry["name"], "base_token": base_token, "quote": quote,
                "match": match, "scale": scale, "perp_mid": perp_mid, "spot_mid": spot_mid,
                "deviation_bp": (ratio - 1) * 1e4, "within_band": bool(within_band),
                "perp_volume_usd_24h": float(perp.get("dayNtlVlm") or 0),
                "spot_volume_usd_24h": float(ctx.get("dayNtlVlm") or 0) if ctx else float("nan"),
                "first_spot_bar": pd.NaT if first_bar_ms is None else pd.Timestamp(first_bar_ms, unit="ms", tz="UTC"),
                "spot_age_days": float("nan") if first_bar_ms is None else (now - first_bar_ms) / INTERVAL_MS["1d"],
                "in_curated": curated})
    frame = pd.DataFrame(rows, columns=DISCOVERY_COLUMNS)
    return frame.sort_values("spot_volume_usd_24h", ascending=False, kind="stable").reset_index(drop=True)


def run_arb_pairs(args: argparse.Namespace) -> None:
    frame = discover_pairs(default_client())
    print(frame.to_string(index=False))
    if args.csv:
        frame.to_csv(args.csv, index=False)


def add_arb_pairs_parser(subparsers) -> None:
    p = subparsers.add_parser("arb-pairs", help="list every perp vs Hyperliquid spot pair candidate (read only)")
    p.add_argument("--csv", help="also write the table to this CSV file")
    p.set_defaults(func=run_arb_pairs)
