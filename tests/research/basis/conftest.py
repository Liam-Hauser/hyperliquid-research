import random

import pytest

H = 3_600_000


@pytest.fixture
def build_rows():
    """Synthetic hourly candles for two legs with a planted gap.

    gap_fn(close_time_ms) -> the gap in bps (A minus B) observed by the bar that closes then.
    A = M*(1 + g/2e4), B*b_scale... both legs move with a common random-walk factor M so return
    correlation is high (needed by scale detection). With b_div=10, leg B is quoted at 1/10 of A's level.
    """
    def _build(start_ms, end_ms, gap_fn, volume=1000.0, base=100.0, b_div=1.0, seed=1, vol=0.002):
        rng = random.Random(seed)
        m = 1.0
        rows_a, rows_b = [], []
        t = start_ms
        while t < end_ms:
            m *= 1 + rng.gauss(0, vol)
            g = gap_fn(t + H)
            a = base * m * (1 + g / 2e4)
            b = base * m * (1 - g / 2e4) / b_div
            rows_a.append({"server_time": t, "open": a, "high": a, "low": a, "close": a, "volume": volume})
            rows_b.append({"server_time": t, "open": b, "high": b, "low": b, "close": b, "volume": volume * b_div})
            t += H
        return rows_a, rows_b
    return _build
