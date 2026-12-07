"""Suite-wide fixtures."""
import pytest


@pytest.fixture(autouse=True)
def _private_collector_lock(monkeypatch, tmp_path_factory):
    """Every test gets its own collector instance lock (HL_COLLECTOR_LOCK), never the machine-wide
    one under %PROGRAMDATA%: the suite must not contend with a real collector on this machine.
    Subprocesses started by tests inherit the variable."""
    monkeypatch.setenv("HL_COLLECTOR_LOCK", str(tmp_path_factory.mktemp("lock") / "collect.lock"))


def pytest_collection_modifyitems(config, items):
    """Benchmarks (marker `perf`) run only when the -m expression asks for them (`-m perf`), whatever else the
    expression says (`-m "not live"` must not start a multi-minute benchmark)."""
    expression = config.getoption("markexpr") or ""
    if "perf" in expression and "not perf" not in expression:
        return
    skip = pytest.mark.skip(reason="perf benchmark: run with -m perf")
    for item in items:
        if "perf" in item.keywords:
            item.add_marker(skip)
