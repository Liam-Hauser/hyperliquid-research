"""Hyperliquid fee tiers as fractions of notional (0.045 % -> 0.00045), the only place with fee numbers.

Source: FEE_TABLE_SOURCE_URL, read-only fetch on FEE_TABLE_RETRIEVED (the page shows no last-updated date).
Base-rate columns of the perps and spot tables, tiers 0-6 (named vol0..vol6, by 14-day weighted volume:
vol1 > 5M, vol2 > 25M, vol3 > 100M, vol4 > 500M, vol5 > 2B, vol6 > 7B USD; spot volume counts double).
Maker-rebate tiers rebate1..3 (14-day maker share of exchange volume > 0.5 %, 1.5 %, 3.0 %: maker fee
-0.001 %, -0.002 %, -0.003 %).

Judgement calls (the page does not settle them):
* The rebate table is one number for "maker"; it is applied to both the perp and the spot maker fee.
* A rebate tier carries the vol6 taker fees: a maker share that large implies the top volume tier.
* Spot pairs quoted in USDC are taken at the table's rates (no aligned-quote or two-spot-quote adjustment).

# shortcut: staking (HYPE) discounts, referral discounts, aligned-quote adjustments and the HIP-3 growth-mode
# 90 % reduction are not modelled (base rates only), model them when a strategy trades HIP-3 perps or stakes HYPE.
"""
from dataclasses import dataclass

FEE_TABLE_SOURCE_URL = "https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees"
FEE_TABLE_RETRIEVED = "2026-12-07"


@dataclass(frozen=True)
class FeeTier:
    name: str
    perp_taker: float
    perp_maker: float
    spot_taker: float
    spot_maker: float
    note: str = ""


# (perp taker, perp maker, spot taker, spot maker, note)
_VOLUME_TIERS = (
    (0.00045, 0.00015, 0.00070, 0.00040, "volume 0"),
    (0.00040, 0.00012, 0.00060, 0.00030, "14d volume > 5M"),
    (0.00035, 0.00008, 0.00050, 0.00020, "14d volume > 25M"),
    (0.00030, 0.00004, 0.00040, 0.00010, "14d volume > 100M"),
    (0.00028, 0.0, 0.00035, 0.0, "14d volume > 500M"),
    (0.00026, 0.0, 0.00030, 0.0, "14d volume > 2B"),
    (0.00024, 0.0, 0.00025, 0.0, "14d volume > 7B"),
)
_REBATES = ((-0.00001, "14d maker share > 0.5%"), (-0.00002, "14d maker share > 1.5%"),
            (-0.00003, "14d maker share > 3.0%"))

FEE_TIERS: tuple[FeeTier, ...] = (
    *(FeeTier(f"vol{k}", *row[:4], note=row[4]) for k, row in enumerate(_VOLUME_TIERS)),
    *(FeeTier(f"rebate{k}", _VOLUME_TIERS[-1][0], maker, _VOLUME_TIERS[-1][2], maker, note=note)
      for k, (maker, note) in enumerate(_REBATES, start=1)),
)

LEG_COMBOS: dict[str, tuple[str, str]] = {   # (perp leg, spot leg)
    "taker/taker": ("taker", "taker"),
    "maker/maker": ("maker", "maker"),
    "maker-perp/taker-spot": ("maker", "taker"),
    "taker-perp/maker-spot": ("taker", "maker"),
}


def round_trip_cost(tier: FeeTier, legs: str, spot_half_spread=0.0, perp_half_spread=0.0):
    """Paper eq. 23: 2 (c_S + s_S/2) + 2 (c_F + s_F/2), in fractions of notional. The half-spread is paid on every
    fill (entry and exit, both legs), so it enters twice per leg; half-spreads may be arrays."""
    try:
        perp_leg, spot_leg = LEG_COMBOS[legs]
    except KeyError:
        raise ValueError(f"unknown legs {legs!r}; choose one of {', '.join(LEG_COMBOS)}") from None
    spot_fee = getattr(tier, f"spot_{spot_leg}")
    perp_fee = getattr(tier, f"perp_{perp_leg}")
    return 2 * (spot_fee + spot_half_spread) + 2 * (perp_fee + perp_half_spread)
