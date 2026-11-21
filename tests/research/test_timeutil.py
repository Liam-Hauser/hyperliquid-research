from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from research.timeutil import parse_time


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
