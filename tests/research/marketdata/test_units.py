from decimal import Decimal

import numpy as np
import pyarrow as pa
import pytest

from research.marketdata.schema import AssetCtx, Bbo, Trade
from research.marketdata.units import (
    PX_SCALE,
    RATE_SCALE,
    SCALES,
    SZ_SCALE,
    Grid,
    from_fixed,
    on_grid,
    to_fixed,
    to_float_array,
)


def test_to_fixed_exact():
    assert to_fixed("73748.0") == 7_374_800_000_000
    assert to_fixed("0.000001") == 100
    assert to_fixed("11.85114") == 1_185_114_000
    assert to_fixed("1e-8") == 1


@pytest.mark.parametrize("value, expected", [
    ("5.", 5 * 10**8), (".5", 5 * 10**7), ("00012.50", 1_250_000_000), ("0", 0), ("12345678901.12345678", 1_234_567_890_112_345_678),
    ("1e-5", 1_000), ("+7", 7 * 10**8), (7, 7 * 10**8),
])
def test_to_fixed_plain_and_unusual_forms_agree(value, expected):
    assert to_fixed(value) == expected


def test_to_fixed_rate_scale_exact():
    assert to_fixed("0.0000031476", RATE_SCALE) == 3_147_600
    assert to_fixed("-0.0006381895", RATE_SCALE) == -638_189_500
    with pytest.raises(ValueError):
        to_fixed("0.0000000000001", RATE_SCALE)     # 13 decimals


def test_to_fixed_rejects_unrepresentable():
    with pytest.raises(ValueError):
        to_fixed("0.000000001")


def test_from_fixed():
    assert from_fixed(7_374_800_000_000) == 73748.0
    assert from_fixed(None) is None


def test_to_fixed_rejects_non_finite_and_out_of_range():
    for bad in ("nan", "sNaN", "Infinity", "1e400", "abc", "100000000000", "1.123456789", "²", "-1.5x"):
        with pytest.raises(ValueError):
            to_fixed(bad)


def test_nothing_beyond_int64_is_converted_on_any_path():
    top = "92233720368.54775807"                     # 2**63 - 1 at 1e-8
    assert to_fixed(top) == 2**63 - 1 and on_grid(top, PX_SCALE, None, "px") == (2**63 - 1, "exact")
    for bad in ("92233720368.54775808", "99999999999.5", "-99999999999.5", "1e400", "-1e400", "9.3e18"):
        with pytest.raises(ValueError):
            to_fixed(bad)
        for grid in (None, Grid(2, False)):          # the fast and the slow path of on_grid
            with pytest.raises(ValueError):
                on_grid(bad, PX_SCALE, grid, "px")
    with pytest.raises(ValueError):
        on_grid("92233720368.547758079", PX_SCALE, None, "px")     # off the storage grid and beyond int64


SZ1 = Grid(sz_decimals=1, spot=False)


@pytest.mark.parametrize("value, grid, expected", [
    # float noise printed by the exchange snaps to the coin's own size grid (W, szDecimals 1)
    ("1300673.6000000001", SZ1, "1300673.6"),
    ("2235985.8999999999", SZ1, "2235985.9"),
    ("1289066.8999999999", SZ1, "1289066.9"),
    ("1234567890.1000001", SZ1, "1234567890.1"),     # representable at 1e-8, still noise on this grid
    ("0.30000000000000004", Grid(2, False), "0.3"),
])
def test_size_float_noise_snaps_to_the_grid(value, grid, expected):
    assert on_grid(value, SZ_SCALE, grid, "sz") == (to_fixed(expected, SZ_SCALE), "snapped")


def test_size_off_the_grid_is_kept_and_flagged_and_a_real_ninth_decimal_is_rejected():
    assert on_grid("12.34", SZ_SCALE, SZ1, "sz") == (to_fixed("12.34", SZ_SCALE), "off_grid")
    assert on_grid("12.3", SZ_SCALE, SZ1, "sz") == (to_fixed("12.3", SZ_SCALE), "exact")
    assert on_grid("0", SZ_SCALE, SZ1, "sz") == (0, "exact")
    for bad in ("0.123456789", "1.000000004"):
        with pytest.raises(ValueError):
            on_grid(bad, SZ_SCALE, SZ1, "sz")


@pytest.mark.parametrize("value, grid, verdict", [
    ("67123", Grid(0, False), "exact"),
    ("67123.0", Grid(0, False), "exact"),
    ("6712.3", Grid(0, False), "exact"),               # 5 significant figures
    ("67123.5", Grid(0, False), "off_grid"),           # 6 significant figures and not an integer
    ("0.0012345", Grid(0, False), "off_grid"),         # 7 decimals, perp maxdec is 6
    ("0.001234", Grid(0, False), "exact"),
    ("0.000123", Grid(2, True), "exact"),              # spot maxdec is 8 - 2
    ("0.0001234", Grid(2, False), "off_grid"),         # perp maxdec is 6 - 2 = 4
    ("0", Grid(0, False), "exact"),
])
def test_price_grid_verdicts(value, grid, verdict):
    assert on_grid(value, PX_SCALE, grid, "px") == (to_fixed(value, PX_SCALE), verdict)


def test_price_float_noise_snaps_across_a_power_of_ten():
    assert on_grid("99999.999999999999", PX_SCALE, Grid(0, False), "px") == (100_000 * PX_SCALE, "snapped")
    assert on_grid("10.000000000000002", PX_SCALE, Grid(0, False), "px") == (10 * PX_SCALE, "snapped")
    assert on_grid("0.30000000000000004", PX_SCALE, Grid(0, False), "px") == (30_000_000, "snapped")


def test_no_grid_is_the_storage_grid():
    assert on_grid("12.34", SZ_SCALE, None, "sz") == (to_fixed("12.34", SZ_SCALE), "exact")
    assert on_grid("1289066.8999999999", SZ_SCALE, None, "sz") == (to_fixed("1289066.9", SZ_SCALE), "snapped")
    with pytest.raises(ValueError):
        on_grid("0.123456789", SZ_SCALE, None, "sz")


@pytest.mark.parametrize("value", ["-0.000000000000000003469446951953614", "0.000000000000000003469446951953614"])
def test_float_noise_residue_around_zero_snaps_to_zero(value):
    """The tolerance is relative to max(|value|, 1), so a residue near zero is not judged against itself."""
    assert on_grid(value, RATE_SCALE, None, "funding") == (0, "snapped")
    assert on_grid(value, PX_SCALE, None, "px") == (0, "snapped")


@pytest.mark.parametrize("value, scale", [("0.0000031476005", RATE_SCALE), ("1.000000015", PX_SCALE),
                                          ("1.000000015", SZ_SCALE), ("0.000000005", PX_SCALE)])
def test_a_real_digit_beyond_the_scale_still_raises_near_zero_too(value, scale):
    with pytest.raises(ValueError):
        on_grid(value, scale, None, "px")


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
    fixed = {c.name for table in (Bbo, Trade, AssetCtx) for c in table.__table__.columns
             if c.type.__class__.__name__ == "BigInteger"
             and c.name.endswith(("_px", "_sz", "px", "sz", "_at_recv"))}
    assert fixed and fixed <= set(SCALES)
    assert all(SCALES[name] == (SZ_SCALE if name.endswith("sz") else PX_SCALE) for name in fixed)


def test_open_interest_and_rate_columns_have_their_own_scales():
    assert SCALES["open_interest"] == SZ_SCALE
    assert SCALES["premium"] == SCALES["funding"] == SCALES["funding_rate"] == RATE_SCALE
