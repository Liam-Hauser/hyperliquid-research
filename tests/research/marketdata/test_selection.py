"""Selection file: a campaign keeps its coins across restarts; delisted coins are skipped on restart.
No network or collection: the collector, the market client and the volume listing are patched."""
import functools
import logging
from unittest.mock import patch

import pytest

from research.cli import main
from research.marketdata.assets import sync_perp_assets
from research.marketdata.selection import SelectionRow, read_selection, write_selection
from research.marketdata.universe import CoinVolume

DB_URL = "postgresql://u:p@localhost:5432/hl_general"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """Run in a temp cwd (logs/ lands there) and leave the root logger as found."""
    monkeypatch.chdir(tmp_path)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for h in list(root.handlers):
        if h not in handlers:
            root.removeHandler(h)
            h.close()
    root.setLevel(level)


def _volumes(*pairs):
    return [CoinVolume(name, "native", vlm) for name, vlm in pairs]


def test_write_then_read_roundtrips(tmp_path):
    path = tmp_path / "sel.csv"
    rows = [SelectionRow("BTC", "native", 1.5e9, "2026-11-12T10:00:00Z"),
            SelectionRow("xyz:NVDA", "hip3", 12345.5, "2026-11-12T10:00:00Z"),
            SelectionRow("ETH", "native", None, "2026-11-12T10:00:00Z")]
    write_selection(path, rows)
    assert path.read_text().splitlines()[0] == "coin,universe,day_volume_usd,selected_at_utc"
    assert read_selection(path) == rows
    assert [p.name for p in tmp_path.iterdir()] == ["sel.csv"]   # no temp file left behind


def test_write_creates_parent_and_replaces(tmp_path):
    path = tmp_path / "deep" / "sel.csv"
    write_selection(path, [SelectionRow("BTC", "native", None, "t")])
    write_selection(path, [SelectionRow("ETH", "native", None, "t")])
    assert [r.coin for r in read_selection(path)] == ["ETH"]


@pytest.mark.parametrize("content", [
    "",
    "coin,universe,day_volume_usd,selected_at_utc\n",           # header only
    "coin,universe\nBTC,native\n",                               # wrong header
    "coin,universe,day_volume_usd,selected_at_utc\nBTC,native,abc,t\n",   # bad volume
    "coin,universe,day_volume_usd,selected_at_utc\n,native,1,t\n",        # blank coin
    "coin,universe,day_volume_usd,selected_at_utc\nBTC,native,1,t\nBTC,native,1,t\n",  # duplicate
])
def test_read_rejects_empty_or_malformed(tmp_path, content):
    path = tmp_path / "bad_selection.csv"
    path.write_text(content)
    with pytest.raises(ValueError, match="bad_selection.csv"):
        read_selection(path)


def test_read_missing_file_names_it(tmp_path):
    with pytest.raises(ValueError, match="nope.csv"):
        read_selection(tmp_path / "nope.csv")


def _run_collect(argv, monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        collector_cls.return_value.run.return_value = 1
        main(argv)
    return collector_cls.call_args


def test_first_start_writes_the_selection_and_restart_reuses_it(monkeypatch, tmp_path, caplog):
    sel = tmp_path / "campaign" / "selection.csv"
    argv = ["collect", "--by-volume", "3", "--hours", "1", "--selection-file", str(sel)]
    first = _volumes(("AAA", 1e9), ("BBB", 1e6), ("CCC", 1e3))
    with patch("research.marketdata.collect_cli.list_perp_volumes", return_value=first):
        args, _ = _run_collect(argv, monkeypatch)
    assert args[0] == ["AAA", "BBB", "CCC"]
    rows = read_selection(sel)
    assert [(r.coin, r.universe, r.day_ntl_vlm) for r in rows] == [
        ("AAA", "native", 1e9), ("BBB", "native", 1e6), ("CCC", "native", 1e3)]

    changed = _volumes(("XXX", 9e9), ("YYY", 5e6), ("ZZZ", 1e4))
    with patch("research.marketdata.collect_cli.list_perp_volumes", return_value=changed) as listing, \
            caplog.at_level(logging.INFO, logger="research.marketdata.collect_cli"):
        args, _ = _run_collect(argv, monkeypatch)
    assert args[0] == ["AAA", "BBB", "CCC"]
    listing.assert_not_called()
    assert "using 3 coins from selection file" in caplog.text
    assert "ignoring --coins/--by-volume" in caplog.text


def test_selection_file_with_coins_flag_records_none_volume(monkeypatch, tmp_path):
    sel = tmp_path / "selection.csv"
    args, _ = _run_collect(["collect", "--coins", "BTC,kPEPE", "--hours", "1",
                            "--selection-file", str(sel)], monkeypatch)
    assert args[0] == ["BTC", "kPEPE"]
    rows = read_selection(sel)
    assert [(r.coin, r.universe, r.day_ntl_vlm) for r in rows] == [
        ("BTC", "native", None), ("kPEPE", "native", None)]

    # restart with a different --coins: the file wins
    args, _ = _run_collect(["collect", "--coins", "ETH", "--hours", "1",
                            "--selection-file", str(sel)], monkeypatch)
    assert args[0] == ["BTC", "kPEPE"]


def test_selection_file_marks_hip3_coins(monkeypatch, tmp_path):
    sel = tmp_path / "selection.csv"
    _run_collect(["collect", "--coins", "xyz:NVDA", "--hours", "1", "--selection-file", str(sel)],
                 monkeypatch)
    assert [(r.coin, r.universe) for r in read_selection(sel)] == [("xyz:NVDA", "hip3")]


def test_malformed_selection_file_is_fatal_and_untouched(monkeypatch, tmp_path):
    sel = tmp_path / "selection.csv"
    sel.write_text("garbage\n")
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        with pytest.raises(ValueError, match="selection.csv"):
            main(["collect", "--coins", "BTC", "--hours", "1", "--selection-file", str(sel)])
    collector_cls.assert_not_called()
    assert sel.read_text() == "garbage\n"


def test_collect_with_selection_file_skips_unavailable(monkeypatch, tmp_path):
    _, kwargs = _run_collect(["collect", "--coins", "BTC", "--hours", "1",
                              "--selection-file", str(tmp_path / "s.csv")], monkeypatch)
    sync = kwargs["asset_sync"]
    assert isinstance(sync, functools.partial)
    assert sync.func is sync_perp_assets and sync.keywords == {"skip_unavailable": True}

    _, kwargs = _run_collect(["collect", "--coins", "BTC", "--hours", "1"], monkeypatch)
    assert "asset_sync" not in kwargs


META = {
    "universe": [
        {"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
        {"name": "MATIC", "szDecimals": 1, "maxLeverage": 20, "isDelisted": True},
    ]
}


class FakeClient:
    def meta(self, dex=None):
        return META


def test_delisted_coin_in_selection_is_skipped_not_fatal(md_session, caplog):
    with caplog.at_level(logging.WARNING, logger="research.marketdata.assets"):
        ids = sync_perp_assets(md_session, FakeClient(), ["BTC", "MATIC", "NOPE"], 0,
                               skip_unavailable=True)
    assert list(ids) == ["BTC"]
    warned = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert "MATIC" in warned and "NOPE" in warned

    with pytest.raises(ValueError, match="MATIC.*NOPE|NOPE.*MATIC"):
        sync_perp_assets(md_session, FakeClient(), ["MATIC", "NOPE"], 0, skip_unavailable=True)


def test_default_still_raises_on_unavailable(md_session):
    with pytest.raises(ValueError, match="delisted coins: MATIC"):
        sync_perp_assets(md_session, FakeClient(), ["BTC", "MATIC"], 0)
