"""research.cli backup / restore: tool lookup, the safety rules of a dump, and a real round trip on hl_general_test.

The fake `subprocess.run` records every pg_dump/pg_restore call; only the round-trip test runs the real tools, and
only against hl_general_test plus a scratch database it creates and always drops."""
import subprocess
from shutil import which as real_which
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool
from sqlalchemy.exc import DBAPIError

from research.cli import main
from research.db import session_factory
from research.marketdata import backup
from research.marketdata.backup import backup_database, find_pg_tool, restore_database
from research.marketdata.data import load_bbo, load_gaps, load_trades
from test_export import T0, _seed

NOW = datetime(2026, 11, 22, 18, 30, 45, tzinfo=timezone.utc)
SCRATCH_DB = "hl_general_test_restore"


# -- find_pg_tool ---------------------------------------------------------------------------------------------

def _install(root: Path, major: int, *, tools=("pg_dump.exe",)) -> Path:
    bin_dir = root / "PostgreSQL" / str(major) / "bin"
    bin_dir.mkdir(parents=True)
    for tool in tools:
        (bin_dir / tool).write_bytes(b"")
    return bin_dir


@pytest.fixture
def program_files(tmp_path, monkeypatch):
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setattr(backup.shutil, "which", lambda name, path=None: real_which(name, path=path) if path else None)
    return tmp_path   # the real lookup inside an install's bin folder, never on the machine's PATH


def test_find_pg_tool_takes_the_server_major_over_missing_older_or_newer_installs(program_files):
    _install(program_files, 15)
    _install(program_files, 16)
    wanted = _install(program_files, 17)
    _install(program_files, 18)
    (program_files / "PostgreSQL" / "19").mkdir()                      # an install without bin
    assert find_pg_tool("pg_dump", 17).parent == wanted
    assert find_pg_tool("pg_dump", 17).stem == "pg_dump"


def test_find_pg_tool_falls_back_to_the_lowest_newer_major(program_files):
    _install(program_files, 16)
    wanted = _install(program_files, 18)
    _install(program_files, 19)
    assert find_pg_tool("pg_dump", 17).parent == wanted


def test_find_pg_tool_names_what_it_searched_when_nothing_fits(program_files):
    _install(program_files, 16)
    with pytest.raises(SystemExit) as exc:
        find_pg_tool("pg_dump", 17)
    message = str(exc.value)
    assert "pg_dump" in message and "17" in message and str(program_files) in message and "PATH" in message


@pytest.mark.parametrize("path_major, expected", [(17, Path("/usr/bin/pg_dump")), (18, "install 17"), (16, "install 17")])
def test_find_pg_tool_uses_the_path_tool_only_when_it_is_the_right_major(program_files, monkeypatch, path_major,
                                                                         expected):
    installed = _install(program_files, 17)
    real = backup.shutil.which
    monkeypatch.setattr(backup.shutil, "which", lambda name, path=None: real(name, path=path) if path
                        else "/usr/bin/pg_dump")
    monkeypatch.setattr(backup.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 0, stdout=f"pg_dump (PostgreSQL) {path_major}.1\n", stderr=""))
    found = find_pg_tool("pg_dump", 17)
    assert found == (installed / "pg_dump.exe" if expected == "install 17" else expected)


# -- backup_database with recorded subprocess calls -----------------------------------------------------------

FAKE_PASSWORD = "s3cr3t-Pa55"
FAKE_URL = f"postgresql://backup_user:{FAKE_PASSWORD}@db.example.com:6543/hl_general"
FAKE_SIZE_BYTES = 10**6


@pytest.fixture
def test_url(md_engine) -> str:
    return md_engine.url.render_as_string(hide_password=False)


class FakeTools:
    """Stands in for pg_dump and pg_restore: records calls, writes the dump file, fails on request."""

    def __init__(self):
        self.calls: list[tuple[list[str], dict]] = []
        self.fail = {}                                                  # tool name -> stderr text

    def run(self, argv, **kwargs):
        argv = [str(a) for a in argv]
        self.calls.append((argv, kwargs))
        tool = Path(argv[0]).stem
        if tool == "pg_dump":
            Path(argv[argv.index("--file") + 1]).write_bytes(b"dump")
        failure = self.fail.get(tool)
        stdout = "; Dumped from database version: 17.6\n; Dumped by pg_dump version: 17.6\n" if tool == "pg_restore" else ""
        return subprocess.CompletedProcess(argv, 1 if failure else 0, stdout=stdout, stderr=failure or "")

    def names(self):
        return [Path(argv[0]).stem for argv, _ in self.calls]


@pytest.fixture
def tools(monkeypatch):
    fake = FakeTools()
    monkeypatch.setattr(backup.subprocess, "run", fake.run)
    monkeypatch.setattr(backup, "find_pg_tool", lambda name, server_major: Path(f"/pg/{server_major}/{name}"))
    monkeypatch.setattr(backup, "_server_major_and_size", lambda url: (17, FAKE_SIZE_BYTES))
    return fake


def test_backup_writes_a_named_dump_checks_it_and_keeps_the_password_off_the_command_line(tools, tmp_path):
    result = backup_database(FAKE_URL, tmp_path, now_utc=NOW)
    assert result.path == tmp_path / "hl_general_2026-11-22T1830Z.dump"
    assert result.path.read_bytes() == b"dump" and result.size_bytes == 4 and result.seconds >= 0
    assert result.pg_dump_major == 17
    assert sorted(p.name for p in tmp_path.iterdir()) == [result.path.name]            # no .partial left
    assert tools.names() == ["pg_dump", "pg_restore"]
    dump_argv, dump_kwargs = tools.calls[0]
    list_argv, _ = tools.calls[1]
    assert "--format=custom" in dump_argv and "--no-owner" in dump_argv
    assert list_argv[1:3] == ["--list", str(tmp_path / "hl_general_2026-11-22T1830Z.dump.partial")]
    assert dump_argv[dump_argv.index("--host") + 1] == "db.example.com"
    assert dump_argv[dump_argv.index("--port") + 1] == "6543"
    assert dump_argv[dump_argv.index("--username") + 1] == "backup_user"
    assert dump_argv[dump_argv.index("--dbname") + 1] == "hl_general"
    for argv, kwargs in tools.calls:
        assert "--no-password" in argv and kwargs["stdin"] == subprocess.DEVNULL and kwargs["timeout"] > 0
        assert FAKE_PASSWORD not in " ".join(argv) and "postgresql://" not in " ".join(argv)
        assert kwargs["env"]["PGPASSWORD"] == FAKE_PASSWORD


def test_backup_never_overwrites_an_existing_dump(tools, tmp_path):
    first = backup_database(FAKE_URL, tmp_path, now_utc=NOW).path
    first.write_bytes(b"precious")
    calls = len(tools.calls)
    with pytest.raises(SystemExit, match="already exists"):
        backup_database(FAKE_URL, tmp_path, now_utc=NOW)
    assert first.read_bytes() == b"precious" and len(tools.calls) == calls


@pytest.mark.parametrize("failing", ["pg_dump", "pg_restore"])
def test_a_failed_dump_or_unreadable_dump_leaves_no_file_behind(tools, tmp_path, failing):
    tools.fail[failing] = "boom: something broke"
    with pytest.raises(SystemExit) as exc:
        backup_database(FAKE_URL, tmp_path, now_utc=NOW)
    assert failing in str(exc.value) and "something broke" in str(exc.value) and FAKE_PASSWORD not in str(exc.value)
    assert list(tmp_path.iterdir()) == []


def test_backup_refuses_when_the_drive_has_less_than_one_and_a_half_times_the_database(tools, tmp_path, monkeypatch):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda path: usage(0, 0, int(FAKE_SIZE_BYTES * 1.49)))
    with pytest.raises(SystemExit, match="free space"):
        backup_database(FAKE_URL, tmp_path, now_utc=NOW)
    assert tools.calls == [] and list(tmp_path.iterdir()) == []
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda path: usage(0, 0, int(FAKE_SIZE_BYTES * 1.51)))
    backup_database(FAKE_URL, tmp_path, now_utc=NOW)


# -- restore_database refusals --------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["mm_test", "mm_test_pytest", "research_test", "perp_pairs", "perp_pairs_test",
                                  "hl_general_test"])
def test_restore_refuses_a_deny_listed_database_before_connecting(tools, tmp_path, name):
    dump = tmp_path / "x.dump"
    dump.write_bytes(b"dump")
    with pytest.raises(SystemExit, match="deny-list"):
        restore_database(dump, f"postgresql://u:p@localhost:5432/{name}", replace=name)
    assert tools.calls == []


def test_replace_must_name_the_target_database_before_anything_is_touched(tools, tmp_path):
    dump = tmp_path / "x.dump"
    dump.write_bytes(b"dump")
    with pytest.raises(SystemExit, match=r"--replace must name .*'hl_copy'.*'hl_general'"):
        restore_database(dump, "postgresql://u:p@localhost:5432/hl_copy", replace="hl_general")
    assert tools.calls == []


def test_restore_refuses_a_missing_dump_file(tools, tmp_path):
    with pytest.raises(SystemExit, match="no such file"):
        restore_database(tmp_path / "nope.dump", "postgresql://u:p@localhost:5432/hl_copy")


def test_the_cli_commands_take_their_arguments(monkeypatch, tmp_path, capsys):
    seen = {}
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", "postgresql://u:p@localhost:5432/hl_general")
    monkeypatch.setattr(backup, "backup_database", lambda url, out_dir, *, now_utc: seen.update(
        url=url, out=out_dir) or backup.BackupResult(out_dir / "x.dump", 3 * 1024 ** 2, 1.5, 17))
    main(["backup", "--out", str(tmp_path)])
    assert seen == {"url": "postgresql://u:p@localhost:5432/hl_general", "out": tmp_path}
    assert "3.0 MB" in (out := capsys.readouterr().out) and "pg_dump 17" in out and "PostgreSQL 17 or newer" in out
    monkeypatch.setattr(backup, "restore_database", lambda dump, url, *, replace: seen.update(
        dump=dump, replace=replace))
    main(["restore", "--from", str(tmp_path / "x.dump")])
    assert seen["dump"] == tmp_path / "x.dump" and seen["replace"] is None
    main(["restore", "--from", str(tmp_path / "x.dump"), "--replace", "hl_general"])
    assert seen["replace"] == "hl_general"


# -- the real thing: hl_general_test -> dump -> scratch database ------------------------------------------------

@pytest.fixture
def scratch_url(md_engine):
    """A freshly created empty database on the same server; dropped afterwards. Skips when the role cannot create one."""
    admin = create_engine(md_engine.url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{SCRATCH_DB}"'))
    except DBAPIError as exc:
        admin.dispose()
        pytest.skip(f"CREATE DATABASE is not permitted here: {exc.orig}")
    try:
        yield md_engine.url.set(database=SCRATCH_DB).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
        admin.dispose()


def _frames(source):
    start, end = T0 - 10**6, T0 + 10**6
    return [load(coins, start, end, source=source) for load in (load_bbo, load_trades, load_gaps)
            for coins in (["W", "xyz:NVDA"],)]


def _seeded_dump(md_session, test_url, tmp_path) -> Path:
    _seed(md_session)
    return backup_database(test_url, tmp_path, now_utc=NOW).path


def _runs_in(url: str) -> int | None:
    """Rows in the database's runs table; None if it has none."""
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            if not conn.execute(text("SELECT to_regclass('public.runs') IS NOT NULL")).scalar():
                return None
            return conn.execute(text("SELECT count(*) FROM runs")).scalar()
    finally:
        engine.dispose()


def test_a_backup_restores_into_another_database_with_identical_data(md_session, md_session_factory, test_url,
                                                                     scratch_url, tmp_path):
    dump = _seeded_dump(md_session, test_url, tmp_path)
    assert dump.name == "hl_general_test_2026-11-22T1830Z.dump" and dump.stat().st_size > 0

    restore_database(dump, scratch_url)
    restored = session_factory(scratch_url)
    original_frames = _frames(md_session_factory)
    assert len(original_frames[0]) == 4
    for original, copy in zip(original_frames, _frames(restored)):
        pd.testing.assert_frame_equal(original, copy)
    restored.kw["bind"].dispose()                                       # pooled sessions count as other connections

    with pytest.raises(SystemExit, match="--replace " + SCRATCH_DB):    # the copy now has the schema
        restore_database(dump, scratch_url)
    assert _runs_in(scratch_url) == 2
    restore_database(dump, scratch_url, replace=SCRATCH_DB)
    for original, copy in zip(original_frames, _frames(restored)):
        pd.testing.assert_frame_equal(original, copy)
    restored.kw["bind"].dispose()


def test_replace_is_refused_while_another_connection_uses_the_target_and_drops_nothing(md_session, test_url,
                                                                                       scratch_url, tmp_path):
    dump = _seeded_dump(md_session, test_url, tmp_path)
    restore_database(dump, scratch_url)
    blocker = create_engine(scratch_url, poolclass=NullPool).connect()
    try:
        blocker.execute(text("SELECT 1"))
        with pytest.raises(SystemExit, match=rf"1 other connections to {SCRATCH_DB}; stop the collector"):
            restore_database(dump, scratch_url, replace=SCRATCH_DB)
        assert blocker.execute(text("SELECT count(*) FROM runs")).scalar() == 2      # nothing was dropped
    finally:
        blocker.close()
        blocker.engine.dispose()
    assert _runs_in(scratch_url) == 2


def test_an_existing_but_empty_schema_is_not_dropped_without_replace(md_session, test_url, scratch_url, tmp_path):
    dump = _seeded_dump(md_session, test_url, tmp_path)
    engine = create_engine(scratch_url, poolclass=NullPool)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE public.runs (id int)"))
    engine.dispose()
    with pytest.raises(SystemExit, match="market-data schema"):
        restore_database(dump, scratch_url)
    assert _runs_in(scratch_url) == 0                                   # still there, untouched
