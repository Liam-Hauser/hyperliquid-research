"""Fixtures shared by the perp_arb tests."""
import tracemalloc

import pyarrow as pa
import pytest


@pytest.fixture
def peak_memory_bytes():
    """peak_memory_bytes(fn) -> (fn(), peak bytes allocated while it ran): the tracemalloc peak (Python, NumPy and
    pandas report to it) plus the peak of Arrow's own allocator, which tracemalloc does not see (Parquet buffers,
    validity bitmaps; Arrow arrays wrapping NumPy data are traced as NumPy). The sum bounds the joint peak from
    above. Tracing slows the run several-fold, so use it on small inputs only. If tracing is already on (the
    caller's), it stays on and only the peak is reset. The counting pools live until the test ends: Arrow memory
    allocated through one (e.g. pandas' Arrow-backed strings in the result) is freed through it later."""
    pools = []

    def measure(fn):
        was_tracing = tracemalloc.is_tracing()
        if was_tracing:
            tracemalloc.reset_peak()
        else:
            tracemalloc.start()
        arrow_pool = pa.default_memory_pool()
        counting_pool = pa.proxy_memory_pool(arrow_pool)
        pools.append(counting_pool)
        pa.set_memory_pool(counting_pool)
        try:
            result = fn()
            peak = tracemalloc.get_traced_memory()[1] + counting_pool.max_memory()
        finally:
            pa.set_memory_pool(arrow_pool)
            if not was_tracing:
                tracemalloc.stop()
        return result, peak
    yield measure
