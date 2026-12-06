"""Tests for the `collect` CLI wiring (arg parsing, env/deny-list guards, logging); no database or network."""
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from research.cli import main
from research.db import DB_CONNECT_ARGS
from research.marketdata.stablecoins import NO_QUOTES, QuoteInfo
from research.marketdata.universe import CoinVolume

pytestmark = pytest.mark.usefixtures("isolated", "db_url")


def test_collect_parses_args(patched, market_client, capsys):
    patched.return_value.run.return_value = 7
    main(["collect", "--coins", "BTC,ETH", "--hours", "0.01"])

    args, kwargs = patched.call_args
    assert args[0] == ["BTC", "ETH"]
    assert args[1] == ["bbo", "trades", "activeAssetCtx"]
    assert kwargs["duration_s"] == 36.0
    assert args[3] is market_client.return_value
    market_client.assert_called_once_with(max_retries=5)
    patched.return_value.run.assert_called_once_with()
    assert "7" in capsys.readouterr().out

    quarantine = Path(kwargs["writer"]._quarantine_path)
    assert quarantine.parent == Path("logs")
    assert quarantine.name.startswith("quarantine_") and quarantine.suffix == ".jsonl"
    assert len(list(Path("logs").glob("collect_*.log"))) == 1


def test_collect_keeps_coin_case_and_custom_channels(patched):
    main(["collect", "--coins", "kPEPE", "--hours", "1", "--channels", "trades"])
    args, kwargs = patched.call_args
    assert args[0] == ["kPEPE"]
    assert args[1] == ["trades"]
    assert kwargs["duration_s"] == 3600.0


@pytest.mark.parametrize("coins, expected", [
    (" BTC , ETH ", ["BTC", "ETH"]),
    ("BTC,ETH,", ["BTC", "ETH"]),
    ("BTC,,ETH", ["BTC", "ETH"]),
    (",BTC", ["BTC"]),
    ("xyz:BIRD,kPEPE", ["xyz:BIRD", "kPEPE"]),
    ("ETH,BTC,ETH, BTC,SOL", ["ETH", "BTC", "SOL"]),
])
def test_coin_list_whitespace_empty_items_and_duplicates(patched, coins, expected):
    """Spaces, trailing commas and empty items in --coins are ignored, duplicates dropped with the
    order kept; names keep their case."""
    main(["collect", "--coins", coins, "--hours", "1"])
    args, _kw = patched.call_args
    assert args[0] == expected


@pytest.mark.parametrize("coins", ["", " ", ",", ",,", " , "])
def test_no_coins_rejected(patched, coins):
    """--coins with no actual coin is a usage error (exit 2), collector never built."""
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--coins", coins, "--hours", "1"])
    assert exc.value.code == 2
    patched.assert_not_called()


@pytest.mark.parametrize("hours", ["0", "-1", "-0.5", "abc", "nan", "", "1e-400"])
def test_bad_hours_rejected(patched, hours):
    """--hours that is zero, negative, non-numeric, NaN, empty or underflows to 0 is exit 2."""
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--coins", "BTC", "--hours", hours])
    assert exc.value.code == 2
    patched.assert_not_called()


@pytest.mark.parametrize("hours", ["inf", "-inf", "Infinity", "nan", "744.0001", "1000"])
def test_infinite_or_over_a_week_hours_rejected(patched, capsys, hours):
    """--hours must be finite and at most 744 (31 days): otherwise exit 2 with a clear message."""
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--coins", "BTC", "--hours", hours])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--hours" in err
    if hours in ("744.0001", "1000"):
        assert "744" in err


def test_31_days_is_the_maximum(patched):
    """--hours 744 is accepted (exactly 31 days)."""
    main(["collect", "--coins", "BTC", "--hours", "744"])
    assert patched.call_args[1]["duration_s"] == 744 * 3600


@pytest.mark.parametrize("channels, bad", [("l2Book", "l2Book"), ("bbo,l2Book", "l2Book"), ("bbo,BBO", "BBO"),
                                           ("trade", "trade"), (",", None), ("", None)])
def test_unknown_or_empty_channels_rejected(patched, capsys, channels, bad):
    """Unknown (incl. wrong case) channels are rejected naming them; empty lists are rejected."""
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--coins", "BTC", "--hours", "1", "--channels", channels])
    assert exc.value.code == 2
    if bad:
        assert bad in capsys.readouterr().err
    patched.assert_not_called()


def test_duplicate_channels_deduplicated(patched):
    """--channels bbo,trades,bbo is passed on as [bbo, trades] (like --coins, order kept)."""
    main(["collect", "--coins", "BTC", "--hours", "1", "--channels", "bbo,trades,bbo, trades"])
    assert patched.call_args[0][1] == ["bbo", "trades"]
    main(["collect", "--coins", "BTC", "--hours", "1", "--channels", "bbo,,bbo,"])
    assert patched.call_args[0][1] == ["bbo"]


def test_collect_logs_to_file_with_utc_format(patched):
    patched.return_value.run.side_effect = lambda: (logging.getLogger("x").info("hello-log") or 3)
    main(["collect", "--coins", "BTC", "--hours", "1"])
    (log_file,) = Path("logs").glob("collect_*.log")
    text = log_file.read_text()
    assert "hello-log" in text
    assert "Z" in text.splitlines()[0] or "+0000" in text.splitlines()[0]


def test_collect_requires_db_url(patched, monkeypatch):
    monkeypatch.delenv("MARKET_DATA_DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--coins", "BTC", "--hours", "1"])
    assert exc.value.code not in (0, None)
    assert "MARKET_DATA_DATABASE_URL" in str(exc.value.code)
    patched.assert_not_called()


@pytest.mark.parametrize("url, named", [
    *((f"postgresql://u:p@localhost:5432/{db}", db) for db in
      ("mm_test", "mm_test_pytest", "research_test", "perp_pairs", "perp_pairs_test", "hl_general_test")),
    ("postgresql+psycopg2://u:p@localhost/mm_test?sslmode=require", "mm_test"),
    ("postgresql://u:p@localhost:5432", None),  # no database: would silently use the server default
    ("postgresql://u:p@localhost:5432/", None),
    ("not a url", None),
    ("", None),
])
def test_refused_database_urls_create_no_files(patched, monkeypatch, url, named):
    """A deny-listed, database-less or invalid MARKET_DATA_DATABASE_URL exits non-zero, naming the
    database, before any log/quarantine/spill file is created and before the collector is built."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", url)
    with patch("research.db.create_engine") as engine:
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", "BTC", "--hours", "1"])
    assert exc.value.code not in (0, None)
    if named:
        assert named in str(exc.value.code)
    patched.assert_not_called()
    engine.assert_not_called()
    assert not Path("logs").exists()


def test_collect_builds_the_writer_with_spill_path_and_the_same_stamp(patched):
    main(["collect", "--coins", "BTC", "--hours", "1"])
    _args, kwargs = patched.call_args
    spill, quarantine = Path(kwargs["writer"]._spill_path), Path(kwargs["writer"]._quarantine_path)
    assert spill.parent == Path("logs") and spill.suffix == ".jsonl"
    assert spill.name.startswith("unwritten_")
    assert spill.name.removeprefix("unwritten_") == quarantine.name.removeprefix("quarantine_")


def test_collect_runs_inside_keep_awake(patched):
    events = []

    class Spy:
        def __enter__(self):
            events.append("enter")

        def __exit__(self, *exc):
            events.append("exit")

    patched.return_value.run.side_effect = lambda: events.append("run") or 5
    with patch("research.marketdata.collect_cli.keep_awake", Spy):
        main(["collect", "--coins", "BTC", "--hours", "1"])
    assert events == ["enter", "run", "exit"]


@pytest.mark.parametrize("where", ["construct", "run"])
def test_collect_crash_is_logged_to_file(patched, where):
    if where == "construct":
        patched.side_effect = ValueError("unknown coins: NOPE")
    else:
        patched.return_value.run.side_effect = ValueError("unknown coins: NOPE")
    with pytest.raises(ValueError, match="NOPE"):
        main(["collect", "--coins", "NOPE", "--hours", "1"])
    (log_file,) = Path("logs").glob("collect_*.log")
    text = log_file.read_text(encoding="utf-8")
    assert "collect failed" in text
    assert "ValueError: unknown coins: NOPE" in text  # traceback included


VOLUMES = [CoinVolume("BTC", "native", 2e9), CoinVolume("xyz:NVDA", "hip3", 1e9),
           CoinVolume("MID", "native", 1e6), CoinVolume("para:CRWD", "hip3", 660.0)]


def _run_by_volume(patched, argv, volumes=VOLUMES):
    with patch("research.marketdata.collect_cli.list_perp_volumes", return_value=volumes) as lister:
        main(["collect", "--hours", "1", *argv])
    return lister


def test_by_volume_selects_ladder_and_passes_it_to_the_collector(patched, market_client):
    lister = _run_by_volume(patched, ["--by-volume", "3"])
    lister.assert_called_once_with(market_client.return_value, universes=["native", "hip3"])
    args, kwargs = patched.call_args
    assert args[0] == ["BTC", "MID", "para:CRWD"]
    assert args[3] is market_client.return_value            # one client for selection and collection
    assert kwargs["notes_prefix"].startswith("by_volume=3 universe=native,hip3")


def test_by_volume_filters_universe_bounds_and_exclude(patched, market_client):
    lister = _run_by_volume(patched, ["--by-volume", "2", "--universe", "hip3", "--max-volume", "1.5e9",
                                      "--min-volume", "100", "--exclude", "MID"])
    lister.assert_called_once_with(market_client.return_value, universes=["hip3"])
    # lister is mocked, so the universe filter is not re-applied here; bounds and exclude are.
    assert patched.call_args[0][0] == ["xyz:NVDA", "para:CRWD"]
    note = patched.call_args[1]["notes_prefix"]
    assert "universe=hip3" in note and "min_volume=100" in note and "max_volume=1.5e+09" in note


def test_by_volume_logs_each_pick_with_volume(patched):
    _run_by_volume(patched, ["--by-volume", "2"])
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
def test_by_volume_bad_arguments_are_rejected(patched, argv):
    with pytest.raises(SystemExit) as exc:
        main(["collect", "--hours", "1", *argv])
    assert exc.value.code != 0
    patched.assert_not_called()


def test_by_volume_with_too_few_coins_fails_cleanly(patched):
    with patch("research.marketdata.collect_cli.list_perp_volumes", return_value=VOLUMES[:1]):
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--hours", "1", "--by-volume", "3"])
    assert "only 1" in str(exc.value.code)
    patched.assert_not_called()


def test_by_volume_warns_about_exclude_names_that_match_nothing(patched, caplog):
    with caplog.at_level(logging.WARNING):
        _run_by_volume(patched, ["--by-volume", "2", "--exclude", "btc,MID"])
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("btc" in w and "MID" not in w for w in warnings)


def _run_with_dashboard(argv, supported):
    with patch("research.marketdata.collect_cli.dashboard_supported", return_value=supported), \
            patch("research.marketdata.collect_cli.TerminalDashboard") as dash_cls:
        main(["collect", "--coins", "BTC", "--hours", "1", *argv])
    return dash_cls


def test_dashboard_on_by_default_in_a_terminal_and_closed_at_the_end(patched, monkeypatch):
    monkeypatch.setattr("research.marketdata.collect_cli._stderr_is_terminal", lambda: True)
    dash_cls = _run_with_dashboard([], supported=True)
    assert patched.call_args[1]["ui"] is dash_cls.return_value
    assert dash_cls.call_args[1]["visible"] is True
    assert isinstance(dash_cls.call_args[0][0], logging.StreamHandler)     # the console handler
    dash_cls.return_value.close.assert_called_once_with()


def test_the_dashboard_creates_no_overview_client_until_i_is_pressed(patched):
    from research.marketdata.inventory import Inventory
    with patch("research.marketdata.collect_cli.dashboard_supported", return_value=True), \
            patch("research.marketdata.collect_cli.TerminalDashboard") as dash_cls, \
            patch("research.marketdata.inventory.db") as overview_db, \
            patch("research.marketdata.inventory.default_client") as overview_client, \
            patch("research.marketdata.inventory.load_inventory", return_value=(Inventory((), 0), None)):
        main(["collect", "--coins", "BTC", "--hours", "1"])
        overview_client.assert_not_called()                       # collection started without one
        overview_db.session_factory.assert_not_called()
        view = dash_cls.call_args[1]["inventory"]
        view.open()                                               # "i"
        view._thread.join(5)
    overview_client.assert_called_once_with()
    overview_db.session_factory.assert_called_once()
    assert overview_db.session_factory.call_args.kwargs["connect_args"] == dict(DB_CONNECT_ARGS)


def test_no_dashboard_starts_hidden(patched):
    dash_cls = _run_with_dashboard(["--no-dashboard"], supported=True)
    assert dash_cls.call_args[1]["visible"] is False


def test_no_dashboard_when_output_is_not_a_terminal(patched):
    dash_cls = _run_with_dashboard([], supported=False)
    dash_cls.assert_not_called()
    assert patched.call_args[1]["ui"] is None


def test_dashboard_without_a_console_handler_gets_none(patched, monkeypatch):
    monkeypatch.setattr("research.marketdata.collect_cli._stderr_is_terminal", lambda: False)
    dash_cls = _run_with_dashboard([], supported=True)
    assert dash_cls.call_args[0][0] is None


def test_non_usdc_coins_add_their_stablecoin_pair_and_dashboard_gets_quotes(patched, monkeypatch):
    quotes = QuoteInfo({"BTC": "USDC", "flx:GOLD": "USDH"}, {"USDH": "@230"}, {"@230": "USDH/USDC"})
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes", lambda client, coins: quotes)
    with patch("research.marketdata.collect_cli.dashboard_supported", return_value=True), \
            patch("research.marketdata.collect_cli.TerminalDashboard") as dash_cls:
        main(["collect", "--coins", "BTC,flx:GOLD", "--hours", "1"])
    args, kwargs = patched.call_args
    assert args[0] == ["BTC", "flx:GOLD", "@230"]
    assert "stables=USDH:@230" in kwargs["notes_prefix"]
    assert dash_cls.call_args[1]["quotes"] is quotes


def test_trades_only_collection_needs_no_stablecoin_pairs(patched, monkeypatch):
    def boom(client, coins):
        raise AssertionError("not needed without bbo")
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes", boom)
    main(["collect", "--coins", "flx:GOLD", "--hours", "1", "--channels", "trades"])
    assert patched.call_args[0][0] == ["flx:GOLD"]


def test_a_failing_stablecoin_lookup_never_aborts_the_collection(patched, monkeypatch, caplog):
    def down(client, coins):
        raise ConnectionError("api unreachable")
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes", down)
    with caplog.at_level(logging.WARNING):
        main(["collect", "--coins", "flx:GOLD", "--hours", "1"])
    assert patched.call_args[0][0] == ["flx:GOLD"]
    assert patched.call_args[1]["bbo_only"] == []
    assert any("stablecoin lookup failed" in r.getMessage() for r in caplog.records)


def test_stablecoin_pairs_are_collected_bbo_only(patched, monkeypatch):
    quotes = QuoteInfo({"flx:GOLD": "USDH"}, {"USDH": "@230"}, {"@230": "USDH/USDC"})
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes", lambda client, coins: quotes)
    main(["collect", "--coins", "flx:GOLD", "--hours", "1"])
    assert patched.call_args[1]["bbo_only"] == ["@230"]


def test_the_status_file_writer_gets_the_resolved_quotes_or_no_quotes(patched, monkeypatch):
    quotes = QuoteInfo({"flx:GOLD": "USDH"}, {"USDH": "@230"}, {"@230": "USDH/USDC"})
    monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes", lambda client, coins: quotes)
    with patch("research.marketdata.collect_cli.StatusFileWriter") as writer_cls:
        main(["collect", "--coins", "flx:GOLD", "--hours", "1"])
        assert writer_cls.call_args.kwargs["quotes"] is quotes
        main(["collect", "--coins", "flx:GOLD", "--hours", "1", "--channels", "trades"])   # no bbo: no lookup
        assert writer_cls.call_args.kwargs["quotes"] is NO_QUOTES
        monkeypatch.setattr("research.marketdata.collect_cli.resolve_quotes",
                            lambda client, coins: (_ for _ in ()).throw(ConnectionError("api unreachable")))
        main(["collect", "--coins", "flx:GOLD", "--hours", "1"])
        assert writer_cls.call_args.kwargs["quotes"] is NO_QUOTES


def _guarded_paths(patched, monkeypatch, url, data_dir):
    """Run `collect` with the collector patched out; return the paths the DiskGuard was built for."""
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", url)
    looked_up = []
    monkeypatch.setattr("research.marketdata.collect_cli._postgres_data_dir",
                        lambda engine: looked_up.append(1) or data_dir)
    with patch("research.db.create_engine"):
        main(["collect", "--coins", "BTC", "--hours", "1"])
    guard = patched.call_args.kwargs["disk_guard"]
    return [Path(p) for p in guard._paths], looked_up


def test_disk_guard_covers_the_log_dir_and_a_local_postgres_data_dir(patched, monkeypatch, db_url, tmp_path):
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    paths, _ = _guarded_paths(patched, monkeypatch, db_url, pgdata)
    assert paths == [Path("logs"), pgdata]


def test_disk_guard_only_covers_the_log_dir_for_a_remote_database(patched, monkeypatch, tmp_path):
    paths, looked_up = _guarded_paths(patched, monkeypatch, "postgresql://u:p@db.example.com:5432/hl_general",
                                      tmp_path)
    assert paths == [Path("logs")]
    assert looked_up == []


def test_disk_guard_skips_an_unknown_data_dir(patched, monkeypatch, db_url):
    paths, _ = _guarded_paths(patched, monkeypatch, db_url, None)
    assert paths == [Path("logs")]


def _engine(value=None, connect_error=None):
    """A stand-in engine whose `SHOW data_directory` returns ``value``."""
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value.scalar.return_value = value
    if connect_error:
        engine.connect.side_effect = connect_error
    return engine


def test_postgres_data_dir_returns_an_existing_directory(tmp_path):
    from research.marketdata.collect_cli import _postgres_data_dir

    engine = _engine(str(tmp_path))
    assert _postgres_data_dir(engine) == tmp_path
    (stmt,), _ = engine.connect.return_value.__enter__.return_value.execute.call_args
    assert "data_directory" in str(stmt)


@pytest.mark.parametrize("failure", ["missing dir", "unreadable dir", "lookup fails"])
def test_postgres_data_dir_failures_are_skipped_with_a_warning(monkeypatch, tmp_path, caplog, failure):
    from research.marketdata.collect_cli import _postgres_data_dir

    engine = _engine(str(tmp_path / "nope" if failure == "missing dir" else tmp_path))
    if failure == "unreadable dir":
        def denied(self):
            raise PermissionError("no traverse")

        monkeypatch.setattr(Path, "is_dir", denied)
    if failure == "lookup fails":
        engine = _engine(connect_error=RuntimeError("no server"))
    with caplog.at_level(logging.WARNING, logger="research.marketdata.collect_cli"):
        assert _postgres_data_dir(engine) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Postgres data directory unknown; its drive is not disk-guarded" in warnings[0].getMessage()


def test_startup_survives_an_unreadable_postgres_data_dir_and_guards_the_log_dir_only(
        patched, monkeypatch, tmp_path):
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    real_is_dir = Path.is_dir

    def is_dir(self):
        if self == pgdata:
            raise PermissionError("no traverse")
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    with patch("research.db.create_engine", return_value=_engine(str(pgdata))):
        main(["collect", "--coins", "BTC", "--hours", "1"])
    assert [Path(p) for p in patched.call_args.kwargs["disk_guard"]._paths] == [Path("logs")]


def test_disk_guard_stop_exits_with_a_dedicated_code(patched):
    from research.marketdata.collect_cli import EXIT_DISK_LOW

    assert EXIT_DISK_LOW == 4
    patched.return_value.stopped_for_low_disk = True
    with patch("research.db.create_engine"), \
            patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None):
        with pytest.raises(SystemExit) as exc:
            main(["collect", "--coins", "BTC", "--hours", "1"])
    assert exc.value.code == 4


def test_a_normal_end_does_not_raise_systemexit(patched):
    patched.return_value.stopped_for_low_disk = False
    with patch("research.db.create_engine"), \
            patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None):
        main(["collect", "--coins", "BTC", "--hours", "1"])


def test_collector_engine_has_connect_timeout_and_tcp_keepalives_but_no_statement_timeout(patched, db_url):
    with patch("research.db.create_engine") as engine_fn, \
            patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None):
        main(["collect", "--coins", "BTC", "--hours", "1"])
    (url,), kwargs = engine_fn.call_args
    assert url == db_url and kwargs["pool_pre_ping"] is True
    assert kwargs["connect_args"] == {"connect_timeout": 10, "keepalives": 1, "keepalives_idle": 30,
                                      "keepalives_interval": 10, "keepalives_count": 3}
    assert "options" not in kwargs["connect_args"]   # no statement_timeout on the writer's engine


def _console_handlers():
    return [h for h in logging.getLogger().handlers
            if type(h) is logging.StreamHandler and getattr(h, "stream", None) is sys.stderr]


@pytest.mark.parametrize("tty", [True, False])
def test_console_log_only_when_stderr_is_a_terminal(patched, monkeypatch, tty):
    """Under the supervisor stderr is a pipe into supervisor_collector.log: a console handler there
    would duplicate the daily log file line for line."""
    monkeypatch.setattr("research.marketdata.collect_cli._stderr_is_terminal", lambda: tty)
    seen = {}

    def run():
        seen["console"] = _console_handlers()   # while the run is live
        return 1

    patched.return_value.run.side_effect = run
    with patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None):
        main(["collect", "--coins", "BTC", "--hours", "1"])
    assert len(seen["console"]) == (1 if tty else 0)
    assert len(list(Path("logs").glob("collect_*.log"))) == 1   # the file log is always there


@pytest.mark.parametrize("flags, stop_gb", [([], 5.0), (["--min-free-gb", "25"], 25.0)])
def test_min_free_gb_sets_the_disk_guards_stop_level(patched, monkeypatch, db_url, flags, stop_gb):
    monkeypatch.setattr("research.marketdata.collect_cli._postgres_data_dir", lambda engine: None)
    with patch("research.db.create_engine"):
        main(["collect", "--coins", "BTC", "--hours", "1", *flags])
    assert patched.call_args.kwargs["disk_guard"].stop_gb == stop_gb


@pytest.mark.parametrize("value", ["0", "-3", "nan", "abc"])
def test_min_free_gb_must_be_a_positive_number(db_url, value, capsys):
    with pytest.raises(SystemExit):
        main(["collect", "--coins", "BTC", "--hours", "1", "--min-free-gb", value])
    assert "--min-free-gb" in capsys.readouterr().err


# -- --ctx-coins ----------------------------------------------------------------------------------

@pytest.mark.parametrize("argv, expected", [
    ([], None),
    (["--ctx-coins", "all"], None),
    (["--ctx-coins", "BTC"], ["BTC"]),
    (["--ctx-coins", " ETH , BTC,ETH"], ["ETH", "BTC"]),
])
def test_ctx_coins_reaches_the_collector(patched, argv, expected):
    main(["collect", "--coins", "BTC,ETH,SOL", "--hours", "1", *argv])
    assert patched.call_args[1]["ctx_coins"] == expected


@pytest.mark.parametrize("ctx_coins, named", [("DOGE", "DOGE"), ("BTC,DOGE", "DOGE"), ("@142", "@142")])
def test_ctx_coins_unknown_fails(patched, ctx_coins, named):
    """A listed coin that is not a perp of the run (absent, or a spot pair) ends the start naming it."""
    with pytest.raises(SystemExit, match=named):
        main(["collect", "--coins", "BTC,ETH,@142", "--hours", "1", "--ctx-coins", ctx_coins])
    patched.assert_not_called()


def test_ctx_coins_needs_the_ctx_channel(patched):
    with pytest.raises(SystemExit, match="activeAssetCtx"):
        main(["collect", "--coins", "BTC", "--hours", "1", "--channels", "bbo,trades", "--ctx-coins", "BTC"])
    patched.assert_not_called()


def test_ctx_coins_without_the_ctx_channel_fails_before_a_selection_file_is_written(patched, tmp_path):
    sel = tmp_path / "campaign" / "selection.csv"
    with pytest.raises(SystemExit, match="activeAssetCtx"):
        main(["collect", "--coins", "BTC", "--hours", "1", "--channels", "bbo,trades", "--ctx-coins", "BTC",
              "--selection-file", str(sel)])
    patched.assert_not_called()
    assert not sel.exists() and not sel.parent.exists()
