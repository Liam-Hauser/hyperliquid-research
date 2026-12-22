"""DiskGuard: warn early, stop cleanly before the disk fills; never raises; no real disk needed."""
import logging
from pathlib import Path

import pytest

from research.marketdata import diskguard
from research.marketdata.diskguard import DiskGuard, default_free_gb

LOGGER = "research.marketdata.diskguard"


@pytest.fixture
def guard_with(monkeypatch):
    """``guard_with(values, paths)``: a guard whose free space for each path is read from a mutable dict."""
    def make(values, paths=("a",)):
        free = dict(zip(paths, values, strict=True)) if isinstance(values, (list, tuple)) else values
        monkeypatch.setattr(diskguard, "default_free_gb", lambda p: free[str(p)])
        return DiskGuard([Path(p) for p in paths]), free
    return make


def test_ok_above_warn_logs_nothing(guard_with, caplog):
    guard, _ = guard_with([30.0])
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert guard.check() == "ok"
    assert caplog.records == []
    assert guard.lowest_gb == 30.0


def test_warn_once_per_crossing_then_info_when_back_then_error_on_stop(guard_with, caplog):
    guard, free = guard_with([30.0])
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        guard.check()
        free["a"] = 15.0
        assert guard.check() == "warn"
        free["a"] = 14.0
        assert guard.check() == "warn"
        warns = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warns) == 1 and len(caplog.records) == 1
        free["a"] = 25.0
        assert guard.check() == "ok"
        assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.INFO]
        free["a"] = 4.0
        assert guard.check() == "stop"
    assert caplog.records[-1].levelno == logging.ERROR
    assert "low disk space" in caplog.records[-1].getMessage()
    assert guard.lowest_gb == 4.0


def test_re_warns_after_recovering(guard_with, caplog):
    guard, free = guard_with([15.0])
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        guard.check()
        free["a"] = 30.0
        guard.check()
        free["a"] = 10.0
        guard.check()
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


def test_lowest_over_paths_decides_and_message_names_the_path(guard_with, caplog):
    guard, _ = guard_with([100.0, 12.0], paths=("logs", "pgdata"))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert guard.check() == "warn"
    assert guard.lowest_gb == 12.0
    assert "pgdata" in caplog.records[0].getMessage()


def test_unreadable_path_is_ignored_and_all_unreadable_is_ok(guard_with):
    guard, _ = guard_with({"a": None, "b": 3.0}, paths=("a", "b"))
    assert guard.check() == "stop"
    assert guard.lowest_gb == 3.0
    blind, _ = guard_with({"a": None, "b": None}, paths=("a", "b"))
    assert blind.check() == "ok"
    assert blind.lowest_gb is None


def test_default_free_gb(tmp_path):
    assert default_free_gb(tmp_path) > 0
    assert default_free_gb(tmp_path / "missing") is None


def test_a_configured_stop_level_moves_the_warn_level_to_four_times_it(monkeypatch):
    free = {"a": 30.0}
    monkeypatch.setattr(diskguard, "default_free_gb", lambda p: free["a"])
    guard = DiskGuard([Path("a")], stop_gb=25.0)
    assert (guard.stop_gb, guard.warn_gb) == (25.0, 100.0)
    assert guard.check() == "warn"
    free["a"] = 24.0
    assert guard.check() == "stop"
    free["a"] = 120.0
    assert guard.check() == "ok"
    default = DiskGuard([Path("a")])
    assert (default.stop_gb, default.warn_gb) == (diskguard.STOP_GB, diskguard.WARN_GB)
