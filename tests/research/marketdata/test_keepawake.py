import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, call

from research.marketdata import keepawake


def patch_windows(monkeypatch, state):
    monkeypatch.setattr(keepawake.sys, "platform", "win32")
    monkeypatch.setattr(keepawake, "ctypes", SimpleNamespace(windll=SimpleNamespace(
        kernel32=SimpleNamespace(SetThreadExecutionState=state))))


def test_keep_awake_sets_and_clears_execution_state(monkeypatch):
    state = MagicMock(return_value=0x80000000)
    patch_windows(monkeypatch, state)
    with keepawake.keep_awake():
        assert state.call_args_list == [call(0x80000001)]        # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    assert state.call_args_list == [call(0x80000001), call(0x80000000)]   # ES_CONTINUOUS alone: the request is dropped


def test_a_failing_call_logs_one_warning_and_the_body_still_runs(monkeypatch, caplog):
    state = MagicMock(side_effect=OSError("no kernel32"))
    patch_windows(monkeypatch, state)
    ran = []
    with caplog.at_level(logging.WARNING, logger="research.marketdata.keepawake"):
        with keepawake.keep_awake():
            ran.append(True)
    assert ran == [True]
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    assert state.call_count == 1                              # nothing was set, so nothing is cleared


def test_a_zero_return_is_a_failure_too(monkeypatch, caplog):
    state = MagicMock(return_value=0)                         # the API reports failure by returning 0
    patch_windows(monkeypatch, state)
    ran = []
    with caplog.at_level(logging.WARNING, logger="research.marketdata.keepawake"):
        with keepawake.keep_awake():
            ran.append(True)
    assert ran == [True]
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    assert state.call_count == 1


def test_it_does_nothing_off_windows(monkeypatch):
    state = MagicMock()
    patch_windows(monkeypatch, state)
    monkeypatch.setattr(keepawake.sys, "platform", "linux")
    with keepawake.keep_awake():
        pass
    state.assert_not_called()
