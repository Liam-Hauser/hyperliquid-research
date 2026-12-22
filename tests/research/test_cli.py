import argparse
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import research.cli as cli
from research.cli import IDEA_REGISTRY, build_arg_parser, main
from research.ideas.simple_quoter import SimpleQuoterIdea
from research.marketdata import funding_sync, viewer_cli
from research.marketdata.assets import UnavailableCoins
from research.perp_arb import ladder, pairs


def test_idea_registry_contains_simple_quoter():
    assert IDEA_REGISTRY["simple_quoter"] is SimpleQuoterIdea


def test_run_subcommand_parses_all_config_flags():
    parser = build_arg_parser()
    args = parser.parse_args([
        "run", "--idea", "simple_quoter", "--dex", "para", "--ticker", "BIRD",
        "--start", "2026-01-01", "--end", "2026-03-01",
        "--half-spread-bps", "5", "--quote-size", "10",
        "--inventory-skew-bps-per-unit", "0.5", "--funding-skew-weight", "0.5",
        "--funding-skew-bps-per-ann-pct", "2", "--max-inventory", "50",
        "--fee-bps", "2.5",
    ])
    assert args.command == "run"
    assert args.idea == "simple_quoter"
    assert args.funding_skew_weight == 0.5
    assert args.max_inventory == 50.0


def test_sweep_subcommand_takes_comma_separated_weights():
    parser = build_arg_parser()
    args = parser.parse_args([
        "sweep", "--idea", "simple_quoter", "--dex", "para", "--ticker", "BIRD",
        "--start", "2026-01-01", "--end", "2026-03-01",
        "--half-spread-bps", "5", "--quote-size", "10",
        "--inventory-skew-bps-per-unit", "0.5",
        "--funding-skew-weights", "0,0.25,0.5,0.75,1",
        "--funding-skew-bps-per-ann-pct", "2", "--max-inventory", "50",
        "--fee-bps", "2.5",
    ])
    assert args.funding_skew_weights == [0.0, 0.25, 0.5, 0.75, 1.0]


def test_backfill_subcommand_parses_dates():
    parser = build_arg_parser()
    args = parser.parse_args([
        "backfill", "--dex", "para", "--ticker", "BIRD",
        "--start", "2026-01-01", "--end", "2026-03-01",
    ])
    assert args.command == "backfill"
    assert args.dex == "para"


def test_main_dispatches_every_command_via_func():
    subcommands = next(a for a in build_arg_parser()._actions if isinstance(a, argparse._SubParsersAction))
    assert set(subcommands.choices) == {"backfill", "run", "sweep", "screen", "collect", "backfill-funding",
                                        "export", "inventory", "init-db", "watch", "status-page", "backup", "restore",
                                        "arb-backtest", "arb-pairs"}
    for name, sub in subcommands.choices.items():
        assert callable(sub.get_default("func")), name


@pytest.mark.parametrize("command, runner, code", [("watch", "run_watch", 1), ("status-page", "run_status_page", 2)])
def test_main_exits_with_the_code_a_viewer_command_returns(monkeypatch, command, runner, code):
    monkeypatch.setattr(viewer_cli, runner, lambda args: code)
    with pytest.raises(SystemExit) as exc:
        main([command])
    assert exc.value.code == code


def test_main_returns_normally_when_a_viewer_command_returns_zero(monkeypatch):
    monkeypatch.setattr(viewer_cli, "run_watch", lambda args: 0)
    main(["watch"])


def test_main_dispatches_backfill_command_to_the_right_functions(monkeypatch, capsys):
    # Routing smoke test -- build_arg_parser's own tests never call main(),
    # so a typo in args.command dispatch or the wrong subparser's attribute
    # name wouldn't be caught without this.
    from unittest.mock import MagicMock

    import research.cli as cli_module

    fake_session = MagicMock()
    monkeypatch.setattr(cli_module, "make_session_factory", lambda: (lambda: fake_session))
    monkeypatch.setattr(cli_module, "HyperliquidMarketClient", MagicMock())
    fake_backfill_candles = MagicMock(return_value=5)
    monkeypatch.setattr(cli_module, "backfill_candles", fake_backfill_candles)

    cli_module.main([
        "backfill", "--dex", "para", "--ticker", "BIRD",
        "--start", "2026-01-01", "--end", "2026-03-01",
    ])

    assert fake_backfill_candles.call_count == 1
    assert fake_backfill_candles.call_args.args[2:4] == ("para", "BIRD")
    fake_session.commit.assert_called_once()
    captured = capsys.readouterr()
    assert "backfilled 5 candle rows" in captured.out


def test_backfill_funding_parses_and_dispatches_to_sync_funding(monkeypatch, capsys):
    synced = []
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", "postgresql://u:p@localhost:5432/hl_general")
    monkeypatch.setattr(funding_sync.db, "session_factory", lambda url, **kw: "session_factory")
    monkeypatch.setattr(funding_sync, "sync_funding", lambda *args: synced.append(args) or 4)

    main(["backfill-funding", "--coins", "BTC,xyz:NVDA", "--start", "2026-11-01", "--end", "2026-11-02"])

    (session_factory, _client, coins, start_ms, end_ms), = synced
    assert (session_factory, coins) == ("session_factory", ["BTC", "xyz:NVDA"])
    assert (start_ms, end_ms) == (1_793_491_200_000, 1_793_577_600_000 - 1)   # [start, end) -> inclusive end
    assert "stored 4 new funding rows for 2 coins" in capsys.readouterr().out


def test_backfill_funding_selection_file_skips_spot_pairs(monkeypatch, tmp_path):
    synced = []
    selection = tmp_path / "selection.csv"
    selection.write_text("coin,universe,day_volume_usd,selected_at_utc\n"
                         "BTC,native,,2026-11-01T00:00:00Z\n"
                         "@7,spot,,2026-11-01T00:00:00Z\n", encoding="utf-8")
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", "postgresql://u:p@localhost:5432/hl_general")
    monkeypatch.setattr(funding_sync.db, "session_factory", lambda url, **kw: None)
    monkeypatch.setattr(funding_sync, "sync_funding", lambda *args: synced.append(args[2]) or 0)

    main(["backfill-funding", "--selection-file", str(selection), "--start", "2026-11-01", "--end", "2026-11-02"])

    assert synced == [["BTC"]]


def _backfill_with_sync_raising(monkeypatch, error):
    def fail(*args):
        raise error
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", "postgresql://u:p@localhost:5432/hl_general")
    monkeypatch.setattr(funding_sync.db, "session_factory", lambda url, **kw: None)
    monkeypatch.setattr(funding_sync, "sync_funding", fail)
    main(["backfill-funding", "--coins", "BTC", "--start", "2026-11-01", "--end", "2026-11-02"])


def test_backfill_funding_unknown_coin_is_a_clean_exit(monkeypatch):
    with pytest.raises(SystemExit, match="unknown coins: NOPE"):
        _backfill_with_sync_raising(monkeypatch, UnavailableCoins("unknown coins: NOPE"))


def test_backfill_funding_malformed_exchange_value_surfaces_with_its_traceback(monkeypatch):
    with pytest.raises(ValueError, match="neither on the grid"):
        _backfill_with_sync_raising(monkeypatch, ValueError("'x' is neither on the grid nor within float noise"))


@pytest.mark.parametrize("flags, message", [
    (["--coins", "@7"], "spot pairs have no funding: @7"),
    (["--coins", "BTC", "--start", "2026-11-02", "--end", "2026-11-01"], "--start must be before --end"),
])
def test_backfill_funding_refuses_bad_input(monkeypatch, flags, message):
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", "postgresql://u:p@localhost:5432/hl_general")
    argv = ["backfill-funding", "--start", "2026-11-01", "--end", "2026-11-02", *flags]
    with pytest.raises(SystemExit, match=message):
        main(argv)


def test_arb_backtest_parses():
    args = build_arg_parser().parse_args(["arb-backtest", "--coins", "BTC", "--start", "2025-01-01",
                                          "--end", "2025-02-01", "--levels", "L0,L1"])
    assert args.levels == ["L0", "L1"] and args.coins == ["BTC"]
    assert args.source is None and args.out_dir == "arb_output" and not args.allow_short_spot


@pytest.mark.parametrize("flags, constants, aave", [
    ([], ["interest", "0%", "5%", "10%", "15%"], False), (["--rates", "aave"], [], True),
    (["--rates", "5%,aave"], ["5%"], True)])
def test_arb_backtest_rates_select_the_r_labels(monkeypatch, tmp_path, flags, constants, aave):
    configs = []
    monkeypatch.setattr(ladder, "run_ladder", lambda coins, start, end, config, **kw: configs.append(config)
                        or SimpleNamespace(ladder_rows=0, not_run_rows=0, report_trades=0))
    main(["arb-backtest", "--start", "2025-01-01", "--end", "2025-02-01", "--out-dir", str(tmp_path), *flags])
    assert [label for label, _ in configs[0].rates_annual] == constants and configs[0].aave is aave


def test_arb_backtest_refuses_an_unknown_rate(capsys):
    with pytest.raises(SystemExit):
        build_arg_parser().parse_args(["arb-backtest", "--start", "2025-01-01", "--end", "2025-02-01", "--rates", "7%"])
    assert "unsupported rates: 7%" in capsys.readouterr().err


def test_arb_pairs_parses():
    assert build_arg_parser().parse_args(["arb-pairs", "--csv", "out.csv"]).csv == "out.csv"
    assert build_arg_parser().parse_args(["arb-pairs"]).csv is None


def test_arb_pairs_prints_the_frame_and_writes_the_csv(monkeypatch, tmp_path, capsys):
    frame = pd.DataFrame({"coin": ["BTC"], "pair": ["@142"], "spot_volume_usd_24h": [1.5e7]})
    monkeypatch.setattr(pairs, "default_client", lambda: "client")
    monkeypatch.setattr(pairs, "discover_pairs", lambda client: frame if client == "client" else None)
    csv_path = tmp_path / "pairs.csv"
    main(["arb-pairs", "--csv", str(csv_path)])
    assert "@142" in capsys.readouterr().out and pd.read_csv(csv_path)["coin"].tolist() == ["BTC"]


def test_arb_backtest_dispatches_to_run_ladder_and_writes_the_report(monkeypatch, tmp_path, capsys):
    calls = []

    def fake_run_ladder(coins, start, end, config, *, out_dir, source=None, workers=None, generated_at=None):
        calls.append((coins, config, source, workers))
        calls.append((out_dir, generated_at))
        return SimpleNamespace(ladder_rows=2, not_run_rows=1, report_trades=0)

    monkeypatch.setattr(ladder, "run_ladder", fake_run_ladder)
    main(["arb-backtest", "--coins", "BTC", "--thin", "--start", "2025-01-01", "--end", "2025-02-01",
          "--allow-short-spot", "--borrow-annual-pct", "10", "--source", "export/run_1", "--out-dir", str(tmp_path),
          "--workers", "2"])
    (coins, config, source, workers), (out_dir, generated_at) = calls
    assert out_dir == os.path.join(str(tmp_path), generated_at)       # one stamp for the folder and summary.json
    assert coins == ["BTC", "XMR", "NEAR", "PUMP", "XPL"] and source == "export/run_1" and workers == 2
    assert config.allow_short_spot and config.borrow_annual == pytest.approx(0.10)
    assert out_dir.startswith(str(tmp_path)) and "2 ladder rows (1 not run)" in capsys.readouterr().out


README = Path(__file__).resolve().parents[2] / "README.md"
CLI_PREFIX = "python -m research.cli "


def test_no_command_prints_the_cheat_sheet(capsys):
    main([])
    out = capsys.readouterr().out
    assert out == cli.QUICK_HELP + "\n"
    for word in ("collect", "watch", "inventory", "init-db", "export", "status-page", "backup", "-h"):
        assert word in out


def test_help_command_matches_no_command(capsys):
    main([])
    bare = capsys.readouterr().out
    main(["help"])
    assert capsys.readouterr().out == bare


def _readme_table() -> dict[str, str]:
    """command -> its table row, from the README's "Command reference" section."""
    section = README.read_text(encoding="utf-8").split("## Command reference")[1].split("\n## ")[0]
    rows = [line for line in section.splitlines() if line.startswith("| `")]
    return {re.match(r"\| `([^`]+)`", row).group(1): row for row in rows}


def test_readme_command_table_covers_every_subcommand():
    subcommands = next(a for a in build_arg_parser()._actions if isinstance(a, argparse._SubParsersAction))
    assert set(_readme_table()) == set(subcommands.choices)


def test_readme_command_table_carries_the_cheat_sheet_examples():
    table, readme = _readme_table(), README.read_text(encoding="utf-8")
    examples = [line.strip() for line in cli.QUICK_HELP.splitlines() if line.startswith("  ") and line.strip()]
    assert examples
    for example in examples:
        if example.startswith(CLI_PREFIX):
            rest = example.removeprefix(CLI_PREFIX)
            assert f"`{rest}`" in table[rest.split()[0]], example
        else:
            assert example in readme, example
