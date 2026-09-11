from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SimpleQuoterConfig:
    half_spread_bps: float
    quote_size: float
    inventory_skew_bps_per_unit: float
    funding_skew_weight: float = 0.0  # 0.0-1.0, the knob; 0.0 = funding-blind baseline
    funding_skew_bps_per_ann_pct: float = 0.0
    max_inventory: float = float("inf")  # hard cap: single fills are clamped, never overshoot
    fee_bps: float = 0.0  # fee per fill, caller's choice (maker or taker)
