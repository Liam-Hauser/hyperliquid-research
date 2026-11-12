"""Volume-ladder coin selection: discovery over native + HIP-3 and log-spaced picking. No network."""
import math

import pytest

from research.marketdata.universe import (
    UNIVERSES, CoinVolume, list_perp_volumes, select_volume_ladder,
)


class FakeClient:
    """Native: BTC, ETH, a delisted coin, a zero-volume coin. Builder dexes xyz and para."""

    def __init__(self):
        self.calls = []

    def meta_and_asset_ctxs(self, dex=None):
        self.calls.append(dex)
        if dex is None:
            return [{"universe": [{"name": "BTC"}, {"name": "ETH"}, {"name": "OLD", "isDelisted": True},
                                  {"name": "DEAD"}]},
                    [{"dayNtlVlm": "2e9"}, {"dayNtlVlm": "6e8"}, {"dayNtlVlm": "5"}, {"dayNtlVlm": "0.0"}]]
        if dex == "xyz":
            return [{"universe": [{"name": "xyz:NVDA"}]}, [{"dayNtlVlm": "1e9", "markPx": "1"}]]
        return [{"universe": [{"name": "para:CRWD"}]}, [{"dayNtlVlm": "660", "markPx": "1"}]]

    def perp_dexs(self):
        return [None, {"name": "xyz"}, {"name": "para"}]


def _names(coins):
    return [c.name for c in coins]


def test_list_volumes_native_and_hip3_skips_delisted_and_zero():
    coins = list_perp_volumes(FakeClient())
    assert sorted(_names(coins)) == ["BTC", "ETH", "para:CRWD", "xyz:NVDA"]
    by = {c.name: c for c in coins}
    assert by["BTC"] == CoinVolume("BTC", "native", 2e9)
    assert by["xyz:NVDA"].universe == "hip3"


def test_list_volumes_native_only_never_touches_builder_dexes():
    client = FakeClient()
    coins = list_perp_volumes(client, universes=("native",))
    assert sorted(_names(coins)) == ["BTC", "ETH"]
    assert client.calls == [None]


def test_list_volumes_hip3_only():
    assert sorted(_names(list_perp_volumes(FakeClient(), universes=("hip3",)))) == ["para:CRWD", "xyz:NVDA"]


def test_list_volumes_rejects_unknown_universe():
    with pytest.raises(ValueError, match="hip4"):
        list_perp_volumes(FakeClient(), universes=("hip4",))
    assert UNIVERSES == ("native", "hip3")


def _ladder(volumes):
    return [CoinVolume(f"C{i}", "native", v) for i, v in enumerate(volumes)]


def test_ladder_keeps_both_endpoints_and_orders_high_to_low():
    coins = _ladder([10.0 ** k for k in range(1, 10)])        # 10 .. 1e9, evenly spaced in log
    picked = select_volume_ladder(coins, 5)
    assert [c.day_ntl_vlm for c in picked] == [1e9, 1e7, 1e5, 1e3, 1e1]


def test_ladder_picks_nearest_in_log_not_linear():
    # targets for n=3 over [1, 1e6]: 1e6, 1e3, 1. 2e3 is nearer 1e3 in log than 1e5 is; linear would pick 1e5.
    picked = select_volume_ladder(_ladder([1.0, 2e3, 1e5, 1e6]), 3)
    assert [c.day_ntl_vlm for c in picked] == [1e6, 2e3, 1.0]


def test_ladder_never_repeats_when_targets_crowd_one_coin():
    # 4 coins with three of them clustered: every coin must be used exactly once.
    picked = select_volume_ladder(_ladder([1.0, 1e6, 1.1e6, 1.2e6]), 4)
    assert sorted(c.day_ntl_vlm for c in picked) == [1.0, 1e6, 1.1e6, 1.2e6]
    assert len({c.name for c in picked}) == 4


def test_ladder_spacing_is_close_to_even_on_dense_data():
    coins = _ladder([1.07 ** k for k in range(300)])          # dense log grid
    picked = select_volume_ladder(coins, 6)
    logs = [math.log(c.day_ntl_vlm) for c in picked]
    gaps = [a - b for a, b in zip(logs, logs[1:])]
    assert max(gaps) - min(gaps) < 2 * math.log(1.07)


def test_ladder_n_at_least_pool_returns_all_sorted():
    coins = _ladder([5.0, 50.0, 500.0])
    assert [c.day_ntl_vlm for c in select_volume_ladder(coins, 3)] == [500.0, 50.0, 5.0]
    assert [c.day_ntl_vlm for c in select_volume_ladder(coins, 10)] == [500.0, 50.0, 5.0]


def test_ladder_min_and_max_volume_filter_before_spacing():
    coins = _ladder([1e2, 1e3, 1e4, 1e5, 1e6, 1e7])
    picked = select_volume_ladder(coins, 3, min_volume_usd=1e3, max_volume_usd=1e5)
    assert [c.day_ntl_vlm for c in picked] == [1e5, 1e4, 1e3]


def test_ladder_exclude_drops_names():
    coins = [CoinVolume("BTC", "native", 2e9), CoinVolume("ETH", "native", 6e8), CoinVolume("X", "native", 1e3)]
    assert _names(select_volume_ladder(coins, 2, exclude={"BTC"})) == ["ETH", "X"]


def test_ladder_ties_are_deterministic():
    coins = [CoinVolume("B", "native", 1e3), CoinVolume("A", "native", 1e3), CoinVolume("Z", "native", 1e6)]
    assert _names(select_volume_ladder(coins, 2)) == ["Z", "A"]
    assert _names(select_volume_ladder(list(reversed(coins)), 2)) == ["Z", "A"]


@pytest.mark.parametrize("n", [0, 1, -3])
def test_ladder_rejects_n_below_two(n):
    with pytest.raises(ValueError, match="at least 2"):
        select_volume_ladder(_ladder([1.0, 10.0]), n)


def test_ladder_too_few_after_filters_raises():
    with pytest.raises(ValueError, match="only 1"):
        select_volume_ladder(_ladder([1.0, 1e9]), 2, max_volume_usd=10.0)


@pytest.mark.parametrize("kw", [{"min_volume_usd": -1.0}, {"max_volume_usd": float("nan")},
                                {"min_volume_usd": 10.0, "max_volume_usd": 1.0}])
def test_ladder_rejects_bad_bounds(kw):
    with pytest.raises(ValueError):
        select_volume_ladder(_ladder([1.0, 10.0]), 2, **kw)
