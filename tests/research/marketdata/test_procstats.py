import mmap
from unittest.mock import patch

from research.marketdata import procstats


def test_rss_is_a_positive_number_of_mb():
    assert procstats.rss_mb() > 1


def test_peak_rss_keeps_a_freed_allocation():
    resident_before = procstats.rss_mb()
    block = b"\x01" * (64 * 2**20)            # written, so its pages are resident
    del block
    assert procstats.peak_rss_mb() >= resident_before + 60


def test_rss_falls_again_when_memory_is_returned():
    size = 64 * 2**20
    with mmap.mmap(-1, size) as block:        # unlike bytes, returned to the system at once when closed
        block.write(b"\x01" * size)
        held = procstats.rss_mb()
    assert procstats.rss_mb() <= held - 60


def test_cpu_meter_reports_between_readings_and_a_window_holds_the_value_back():
    wall, cpu = [0.0], [0.0]
    with patch.object(procstats.time, "monotonic", lambda: wall[0]), \
            patch.object(procstats.time, "process_time", lambda: cpu[0]):
        every_reading, windowed = procstats.CpuMeter(), procstats.CpuMeter(min_window_s=5.0)
        wall[0], cpu[0] = 2.0, 1.0
        assert every_reading.percent() == 50.0
        assert windowed.percent() is None                   # under 5 s: nothing yet
        wall[0], cpu[0] = 10.0, 2.0
        assert windowed.percent() == 20.0                   # 2 CPU s over the 10 s since the start
        wall[0], cpu[0] = 12.0, 2.5
        assert windowed.percent() == 20.0                   # still inside the next window: unchanged
        assert every_reading.percent() == 15.0              # 1.5 CPU s over the 10 s since its last reading
