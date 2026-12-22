import logging
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from research.marketdata import keepawake


def patch_windows(monkeypatch, state):
    monkeypatch.setattr(keepawake.sys, "platform", "win32")
    monkeypatch.setattr(keepawake, "ctypes", SimpleNamespace(windll=SimpleNamespace(
        kernel32=SimpleNamespace(SetThreadExecutionState=state))))


def run_and_count_warnings(caplog) -> int:
    ran = []
    with caplog.at_level(logging.WARNING, logger="research.marketdata.keepawake"):
        with keepawake.keep_awake():
            ran.append(True)
    assert ran == [True]
    return len([r for r in caplog.records if r.levelno == logging.WARNING])


def test_keep_awake_sets_and_clears_execution_state(monkeypatch):
    state = MagicMock(return_value=0x80000000)
    patch_windows(monkeypatch, state)
    with keepawake.keep_awake():
        assert state.call_args_list == [call(0x80000001)]        # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    assert state.call_args_list == [call(0x80000001), call(0x80000000)]   # ES_CONTINUOUS alone: the request is dropped


@pytest.mark.parametrize("state", [MagicMock(side_effect=OSError("no kernel32")),
                                   MagicMock(return_value=0)])   # the API reports failure by returning 0
def test_a_failing_call_logs_one_warning_and_the_body_still_runs(monkeypatch, caplog, state):
    patch_windows(monkeypatch, state)
    assert run_and_count_warnings(caplog) == 1
    assert state.call_count == 1                              # nothing was set, so nothing is cleared


def test_macos_holds_caffeinate_for_the_block(monkeypatch):
    child = MagicMock()
    popen = MagicMock(return_value=child)
    monkeypatch.setattr(keepawake.sys, "platform", "darwin")
    monkeypatch.setattr(keepawake.subprocess, "Popen", popen)
    with keepawake.keep_awake():
        # -i: idle sleep; -w: ends with this process, so a crash leaves nothing behind
        assert popen.call_args.args == ([keepawake.CAFFEINATE, "-i", "-w", str(os.getpid())],)
        child.terminate.assert_not_called()
    child.terminate.assert_called_once()
    child.wait.assert_called_once()


def test_macos_without_caffeinate_warns_and_still_collects(monkeypatch, caplog):
    monkeypatch.setattr(keepawake.sys, "platform", "darwin")
    monkeypatch.setattr(keepawake, "CAFFEINATE", "/no/such/caffeinate")
    assert run_and_count_warnings(caplog) == 1


@pytest.mark.skipif(sys.platform != "darwin", reason="reads the macOS power assertions")
def test_macos_really_registers_the_sleep_request():
    def held() -> bool:
        listing = subprocess.run(["pmset", "-g", "assertions"], capture_output=True, text=True, timeout=30).stdout
        return f"asserting on behalf of Process ID {os.getpid()}" in listing

    with keepawake.keep_awake():
        for _ in range(50):
            if held():
                break
            keepawake.subprocess.run(["/bin/sleep", "0.1"])
        assert held()
    assert not held()


def test_it_does_nothing_elsewhere(monkeypatch, caplog):
    state = MagicMock()
    patch_windows(monkeypatch, state)
    monkeypatch.setattr(keepawake.sys, "platform", "linux")
    assert run_and_count_warnings(caplog) == 0
    state.assert_not_called()
