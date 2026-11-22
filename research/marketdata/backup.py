"""`research.cli backup` / `restore`: copy the whole database to a file (an external drive) and into another
machine's PostgreSQL + TimescaleDB.

A dump is `pg_dump --format=custom` (one consistent snapshot: safe while a collector is writing, read-only for the
source). Both tools run as child processes; the password reaches them only through PGPASSWORD in the child's
environment, never on a command line or in a message, and they never prompt (`--no-password`, stdin closed)."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import NullPool

from research import db

DEFAULT_OUT_DIR = Path("backups")
FREE_SPACE_FACTOR = 1.5     # a dump is smaller than the database, but never start one that might not fit
TOOL_TIMEOUT_S = 12 * 3600  # a dump or restore of a few hundred GB; a hung tool must still end
LIST_TIMEOUT_S = 600        # reading a dump's table of contents back


@dataclass(frozen=True)
class BackupResult:
    path: Path
    size_bytes: int
    seconds: float


def find_pg_tool(name: str, server_major: int) -> Path:
    """``pg_dump`` / ``pg_restore`` from PATH, else from the highest ``<ProgramFiles>/PostgreSQL/<major>/bin``
    whose major is at least the server's (an older tool refuses a newer server)."""
    if found := shutil.which(name):
        return Path(found)
    root = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "PostgreSQL"
    majors = sorted((int(d.name) for d in root.glob("[0-9]*") if d.name.isdigit() and int(d.name) >= server_major),
                    reverse=True)
    for major in majors:
        if found := shutil.which(name, path=str(root / str(major) / "bin")):
            return Path(found)
    raise SystemExit(f"{name} for PostgreSQL {server_major} or newer not found: searched PATH and "
                     f"{root}{os.sep}<major>{os.sep}bin (majors found: {majors or 'none'}). Install the "
                     f"PostgreSQL {server_major} command line tools or put their folder on PATH.")


def _server_major_and_size(url: str) -> tuple[int, int]:
    """(server major version, size in bytes of the database ``url`` names): one read-only query."""
    engine = db.make_engine(url, connect_args=db.DB_CONNECT_ARGS, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            version, size = conn.execute(text(
                "SELECT current_setting('server_version_num')::int, pg_database_size(current_database())")).one()
    finally:
        engine.dispose()
    return version // 10_000, size


def _connection_args(parsed: URL) -> list[str]:
    flags = (("--host", parsed.host), ("--port", parsed.port), ("--username", parsed.username))
    return [part for flag, value in flags if value for part in (flag, str(value))] + ["--no-password"]


def _run_tool(argv: list, parsed: URL, timeout_s: int) -> None:
    """Run one PostgreSQL tool; SystemExit with its own error text if it fails or hangs."""
    tool = Path(argv[0]).stem
    env = {**os.environ, "PGCONNECT_TIMEOUT": "10"}
    if parsed.password:
        env["PGPASSWORD"] = parsed.password
    try:
        done = subprocess.run([str(a) for a in argv], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"{tool} did not finish within {timeout_s // 60} minutes and was stopped") from None
    if done.returncode:
        raise SystemExit(f"{tool} failed (exit code {done.returncode}): {done.stderr.strip()[-2000:]}")


def backup_database(url: str, out_dir: Path, *, now_utc: datetime) -> BackupResult:
    """Dump the database in ``url`` to ``out_dir/<db>_<YYYY-MM-DDTHHMM>Z.dump``. The file appears under its final
    name only after `pg_restore --list` has read it back; a failure leaves nothing behind."""
    parsed = make_url(url)
    major, size = _server_major_and_size(url)
    out_dir.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(out_dir).free
    if free < FREE_SPACE_FACTOR * size:
        raise SystemExit(f"not enough free space on the drive of {out_dir}: {free / 1024 ** 3:.1f} GB free, the "
                         f"database is {size / 1024 ** 3:.1f} GB and a backup needs "
                         f"{FREE_SPACE_FACTOR:g}x that to be safe")
    pg_dump, pg_restore = find_pg_tool("pg_dump", major), find_pg_tool("pg_restore", major)
    final = out_dir / f"{parsed.database}_{now_utc.astimezone(timezone.utc):%Y-%m-%dT%H%M}Z.dump"
    partial = final.with_name(final.name + ".partial")
    started = time.monotonic()
    try:
        _run_tool([pg_dump, "--format=custom", "--no-owner", "--file", partial, *_connection_args(parsed),
                   "--dbname", parsed.database], parsed, TOOL_TIMEOUT_S)
        _run_tool([pg_restore, "--list", partial, "--no-password"], parsed, LIST_TIMEOUT_S)
        os.replace(partial, final)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return BackupResult(final, final.stat().st_size, time.monotonic() - started)


def restore_database(dump: Path, url: str, *, replace: bool) -> None:
    """Restore ``dump`` into the existing database ``url`` names, with TimescaleDB's pre/post-restore procedure.
    Refuses a deny-listed database, and one whose ``runs`` table has rows unless ``replace`` (which first drops
    everything in its public schema)."""
    parsed = make_url(url)
    name = parsed.database
    if not name or name in db.DENIED_DATABASES:
        raise SystemExit(f"refusing to restore into database {name!r}: it is on the deny-list "
                         f"{sorted(db.DENIED_DATABASES)} or names no database")
    if not dump.is_file():
        raise SystemExit(f"no such file: {dump}")
    major, _ = _server_major_and_size(url)   # also proves the target database exists and is reachable
    pg_restore = find_pg_tool("pg_restore", major)
    engine = db.make_engine(url, connect_args=db.DB_CONNECT_ARGS, poolclass=NullPool)   # fresh session per step
    try:
        with engine.begin() as conn:
            has_runs = conn.execute(text("SELECT to_regclass('public.runs') IS NOT NULL")).scalar()
            if has_runs and not replace and conn.execute(text("SELECT EXISTS (SELECT 1 FROM public.runs)")).scalar():
                raise SystemExit(f"database {name!r} already holds collected data; restoring would mix two "
                                 "databases. Use --replace to wipe it first.")
        if has_runs:
            with engine.begin() as conn:
                conn.execute(text("DROP EXTENSION IF EXISTS timescaledb CASCADE"))
                conn.execute(text("DROP SCHEMA public CASCADE"))
                conn.execute(text("CREATE SCHEMA public"))
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
            conn.execute(text("SELECT timescaledb_pre_restore()"))
        try:
            _run_tool([pg_restore, "--no-owner", *_connection_args(parsed), "--dbname", name, dump], parsed,
                      TOOL_TIMEOUT_S)
        finally:
            with engine.begin() as conn:
                conn.execute(text("SELECT timescaledb_post_restore()"))
    finally:
        engine.dispose()


def add_backup_parser(subparsers) -> None:
    p = subparsers.add_parser("backup", help="copy the whole database (MARKET_DATA_DATABASE_URL) to one dump file "
                                             "for another machine; read-only for the database")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, metavar="DIR",
                   help=f"folder for the dump, e.g. an external drive (default {DEFAULT_OUT_DIR}/)")
    p.set_defaults(func=run_backup)


def run_backup(args) -> None:
    result = backup_database(db.database_url(), args.out, now_utc=datetime.now(timezone.utc))
    print(f"wrote {result.path}  {result.size_bytes / 1024 ** 2:,.1f} MB  in {result.seconds:,.0f} s")


def add_restore_parser(subparsers) -> None:
    p = subparsers.add_parser("restore", help="restore a backup file into the existing, empty database in "
                                              "MARKET_DATA_DATABASE_URL (createdb it first)")
    p.add_argument("--from", dest="dump", type=Path, required=True, metavar="FILE", help="the .dump file")
    p.add_argument("--replace", action="store_true",
                   help="wipe a database that already holds data first (default: refuse)")
    p.set_defaults(func=run_restore)


def run_restore(args) -> None:
    restore_database(args.dump, db.database_url(), replace=args.replace)
    print(f"restored {args.dump}")
