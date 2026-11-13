"""Tests for the `collect` CLI wiring (arg parsing, env/deny-list guards, logging); no database or network."""
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from research.cli import main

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


def test_collect_parses_args(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient") as client_cls:
        collector_cls.return_value.run.return_value = 7
        main(["collect", "--coins", "BTC,ETH", "--hours", "0.01"])

    args, kwargs = collector_cls.call_args
    assert args[0] == ["BTC", "ETH"]
    assert args[1] == ["bbo", "trades"]
    assert kwargs["duration_s"] == 36.0
    assert args[3] is client_cls.return_value
    client_cls.assert_called_once_with(max_retries=5, min_interval_s=0.2)
    collector_cls.return_value.run.assert_called_once_with()
    assert "7" in capsys.readouterr().out

    quarantine = Path(kwargs["quarantine_path"])
    assert quarantine.parent == Path("logs")
    assert quarantine.name.startswith("quarantine_") and quarantine.suffix == ".jsonl"
    assert len(list(Path("logs").glob("collect_*.log"))) == 1


def test_collect_keeps_coin_case_and_custom_channels(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "kPEPE", "--hours", "1", "--channels", "trades"])
    args, kwargs = collector_cls.call_args
    assert args[0] == ["kPEPE"]
    assert args[1] == ["trades"]
    assert kwargs["duration_s"] == 3600.0


def test_collect_logs_to_file_with_utc_format(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        collector_cls.return_value.run.side_effect = lambda: (logging.getLogger("x").info("hello-log") or 3)
        main(["collect", "--coins", "BTC", "--hours", "1"])
    (log_file,) = Path("logs").glob("collect_*.log")
    text = log_file.read_text()
    assert "hello-log" in text
    assert "Z" in text.splitlines()[0] or "+0000" in text.splitlines()[0]


def test_collect_requires_db_url(monkeypatch):
    monkeypatch.delenv("MARKET_DATA_DATABASE_URL", raising=False)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls:
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", "BTC", "--hours", "1"])
    assert exc.value.code not in (0, None)
    assert "MARKET_DATA_DATABASE_URL" in str(exc.value.code)
    collector_cls.assert_not_called()


@pytest.mark.parametrize("db", ["mm_test", "mm_test_pytest", "research_test", "perp_pairs",
                                "perp_pairs_test", "hl_general_test"])
def test_collect_rejects_denied_db(monkeypatch, db):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", f"postgresql://u:p@localhost:5432/{db}")
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls:
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", "BTC", "--hours", "1"])
    assert exc.value.code not in (0, None)
    assert db in str(exc.value.code)
    collector_cls.assert_not_called()


def test_collect_rejects_bad_channel(monkeypatch, capsys):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls:
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", "BTC", "--hours", "1", "--channels", "bbo,l2Book"])
    assert exc.value.code == 2
    assert "l2Book" in capsys.readouterr().err
    collector_cls.assert_not_called()


@pytest.mark.parametrize("hours", ["0", "-1", "abc"])
def test_collect_rejects_bad_hours(monkeypatch, hours):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--coins", "BTC", "--hours", hours])
    assert exc.value.code == 2


def test_collect_rejects_empty_coins(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--coins", ",", "--hours", "1"])
    assert exc.value.code == 2


def test_collect_passes_spill_path_with_same_stamp(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "BTC", "--hours", "1"])
    _args, kwargs = collector_cls.call_args
    spill, quarantine = Path(kwargs["spill_path"]), Path(kwargs["quarantine_path"])
    assert spill.parent == Path("logs") and spill.suffix == ".jsonl"
    assert spill.name.startswith("unwritten_")
    assert spill.name.removeprefix("unwritten_") == quarantine.name.removeprefix("quarantine_")


@pytest.mark.parametrize("where", ["construct", "run"])
def test_collect_crash_is_logged_to_file(monkeypatch, where):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        if where == "construct":
            collector_cls.side_effect = ValueError("unknown coins: NOPE")
        else:
            collector_cls.return_value.run.side_effect = ValueError("unknown coins: NOPE")
        with pytest.raises(ValueError, match="NOPE"):
            main(["collect", "--coins", "NOPE", "--hours", "1"])
    (log_file,) = Path("logs").glob("collect_*.log")
    text = log_file.read_text(encoding="utf-8")
    assert "collect failed" in text
    assert "ValueError: unknown coins: NOPE" in text  # traceback included


def test_collect_dedupes_coins_preserving_order(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "ETH,BTC,ETH, BTC,SOL", "--hours", "1"])
    args, _kwargs = collector_cls.call_args
    assert args[0] == ["ETH", "BTC", "SOL"]


from research.marketdata.universe import CoinVolume  # noqa: E402

VOLUMES = [CoinVolume("BTC", "native", 2e9), CoinVolume("xyz:NVDA", "hip3", 1e9),
           CoinVolume("MID", "native", 1e6), CoinVolume("para:CRWD", "hip3", 660.0)]


def _run_by_volume(monkeypatch, argv, volumes=VOLUMES):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient") as client_cls, \
            patch("research.marketdata.collect_cli.list_perp_volumes", return_value=volumes) as lister:
        collector_cls.return_value.run.return_value = 3
        main(["collect", "--hours", "1", *argv])
    return collector_cls, client_cls, lister


def test_by_volume_selects_ladder_and_passes_it_to_the_collector(monkeypatch):
    collector_cls, client_cls, lister = _run_by_volume(monkeypatch, ["--by-volume", "3"])
    lister.assert_called_once_with(client_cls.return_value, universes=["native", "hip3"])
    args, kwargs = collector_cls.call_args
    assert args[0] == ["BTC", "MID", "para:CRWD"]
    assert args[3] is client_cls.return_value            # one client for selection and collection
    assert kwargs["notes_prefix"].startswith("by_volume=3 universe=native,hip3")


def test_by_volume_filters_universe_bounds_and_exclude(monkeypatch):
    collector_cls, client_cls, lister = _run_by_volume(
        monkeypatch, ["--by-volume", "2", "--universe", "hip3", "--max-volume", "1.5e9",
                      "--min-volume", "100", "--exclude", "MID"])
    lister.assert_called_once_with(client_cls.return_value, universes=["hip3"])
    # lister is mocked, so the universe filter is not re-applied here; bounds and exclude are.
    assert collector_cls.call_args[0][0] == ["xyz:NVDA", "para:CRWD"]
    note = collector_cls.call_args[1]["notes_prefix"]
    assert "universe=hip3" in note and "min_volume=100" in note and "max_volume=1.5e+09" in note


def test_by_volume_logs_each_pick_with_volume(monkeypatch, tmp_path):
    _run_by_volume(monkeypatch, ["--by-volume", "2"])
    (log,) = Path("logs").glob("collect_*.log")
    text = log.read_text(encoding="utf-8")
    assert "BTC" in text and "para:CRWD" in text and "hip3" in text


@pytest.mark.parametrize("argv", [
    [],                                                   # neither --coins nor --by-volume
    ["--coins", "BTC", "--by-volume", "3"],               # both
    ["--by-volume", "1"], ["--by-volume", "x"],
    ["--coins", "BTC", "--universe", "hip3"],             # selection flags need --by-volume
    ["--coins", "BTC", "--max-volume", "10"],
    ["--coins", "BTC", "--exclude", "ETH"],
    ["--by-volume", "3", "--universe", "hip4"],
    ["--by-volume", "3", "--min-volume", "-1"], ["--by-volume", "3", "--max-volume", "inf"],
])
def test_by_volume_bad_arguments_are_rejected(monkeypatch, argv):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls:
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--hours", "1", *argv])
    assert exc.value.code != 0
    collector_cls.assert_not_called()


def test_by_volume_with_too_few_coins_fails_cleanly(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"), \
            patch("research.marketdata.collect_cli.list_perp_volumes", return_value=VOLUMES[:1]):
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--hours", "1", "--by-volume", "3"])
    assert "only 1" in str(exc.value.code)
    collector_cls.assert_not_called()


def test_by_volume_warns_about_exclude_names_that_match_nothing(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        _run_by_volume(monkeypatch, ["--by-volume", "2", "--exclude", "btc,MID"])
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("btc" in w and "MID" not in w for w in warnings)


def _run_with_dashboard(monkeypatch, argv, supported):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"), \
            patch("research.marketdata.collect_cli.dashboard_supported", return_value=supported), \
            patch("research.marketdata.collect_cli.TerminalDashboard") as dash_cls:
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "BTC", "--hours", "1", *argv])
    return collector_cls, dash_cls


def test_dashboard_on_by_default_in_a_terminal_and_closed_at_the_end(monkeypatch):
    monkeypatch.setattr("research.marketdata.collect_cli._stderr_is_terminal", lambda: True)
    collector_cls, dash_cls = _run_with_dashboard(monkeypatch, [], supported=True)
    assert collector_cls.call_args[1]["ui"] is dash_cls.return_value
    assert dash_cls.call_args[1]["visible"] is True
    assert isinstance(dash_cls.call_args[0][0], logging.StreamHandler)     # the console handler
    dash_cls.return_value.close.assert_called_once_with()


def test_no_dashboard_starts_hidden(monkeypatch):
    _, dash_cls = _run_with_dashboard(monkeypatch, ["--no-dashboard"], supported=True)
    assert dash_cls.call_args[1]["visible"] is False


def test_no_dashboard_when_output_is_not_a_terminal(monkeypatch):
    collector_cls, dash_cls = _run_with_dashboard(monkeypatch, [], supported=False)
    dash_cls.assert_not_called()
    assert collector_cls.call_args[1]["ui"] is None



def test_non_usdc_coins_add_their_stablecoin_pair_and_dashboard_gets_quotes(monkeypatch):
    from research.marketdata.stablecoins import QuoteInfo
    quotes = QuoteInfo({"BTC": "USDC", "flx:GOLD": "USDH"}, {"USDH": "@230"}, {"@230": "USDH/USDC"})
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes", lambda client, coins: quotes)
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls,             patch("research.marketdata.collect_cli.HyperliquidMarketClient"),             patch("research.marketdata.collect_cli.dashboard_supported", return_value=True),             patch("research.marketdata.collect_cli.TerminalDashboard") as dash_cls:
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "BTC,flx:GOLD", "--hours", "1"])
    args, kwargs = collector_cls.call_args
    assert args[0] == ["BTC", "flx:GOLD", "@230"]
    assert "stables=USDH:@230" in kwargs["notes_prefix"]
    assert dash_cls.call_args[1]["quotes"] is quotes


def test_trades_only_collection_needs_no_stablecoin_pairs(monkeypatch):
    def boom(client, coins):
        raise AssertionError("not needed without bbo")
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes", boom)
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls,             patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "flx:GOLD", "--hours", "1", "--channels", "trades"])
    assert collector_cls.call_args[0][0] == ["flx:GOLD"]


def test_a_failing_stablecoin_lookup_never_aborts_the_collection(monkeypatch, caplog):
    def down(client, coins):
        raise ConnectionError("api unreachable")
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes", down)
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        collector_cls.return_value.run.return_value = 1
        with caplog.at_level(logging.WARNING):
            main(["collect", "--coins", "flx:GOLD", "--hours", "1"])
    assert collector_cls.call_args[0][0] == ["flx:GOLD"]
    assert collector_cls.call_args[1]["bbo_only"] == []
    assert any("stablecoin lookup failed" in r.getMessage() for r in caplog.records)


def test_stablecoin_pairs_are_collected_bbo_only(monkeypatch):
    from research.marketdata.stablecoins import QuoteInfo
    quotes = QuoteInfo({"flx:GOLD": "USDH"}, {"USDH": "@230"}, {"@230": "USDH/USDC"})
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes", lambda client, coins: quotes)
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"):
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "flx:GOLD", "--hours", "1"])
    assert collector_cls.call_args[1]["bbo_only"] == ["@230"]


def _guarded_paths(monkeypatch, tmp_path, url, data_dir):
    """Run `collect` with the collector patched out; return the paths the DiskGuard was built for."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", url)
    looked_up = []
    monkeypatch.setattr("research.marketdata.collect_cli._postgres_data_dir",
                        lambda engine: looked_up.append(1) or data_dir)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"), \
            patch("research.marketdata.collect_cli.create_engine"):
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "BTC", "--hours", "1"])
    guard = collector_cls.call_args.kwargs["disk_guard"]
    return [Path(p) for p in guard._paths], looked_up


def test_disk_guard_covers_the_log_dir_and_a_local_postgres_data_dir(monkeypatch, tmp_path):
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    paths, _ = _guarded_paths(monkeypatch, tmp_path, DB_URL, pgdata)
    assert paths == [Path("logs"), pgdata]


def test_disk_guard_only_covers_the_log_dir_for_a_remote_database(monkeypatch, tmp_path):
    paths, looked_up = _guarded_paths(monkeypatch, tmp_path, "postgresql://u:p@db.example.com:5432/hl_general",
                                      tmp_path)
    assert paths == [Path("logs")]
    assert looked_up == []


def test_disk_guard_skips_an_unknown_data_dir(monkeypatch, tmp_path):
    paths, _ = _guarded_paths(monkeypatch, tmp_path, DB_URL, None)
    assert paths == [Path("logs")]


class _FakeEngine:
    def __init__(self, value=None, exc=None):
        self.value, self.exc = value, exc

    def connect(self):
        if self.exc:
            raise self.exc
        engine = self

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, stmt):
                assert "data_directory" in str(stmt)
                return MagicMock(scalar=lambda: engine.value)

        return Conn()


def test_postgres_data_dir_returns_an_existing_directory(tmp_path):
    from research.marketdata.collect_cli import _postgres_data_dir

    assert _postgres_data_dir(_FakeEngine(str(tmp_path))) == tmp_path


def test_postgres_data_dir_missing_dir_or_permission_error_is_skipped_with_a_warning(
        monkeypatch, tmp_path, caplog):
    from research.marketdata.collect_cli import _postgres_data_dir

    with caplog.at_level(logging.WARNING, logger="research.marketdata.collect_cli"):
        assert _postgres_data_dir(_FakeEngine(str(tmp_path / "nope"))) is None

        def denied(self):
            raise PermissionError("no traverse")

        monkeypatch.setattr(Path, "is_dir", denied)
        assert _postgres_data_dir(_FakeEngine(str(tmp_path))) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all("Postgres data directory unknown; its drive is not disk-guarded" in r.getMessage()
               for r in warnings)


def test_startup_survives_an_unreadable_postgres_data_dir_and_guards_the_log_dir_only(
        monkeypatch, tmp_path):
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    real_is_dir = Path.is_dir

    def is_dir(self):
        if self == pgdata:
            raise PermissionError("no traverse")
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls,             patch("research.marketdata.collect_cli.HyperliquidMarketClient"),             patch("research.marketdata.collect_cli.create_engine", return_value=_FakeEngine(str(pgdata))):
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "BTC", "--hours", "1"])
    assert [Path(p) for p in collector_cls.call_args.kwargs["disk_guard"]._paths] == [Path("logs")]


def test_disk_guard_stop_exits_with_a_dedicated_code(monkeypatch):
    from research.marketdata.collect_cli import EXIT_DISK_LOW

    assert EXIT_DISK_LOW == 4
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls,             patch("research.marketdata.collect_cli.HyperliquidMarketClient"),             patch("research.marketdata.collect_cli.create_engine"),             patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None):
        collector_cls.return_value.run.return_value = 9
        collector_cls.return_value.stopped_for_low_disk = True
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", "BTC", "--hours", "1"])
    assert exc.value.code == 4


def test_a_normal_end_does_not_raise_systemexit(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls,             patch("research.marketdata.collect_cli.HyperliquidMarketClient"),             patch("research.marketdata.collect_cli.create_engine"),             patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None):
        collector_cls.return_value.run.return_value = 9
        collector_cls.return_value.stopped_for_low_disk = False
        main(["collect", "--coins", "BTC", "--hours", "1"])


def test_postgres_data_dir_lookup_failure_is_skipped_not_fatal():
    from research.marketdata.collect_cli import _postgres_data_dir

    class Boom:
        def connect(self):
            raise RuntimeError("no server")

    assert _postgres_data_dir(Boom()) is None


def test_collector_engine_has_connect_timeout_and_tcp_keepalives_but_no_statement_timeout(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"), \
            patch("research.marketdata.collect_cli.create_engine") as engine_fn, \
            patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None):
        collector_cls.return_value.run.return_value = 1
        main(["collect", "--coins", "BTC", "--hours", "1"])
    (url,), kwargs = engine_fn.call_args
    assert url == DB_URL and kwargs["pool_pre_ping"] is True
    assert kwargs["connect_args"] == {"connect_timeout": 10, "keepalives": 1, "keepalives_idle": 30,
                                      "keepalives_interval": 10, "keepalives_count": 3}
    assert "options" not in kwargs["connect_args"]   # no statement_timeout on the writer's engine


def _console_handlers():
    return [h for h in logging.getLogger().handlers
            if type(h) is logging.StreamHandler and getattr(h, "stream", None) is sys.stderr]


@pytest.mark.parametrize("tty", [True, False])
def test_console_log_only_when_stderr_is_a_terminal(monkeypatch, tty):
    """Under the supervisor stderr is a pipe into supervisor_collector.log: a console handler there
    would duplicate the daily log file line for line."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", DB_URL)
    monkeypatch.setattr("research.marketdata.collect_cli._stderr_is_terminal", lambda: tty)
    seen = {}

    def run():
        seen["console"] = _console_handlers()   # while the run is live
        return 1

    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"), \
            patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None):
        collector_cls.return_value.run.side_effect = run
        main(["collect", "--coins", "BTC", "--hours", "1"])
    assert len(seen["console"]) == (1 if tty else 0)
    assert len(list(Path("logs").glob("collect_*.log"))) == 1   # the file log is always there


def test_dashboard_without_a_console_handler_gets_none(monkeypatch):
    monkeypatch.setattr("research.marketdata.collect_cli._stderr_is_terminal", lambda: False)
    _, dash_cls = _run_with_dashboard(monkeypatch, [], supported=True)
    assert dash_cls.call_args[0][0] is None
