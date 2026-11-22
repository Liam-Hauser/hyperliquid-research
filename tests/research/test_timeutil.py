from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from research.timeutil import format_utc, now_ms, parse_time


@pytest.mark.parametrize("value, expected", [
    ("2026-11-13", 1794528000000),
    ("2026-11-13T08:00", 1794556800000),
    ("2026-11-13 08:00Z", 1794556800000),
    ("2026-11-13 08:00z", 1794556800000),
    ("2026-11-13T10:00+02:00", 1794556800000),
    (datetime(2026, 11, 13, 8), 1794556800000),
    (pd.Timestamp("2026-11-13 09:00", tz="Europe/Amsterdam"), 1794556800000),
    (1794556800000, 1794556800000),
    (np.int64(1794556800000), 1794556800000),
])
def test_parse_time(value, expected):
    assert parse_time(value) == expected


@pytest.mark.parametrize("value", [True, "noon"])
def test_parse_time_rejects(value):
    with pytest.raises(ValueError):
        parse_time(value)


def test_format_utc_is_the_inverse_of_parse_time_at_millisecond_resolution():
    assert format_utc(1794556800000) == "2026-11-13 08:00:00"
    assert format_utc(1794556800000, "%H:%M") == "08:00"
    assert format_utc(1794556800123, "%Y-%m-%d %H:%M:%S.%f")[:-3] == "2026-11-13 08:00:00.123"
    for ms in (0, 1, 999, 1794556800999, 1794556801001):
        assert parse_time(format_utc(ms, "%Y-%m-%dT%H:%M:%S.%f")) // 1000 == ms // 1000


def test_now_ms_is_epoch_milliseconds_from_the_wall_clock():
    import time
    before = int(time.time() * 1000)
    got = now_ms()
    assert before <= got <= int(time.time() * 1000) + 1
