"""Scenario tests: `collect` CLI argument edge cases and database-URL guards (no database, no network)."""

import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from research.cli import main

DB_URL = "postgresql://u:p@localhost:5432/hl_general"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """Temp cwd (so logs/ lands there) and root logger restored afterwards."""
    monkeypatch.chdir(tmp_path)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for h in list(root.handlers):
        if h not in handlers:
            root.removeHandler(h)
            h.close()
    root.setLevel(level)


def _collect(argv):
    with patch("research.marketdata.collect_cli.MarketDataCollector") as cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        cls.return_value.run.return_value = 1
        main(["collect", *argv])
    return cls.call_args


@pytest.mark.parametrize("coins, expected", [
    (" BTC , ETH ", ["BTC", "ETH"]),
    ("BTC,ETH,", ["BTC", "ETH"]),
    ("BTC,,ETH", ["BTC", "ETH"]),
    (",BTC", ["BTC"]),
    ("xyz:BIRD,kPEPE", ["xyz:BIRD", "kPEPE"]),
])
def test_coin_list_whitespace_and_empty_items(monkeypatch, coins, expected):
    """Spaces, trailing commas and empty items in --coins are ignored; names keep their case."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    args, _kw = _collect(["--coins", coins, "--hours", "1"])
    assert args[0] == expected


@pytest.mark.parametrize("coins", ["", " ", ",,", " , "])
def test_no_coins_rejected(monkeypatch, coins):
    """--coins with no actual coin is a usage error (exit 2), collector never built."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as cls:
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", coins, "--hours", "1"])
    assert exc.value.code == 2
    cls.assert_not_called()


@pytest.mark.parametrize("hours", ["0", "-0.5", "abc", "nan", "", "1e-400"])
def test_bad_hours_rejected(monkeypatch, hours):
    """--hours that is zero, negative, non-numeric, NaN, empty or underflows to 0 is exit 2."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as cls:
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", "BTC", "--hours", hours])
    assert exc.value.code == 2
    cls.assert_not_called()


@pytest.mark.parametrize("hours", ["inf", "-inf", "Infinity", "nan", "168.0001", "1000"])
def test_infinite_or_over_a_week_hours_rejected(monkeypatch, capsys, hours):
    """--hours must be finite and at most 168 (one week): otherwise exit 2 with a clear message."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with pytest.raises(SystemExit) as exc:
        _collect(["--coins", "BTC", "--hours", hours])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--hours" in err
    if hours in ("168.0001", "1000"):
        assert "168" in err


def test_one_week_is_the_maximum(monkeypatch):
    """--hours 168 is accepted (exactly one week)."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    _args, kwargs = _collect(["--coins", "BTC", "--hours", "168"])
    assert kwargs["duration_s"] == 168 * 3600


@pytest.mark.parametrize("channels, bad", [("l2Book", "l2Book"), ("bbo,BBO", "BBO"), ("trade", "trade"),
                                           (",", None), ("", None)])
def test_unknown_or_empty_channels_rejected(monkeypatch, capsys, channels, bad):
    """Unknown (incl. wrong case) channels are rejected naming them; empty lists are rejected."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with pytest.raises(SystemExit) as exc:
        _collect(["--coins", "BTC", "--hours", "1", "--channels", channels])
    assert exc.value.code == 2
    if bad:
        assert bad in capsys.readouterr().err


def test_duplicate_channels_deduplicated(monkeypatch):
    """--channels bbo,trades,bbo is passed on as [bbo, trades] (like --coins, order kept)."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    args, _kw = _collect(["--coins", "BTC", "--hours", "1", "--channels", "bbo,trades,bbo, trades"])
    assert args[1] == ["bbo", "trades"]
    args, _kw = _collect(["--coins", "BTC", "--hours", "1", "--channels", "bbo,,bbo,"])
    assert args[1] == ["bbo"]


@pytest.mark.parametrize("url", [
    *(f"postgresql://u:p@localhost:5432/{db}" for db in
      ("mm_test", "mm_test_pytest", "research_test", "perp_pairs", "perp_pairs_test", "hl_general_test")),
    "postgresql+psycopg2://u:p@localhost/mm_test?sslmode=require",
    "postgresql://u:p@localhost:5432",  # no database: would silently use the server default
    "postgresql://u:p@localhost:5432/",
    "not a url",
    "",
])
def test_refused_database_urls_create_no_files(monkeypatch, url):
    """A deny-listed, database-less or invalid MARKET_DATA_DATABASE_URL exits non-zero before
    any log/quarantine/spill file is created and before the collector is built."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", url)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as cls, \
            patch("research.marketdata.collect_cli.create_engine") as engine:
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", "BTC", "--hours", "1"])
    assert exc.value.code not in (0, None)
    cls.assert_not_called()
    engine.assert_not_called()
    assert not Path("logs").exists()
