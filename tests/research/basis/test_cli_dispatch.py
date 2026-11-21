from research import cli
from research.basis import screen_cli


def test_screen_is_dispatched_before_any_session_factory_is_created(monkeypatch):
    called = {}

    def boom(*a, **k):
        raise AssertionError("`screen` must not create a session factory")

    monkeypatch.setattr(cli, "make_session_factory", boom)
    monkeypatch.setattr(screen_cli, "run_screen", lambda args: called.setdefault("args", args))
    cli.main(["screen", "--start", "2026-01-01", "--end", "2026-02-01"])
    assert called["args"].source == "api" and called["args"].command == "screen"


def test_other_subcommands_are_still_registered():
    parser = cli.build_arg_parser()
    for cmd in ("backfill", "run", "sweep", "screen"):
        assert cmd in parser._subparsers._group_actions[0].choices
