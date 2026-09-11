import pytest

from research.cli import IDEA_REGISTRY, build_arg_parser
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
    assert args.interval == "1h"  # default


def test_non_1h_interval_is_rejected():
    parser = build_arg_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([
            "backfill", "--dex", "para", "--ticker", "BIRD",
            "--start", "2026-01-01", "--end", "2026-03-01", "--interval", "4h",
        ])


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
