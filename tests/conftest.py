"""Suite-wide fixtures."""
import pytest


@pytest.fixture(autouse=True)
def _private_collector_lock(monkeypatch, tmp_path_factory):
    """Every test gets its own collector instance lock (HL_COLLECTOR_LOCK), never the machine-wide
    one under %PROGRAMDATA%: the suite must not contend with a real collector on this machine.
    Subprocesses started by tests inherit the variable."""
    monkeypatch.setenv("HL_COLLECTOR_LOCK", str(tmp_path_factory.mktemp("lock") / "collect.lock"))
