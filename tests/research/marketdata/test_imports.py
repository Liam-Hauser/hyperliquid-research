"""Import direction: the research reads and the viewers must not load the collector's websocket stack."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
COLLECTOR_SIDE = ("websocket", "research.marketdata.ws_client", "research.marketdata.collector")


def _loaded(module: str, *names: str) -> list[str]:
    """Which of ``names`` are in sys.modules after importing ``module`` in a fresh interpreter."""
    code = (f"import sys, {module}; "
            f"print(' '.join(n for n in {list(names)!r} if n in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120,
                         check=True)
    return out.stdout.split()


@pytest.mark.parametrize("module, forbidden", [
    ("research.marketdata.data", COLLECTOR_SIDE),
    ("research.marketdata.status_page", COLLECTOR_SIDE),
    ("research.marketdata.status_file", COLLECTOR_SIDE),
    ("research.marketdata.view", COLLECTOR_SIDE),
    ("research.marketdata.dashboard", COLLECTOR_SIDE),
])
def test_reads_and_viewers_do_not_load_the_collector_side(module, forbidden):
    assert _loaded(module, *forbidden) == []


def test_the_collector_and_the_viewers_do_not_import_pandas_for_time_parsing():
    assert _loaded("research.timeutil", "pandas") == []
