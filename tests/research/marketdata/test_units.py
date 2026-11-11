import pytest

from research.marketdata.units import PX_SCALE, SZ_SCALE, from_fixed, to_fixed


def test_scales():
    assert PX_SCALE == SZ_SCALE == 10**8


def test_to_fixed_exact():
    assert to_fixed("73748.0") == 7_374_800_000_000
    assert to_fixed("0.000001") == 100
    assert to_fixed("11.85114") == 1_185_114_000
    assert to_fixed("1e-8") == 1


def test_to_fixed_rejects_unrepresentable():
    with pytest.raises(ValueError):
        to_fixed("0.000000001")


def test_from_fixed():
    assert from_fixed(7_374_800_000_000) == 73748.0
    assert from_fixed(None) is None
