import copy
from datetime import UTC, datetime

import pandas as pd
import pytest
from arb_fakes import FakeClient, candle

from research.perp_arb import pairs
from research.perp_arb.pairs import (
    DEFAULT_COINS,
    DISCOVERY_COLUMNS,
    SPOT_PAIRS,
    THIN_COINS,
    _match_base_token,
    discover_pairs,
    spot_basis_snapshot,
    spot_pair_of,
    validate_spot_pairs,
)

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


def test_curated_wrapped_flags_agree_with_the_matcher():
    for coin, row in SPOT_PAIRS.items():
        assert _match_base_token(coin, row.base_token) == ("wrapper" if row.wrapped else "exact", 1), coin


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


def test_validate_spot_pairs_names_a_pair_whose_token_is_missing():
    missing = copy.deepcopy(SPOT_META)
    missing["universe"][0]["tokens"] = [999, 0]
    with pytest.raises(ValueError, match=r"BTC: spot pair @142 lists token index 999, which is not in spotMeta tokens"):
        validate_spot_pairs(missing, ["BTC"])


def test_validate_spot_pairs_reports_a_wrapped_flag_mismatch_as_such(monkeypatch):
    # the name matches the table (UBTC/USDC); only the table's wrapped flag is wrong
    monkeypatch.setitem(pairs.SPOT_PAIRS, "BTC", pairs.SpotPair("BTC", "@142", "UBTC", False))
    with pytest.raises(ValueError, match=r"BTC: spot pair @142 base UBTC is a wrapper match .* wrapped=False"):
        validate_spot_pairs(SPOT_META, ["BTC"])


def test_spot_basis_snapshot_missing_spot_ctx_is_nan():
    client = FakeClient(meta=PERP_META, spot_meta_and_ctxs=[SPOT_META, SPOT_CTXS[:1]], perp_ctxs=PERP_CTXS)
    frame = spot_basis_snapshot(client, ["BTC", "HYPE"]).set_index("coin")
    assert pd.isna(frame.loc["BTC", "spot_mid"]) and pd.isna(frame.loc["BTC", "basis_bp"])
    assert frame.loc["HYPE", "spot_mid"] == 30.5


def test_spot_basis_snapshot_keys_ctx_by_coin():
    client = FakeClient(meta=PERP_META, spot_meta_and_ctxs=[SPOT_META, SPOT_CTXS], perp_ctxs=PERP_CTXS)
    frame = spot_basis_snapshot(client, ["BTC", "HYPE"]).set_index("coin")
    assert frame.loc["BTC", "spot_mid"] == 46724.5
    assert frame.loc["BTC", "basis_bp"] == pytest.approx(5.2462527, abs=1e-6)
    assert frame.loc["HYPE", "spot_mid"] == 30.5          # no midPx: markPx
    assert frame.loc["HYPE", "basis_bp"] == pytest.approx((30.5 / 30.0 - 1) * 1e4)
    assert list(frame.columns) == ["pair", "base_token", "wrapped", "spot_mid", "oracle_px", "basis_bp"]


NOW_MS = int(datetime(2026, 12, 6, tzinfo=UTC).timestamp() * 1000)
DAY_MS = 86_400_000
FIRST_BTC_BAR_MS = int(datetime(2024, 11, 1, tzinfo=UTC).timestamp() * 1000)

DISCOVERY_PERP_META = {"universe": [{"name": "BTC"}, {"name": "kPEPE"}, {"name": "HYPE"}, {"name": "ETH"},
                                    {"name": "OLD", "isDelisted": True}]}
DISCOVERY_PERP_CTXS = [{"midPx": px, "markPx": px, "dayNtlVlm": vlm}
                       for px, vlm in (("46700", "5e8"), ("0.0105", "1e6"), ("62.6", "2e8"), ("2000", "3e8"), ("1", "0"))]
DISCOVERY_SPOT_META = {
    "tokens": [{"index": 0, "name": "USDC"}, {"index": 197, "name": "UBTC"}, {"index": 150, "name": "HYPE"},
               {"index": 300, "name": "PEPE"}, {"index": 221, "name": "UETH"}, {"index": 400, "name": "OLD"}],
    "universe": [{"name": "@142", "tokens": [197, 0], "index": 142}, {"name": "@107", "tokens": [150, 0], "index": 107},
                 {"name": "@300", "tokens": [300, 0], "index": 300}, {"name": "@151", "tokens": [221, 0], "index": 151},
                 {"name": "@401", "tokens": [400, 0], "index": 401}],
}
DISCOVERY_SPOT_CTXS = [  # not the universe order, and one extra: keyed by ctx["coin"]
    {"coin": "@300", "midPx": "0.0000106", "markPx": "0.0000106", "dayNtlVlm": "5e4"},
    {"coin": "@151", "midPx": "2200", "markPx": "2200", "dayNtlVlm": "9e6"},
    {"coin": "@142", "midPx": "46724.5", "markPx": "46724.5", "dayNtlVlm": "1.5e7"},
    {"coin": "@401", "midPx": "1", "markPx": "1", "dayNtlVlm": "1"},
    {"coin": "@107", "midPx": None, "markPx": "62.6075", "dayNtlVlm": "4e7"},
]


def discovery_client(spot_meta=DISCOVERY_SPOT_META, spot_ctxs=DISCOVERY_SPOT_CTXS):
    return FakeClient(meta=DISCOVERY_PERP_META, perp_ctxs=DISCOVERY_PERP_CTXS,
                      spot_meta_and_ctxs=[spot_meta, spot_ctxs],
                      candles={("@142", "1d"): [candle(FIRST_BTC_BAR_MS + k * DAY_MS, 1, 1, 1, 1) for k in range(3)]})


@pytest.fixture
def discovery_now(monkeypatch):
    monkeypatch.setattr(pairs, "now_ms", lambda: NOW_MS)


def test_discover_pairs_matches_and_keys_ctx_by_coin(discovery_now):
    client = discovery_client()
    frame = discover_pairs(client).set_index("coin")
    assert list(frame.index) == ["HYPE", "BTC", "ETH", "kPEPE"]                # by spot volume; OLD delisted
    assert list(frame.reset_index().columns) == DISCOVERY_COLUMNS
    btc, hype, pepe = frame.loc["BTC"], frame.loc["HYPE"], frame.loc["kPEPE"]
    assert (btc["pair"], btc["base_token"], btc["match"], btc["scale"]) == ("@142", "UBTC", "wrapper", 1)
    assert btc["deviation_bp"] == pytest.approx(5.2462527, abs=1e-6) and btc["within_band"]
    assert btc["spot_age_days"] == 765 and btc["first_spot_bar"].value == FIRST_BTC_BAR_MS * 1_000_000
    assert btc["in_curated"] and btc["quote"] == "USDC"
    assert btc["perp_volume_usd_24h"] == 5e8 and btc["spot_volume_usd_24h"] == 1.5e7
    assert hype["match"] == "exact" and hype["spot_mid"] == 62.6075 and hype["in_curated"]
    assert hype["deviation_bp"] == pytest.approx(1.1980831, abs=1e-6)
    assert (pepe["pair"], pepe["match"], pepe["scale"], pepe["in_curated"]) == ("@300", "k", 1000, False)
    assert pepe["deviation_bp"] == pytest.approx(95.238095, abs=1e-5)
    eth = frame.loc["ETH"]                                                      # curated, 10 % off: listed, flagged
    assert eth["in_curated"] and not eth["within_band"] and eth["deviation_bp"] == pytest.approx(1000)
    assert frame["spot_age_days"].drop("BTC").isna().all() and frame["first_spot_bar"].drop("BTC").isna().all()
    assert [call[2] for call in client.calls if call[0] == "fetch_candles"] == ["@142", "@300", "@107", "@151"]


def test_discover_pairs_marks_a_non_usdc_quote(discovery_now):
    meta = copy.deepcopy(DISCOVERY_SPOT_META)
    meta["tokens"].append({"index": 360, "name": "USDT0"})
    meta["universe"][0]["tokens"] = [197, 360]
    frame = discover_pairs(discovery_client(meta)).set_index("coin")
    assert frame.loc["BTC", "quote"] == "USDT0" and frame.loc["HYPE", "quote"] == "USDC"


def test_discover_pairs_lists_every_spot_pair_of_one_perp(discovery_now):
    meta = copy.deepcopy(DISCOVERY_SPOT_META)
    meta["universe"].append({"name": "@207", "tokens": [150, 0], "index": 207})
    ctxs = [*DISCOVERY_SPOT_CTXS, {"coin": "@207", "midPx": "62.7", "markPx": "62.7", "dayNtlVlm": "1e3"}]
    frame = discover_pairs(discovery_client(meta, ctxs))
    assert list(frame.loc[frame["coin"] == "HYPE", "pair"]) == ["@107", "@207"]
    assert not frame.loc[frame["pair"] == "@207", "in_curated"].item()


def test_discover_pairs_missing_ctx_is_skipped_not_misread(discovery_now):
    ctxs = [ctx for ctx in DISCOVERY_SPOT_CTXS if ctx["coin"] != "@300"]
    frame = discover_pairs(discovery_client(spot_ctxs=ctxs))
    assert list(frame["coin"]) == ["HYPE", "BTC", "ETH"]                       # kPEPE is not curated: dropped
    assert frame.set_index("coin").loc["BTC", "deviation_bp"] == pytest.approx(5.2462527, abs=1e-6)


def test_discover_pairs_always_lists_a_curated_pair_outside_the_band(discovery_now):
    ctxs = [{**ctx, "midPx": "47914.2"} if ctx["coin"] == "@142" else ctx for ctx in DISCOVERY_SPOT_CTXS]   # +2.6 %
    frame = discover_pairs(discovery_client(spot_ctxs=ctxs)).set_index("coin")
    assert frame.loc["BTC", "deviation_bp"] == pytest.approx(260, abs=1e-6)
    assert frame.loc["BTC", "in_curated"] and not frame.loc["BTC", "within_band"]
    assert frame["within_band"].drop(["BTC", "ETH"]).all()


def test_discover_pairs_lists_a_curated_pair_without_a_spot_ctx(discovery_now):
    ctxs = [ctx for ctx in DISCOVERY_SPOT_CTXS if ctx["coin"] != "@107"]
    frame = discover_pairs(discovery_client(spot_ctxs=ctxs)).set_index("coin")
    hype = frame.loc["HYPE"]
    assert hype["in_curated"] and not hype["within_band"] and hype["pair"] == "@107"
    assert pd.isna(hype["spot_mid"]) and pd.isna(hype["deviation_bp"]) and pd.isna(hype["spot_volume_usd_24h"])
    assert list(frame.index[:2]) == ["BTC", "ETH"] and list(frame.index)[-2:] == ["kPEPE", "HYPE"]  # NaN volume sorts last
    assert frame.loc["BTC", "deviation_bp"] == pytest.approx(5.2462527, abs=1e-6)
