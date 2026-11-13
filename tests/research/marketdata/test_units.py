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


def test_float_noise_from_the_exchange_snaps_to_the_grid_only_when_asked():
    import pytest

    from research.marketdata.units import SZ_SCALE, to_fixed
    # Seen live 2026-11-12 on W (szDecimals 1): the true size is 1289066.9
    assert to_fixed("1289066.8999999999", SZ_SCALE, float_noise_ok=True) == 128_906_690_000_000
    assert to_fixed("1095081.6000000001", SZ_SCALE, float_noise_ok=True) == 109_508_160_000_000
    with pytest.raises(ValueError):
        to_fixed("1289066.8999999999", SZ_SCALE)                     # strict by default
    with pytest.raises(ValueError):                                   # a real 9th decimal is not noise
        to_fixed("0.123456789", SZ_SCALE, float_noise_ok=True)
    with pytest.raises(ValueError):
        to_fixed("1.000000004", SZ_SCALE, float_noise_ok=True)
    assert to_fixed("73748.0", SZ_SCALE, float_noise_ok=True) == 7_374_800_000_000   # exact stays exact


def test_to_fixed_never_rounds_long_inputs():
    """A value whose 10^8-scaled form needs more than 28 digits must raise, not be silently rounded."""
    with pytest.raises(ValueError):
        to_fixed("1.000000000000000000000000000001")
    with pytest.raises(ValueError):
        to_fixed("12345678901234567890.123456789")
