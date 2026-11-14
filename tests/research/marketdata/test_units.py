from decimal import Decimal

import numpy as np
import pyarrow as pa
import pytest

from research.marketdata.schema import Bbo, Trade
from research.marketdata.units import PX_SCALE, SCALES, SZ_SCALE, from_fixed, to_fixed, to_float_array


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


def test_to_float_is_exact_above_2_53():
    out = to_float_array([2**60 + 1, None, -5, 2**63 - 1], 10**8)
    assert out.type == pa.float64()
    assert out[0].as_py() == float(Decimal(2**60 + 1) / 10**8)
    assert out[1].as_py() is None                      # a null stays null
    assert out[2].as_py() == -5e-8
    assert out[3].as_py() == float(2**63 - 1) / 1e8


def test_to_float_takes_arrays_and_converts_whole_and_fractional_parts():
    out = to_float_array(np.array([9_724_858_600_000_000, 128_906_690_000_000, 1]), SZ_SCALE)
    assert out.to_pylist() == [97248586.0, 1289066.9, 1e-8]


def test_scales_cover_every_fixed_point_column():
    fixed = {c.name for table in (Bbo, Trade) for c in table.__table__.columns
             if c.type.__class__.__name__ == "BigInteger"
             and c.name.endswith(("_px", "_sz", "px", "sz", "_at_recv"))}
    assert fixed and fixed <= set(SCALES)
    assert all(SCALES[name] == (SZ_SCALE if name.endswith("sz") else PX_SCALE) for name in fixed)
