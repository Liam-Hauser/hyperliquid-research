"""Fixtures shared by the perp_arb tests."""
import tracemalloc

import pytest


@pytest.fixture
def peak_traced_bytes():
    """peak_traced_bytes(fn) -> (fn(), peak bytes allocated while it ran). Python, NumPy and pandas allocations
    all report to tracemalloc; it slows the run several-fold, so use it on small inputs only. If tracing is already
    on (the caller's), it stays on and only the peak is reset."""
    def measure(fn):
        was_tracing = tracemalloc.is_tracing()
        if was_tracing:
            tracemalloc.reset_peak()
        else:
            tracemalloc.start()
        try:
            result = fn()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            if not was_tracing:
                tracemalloc.stop()
        return result, peak
    return measure
