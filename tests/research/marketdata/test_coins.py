import pytest

from research.marketdata.coins import dex_of, is_spot, kind_of


def test_is_spot():
    assert is_spot("@230") and is_spot("PURR/USDC")
    assert not is_spot("BTC") and not is_spot("xyz:NVDA")


@pytest.mark.parametrize("coin, dex, kind", [
    ("xyz:NVDA", "xyz", "hip3"),
    ("BTC", "", "native"),
    ("@230", "", "spot"),
    ("PURR/USDC", "", "spot"),
])
def test_coins(coin, dex, kind):
    assert dex_of(coin) == dex
    assert kind_of(coin) == kind
