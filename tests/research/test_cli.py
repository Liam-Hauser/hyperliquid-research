import argparse

import pytest

from research.cli import IDEA_REGISTRY, build_arg_parser, main
from research.marketdata import viewer_cli
from research.ideas.simple_quoter import SimpleQuoterIdea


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
    assert set(subcommands.choices) == {"backfill", "run", "sweep", "screen", "collect", "export", "inventory",
                                        "watch", "status-page", "backup", "restore"}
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
    fake_backfill_funding = MagicMock(return_value=3)
    fake_backfill_candles = MagicMock(return_value=5)
    monkeypatch.setattr(cli_module, "backfill_funding", fake_backfill_funding)
    monkeypatch.setattr(cli_module, "backfill_candles", fake_backfill_candles)

    cli_module.main([
        "backfill", "--dex", "para", "--ticker", "BIRD",
        "--start", "2026-01-01", "--end", "2026-03-01",
    ])

    assert fake_backfill_funding.call_count == 1
    assert fake_backfill_funding.call_args.args[2:4] == ("para", "BIRD")
    assert fake_backfill_candles.call_count == 1
    fake_session.commit.assert_called_once()
    captured = capsys.readouterr()
    assert "backfilled 3 funding rows, 5 candle rows" in captured.out
