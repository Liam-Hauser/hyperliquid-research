"""Long unattended runs: --until, the one-collector-per-machine lock and daily log files.
No database, network or websocket: the collector and market client are patched."""
import argparse
import logging
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from research.cli import main
from research.marketdata.collect_cli import DailyFileHandler, _InstanceLock, _until

DB_URL = "postgresql://u:p@localhost:5432/hl_general"
NOW = datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """Run in a temp cwd (logs/ lands there) and leave the root logger as found."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for h in list(root.handlers):
        if h not in handlers:
            root.removeHandler(h)
            h.close()
    root.setLevel(level)


@pytest.fixture
def frozen_now(monkeypatch):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr("research.marketdata.collect_cli.datetime", FrozenDatetime)
    return NOW


@pytest.fixture
def patched():
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        collector_cls.return_value.run.return_value = 5
        yield collector_cls


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M")


def test_until_parses_utc_z_and_offsets():
    assert _until("2026-11-26T12:00") == datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    assert _until("2026-11-26 12:00Z") == datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    assert _until("2026-11-26T13:00+01:00") == datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    with pytest.raises(argparse.ArgumentTypeError):
        _until("next friday")


def test_until_sets_duration_and_logs_the_utc_end(frozen_now, patched, caplog):
    caplog.set_level(logging.INFO)
    main(["collect", "--coins", "BTC", "--until", _stamp(frozen_now + timedelta(hours=2))])
    (_, kwargs) = patched.call_args
    assert kwargs["duration_s"] == pytest.approx(7200, abs=1)
    assert "until 2026-11-26 12:00 UTC" in caplog.text


def test_hours_run_does_not_log_an_until_line(frozen_now, patched, caplog):
    caplog.set_level(logging.INFO)
    main(["collect", "--coins", "BTC", "--hours", "2"])
    assert "collecting until" not in caplog.text


@pytest.mark.parametrize("delta, word", [(timedelta(hours=-1), "past"), (timedelta(days=32), "31 days")])
def test_until_past_or_too_far_is_refused(frozen_now, patched, delta, word):
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--coins", "BTC", "--until", _stamp(frozen_now + delta)])
    assert exc.value.code not in (0, None)
    assert word in str(exc.value.code)
    patched.assert_not_called()


@pytest.mark.parametrize("extra", [
    ["--hours", "1", "--until", "2099-01-01T00:00"],   # both
    [],                                                # neither
])
def test_hours_and_until_are_mutually_exclusive_and_one_is_required(patched, extra):
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--coins", "BTC", *extra])
    assert exc.value.code == 2
    patched.assert_not_called()


def test_second_collector_on_the_same_machine_refuses(tmp_path, patched):
    lock = _InstanceLock(tmp_path / "logs" / "collect.lock")
    assert lock.acquire()
    try:
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", "BTC", "--hours", "1"])
        assert "already running" in str(exc.value.code)
        patched.assert_not_called()
    finally:
        lock.release()
    main(["collect", "--coins", "BTC", "--hours", "1"])
    patched.assert_called_once()


def test_lock_is_released_when_the_holding_process_dies(tmp_path):
    path = tmp_path / "locks" / "collect.lock"
    code = ("import os, sys\n"
            "from pathlib import Path\n"
            "from research.marketdata.collect_cli import _InstanceLock\n"
            "assert _InstanceLock(Path(sys.argv[1])).acquire()\n"
            "os._exit(0)\n")
    repo_root = Path(__file__).resolve().parents[3]
    subprocess.run([sys.executable, "-c", code, str(path)], check=True, cwd=repo_root, timeout=60)
    again = _InstanceLock(path)
    assert again.acquire() is True
    again.release()


def test_daily_log_files_switch_at_utc_midnight_and_keep_30(tmp_path):
    day = ["2026-11-12"]
    handler = DailyFileHandler(tmp_path / "collect_X.log", keep_days=2, today=lambda: day[0])
    logger = logging.getLogger("test_daily_log_files")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        for d in ("2026-11-12", "2026-11-13", "2026-11-14", "2026-11-15"):
            day[0] = d
            logger.info("line of %s", d)
    finally:
        logger.removeHandler(handler)
        handler.close()

    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["collect_X.2026-11-14.log", "collect_X.2026-11-15.log", "collect_X.log"]
    assert (tmp_path / "collect_X.log").read_text().strip() == "line of 2026-11-12"
    for d in ("2026-11-14", "2026-11-15"):
        assert (tmp_path / f"collect_X.{d}.log").read_text().strip() == f"line of {d}"
