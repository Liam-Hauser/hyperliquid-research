import copy

import pytest

from research.perp_arb.pairs import (
    DEFAULT_COINS, SPOT_PAIRS, THIN_COINS, spot_basis_snapshot, spot_pair_of, validate_spot_pairs,
)
from arb_fakes import FakeClient

SPOT_META = {
    "tokens": [{"index": 0, "name": "USDC"}, {"index": 197, "name": "UBTC"}, {"index": 150, "name": "HYPE"}],
    "universe": [{"name": "@142", "tokens": [197, 0], "index": 142}, {"name": "@107", "tokens": [150, 0], "index": 107}],
}
SPOT_CTXS = [  # reverse universe order: keyed by ctx["coin"], never by position
    {"coin": "@107", "midPx": None, "markPx": "30.5"},
    {"coin": "@142", "midPx": "46724.5", "markPx": "46000.0"},
]
PERP_META = {"universe": [{"name": "BTC"}, {"name": "HYPE"}]}
PERP_CTXS = [{"oraclePx": "46700.0"}, {"oraclePx": "30.0"}]


def test_spot_pairs_table():
    assert len(SPOT_PAIRS) == 9
    assert [coin for coin, pair in SPOT_PAIRS.items() if not pair.wrapped] == ["HYPE"]
    assert (SPOT_PAIRS["XMR"].pair, SPOT_PAIRS["XMR"].base_token) == ("@1193", "HXMR")
    assert DEFAULT_COINS == ("BTC", "ETH", "SOL", "HYPE", "ZEC")
    assert set(DEFAULT_COINS + THIN_COINS) == set(SPOT_PAIRS)
    assert spot_pair_of("BTC").pair == "@142"
    with pytest.raises(ValueError, match="no Hyperliquid spot pair"):
        spot_pair_of("xyz:NVDA")


def test_validate_spot_pairs():
    validate_spot_pairs(SPOT_META, ["BTC", "HYPE"])
    renamed = copy.deepcopy(SPOT_META)
    renamed["tokens"][1]["name"] = "UETH"
    with pytest.raises(ValueError, match="BTC"):
        validate_spot_pairs(renamed, ["BTC"])
    with pytest.raises(ValueError, match="ETH"):
        validate_spot_pairs(SPOT_META, ["ETH"])


def test_validate_spot_pairs_rejects_a_pair_not_quoted_in_usdc():
    odd = copy.deepcopy(SPOT_META)
    odd["universe"][0]["tokens"] = [197, 150]
    with pytest.raises(ValueError, match="BTC"):
        validate_spot_pairs(odd, ["BTC"])


def test_spot_basis_snapshot_keys_ctx_by_coin():
    client = FakeClient(meta=PERP_META, spot_meta_and_ctxs=[SPOT_META, SPOT_CTXS], perp_ctxs=PERP_CTXS)
    frame = spot_basis_snapshot(client, ["BTC", "HYPE"]).set_index("coin")
    assert frame.loc["BTC", "spot_mid"] == 46724.5
    assert frame.loc["BTC", "basis_bp"] == pytest.approx(5.2462527, abs=1e-6)
    assert frame.loc["HYPE", "spot_mid"] == 30.5          # no midPx: markPx
    assert frame.loc["HYPE", "basis_bp"] == pytest.approx((30.5 / 30.0 - 1) * 1e4)
    assert list(frame.columns) == ["pair", "base_token", "wrapped", "spot_mid", "oracle_px", "basis_bp"]
