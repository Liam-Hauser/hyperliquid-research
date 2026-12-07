"""Fixtures shared by the perp_arb tests."""
import tracemalloc

import pytest


@pytest.fixture
def peak_traced_bytes():
    """peak_traced_bytes(fn) -> (fn(), peak bytes allocated while it ran). Python, NumPy and pandas allocations
    all report to tracemalloc; it slows the run several-fold, so use it on small inputs only."""
    def measure(fn):
        tracemalloc.start()
        try:
            result = fn()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        return result, peak
    return measure
