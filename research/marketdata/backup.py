"""`research.cli backup` / `restore`: copy the whole database to a file (an external drive) and into another
machine's PostgreSQL + TimescaleDB.

A dump is `pg_dump --format=custom` (one consistent snapshot: safe while a collector is writing, read-only for the
source). Both tools run as child processes; the password reaches them only through PGPASSWORD in the child's
environment, never on a command line or in a message, and they never prompt (`--no-password`, stdin closed)."""

from __future__ import annotations

import argparse
import glob
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.engine import Connection as SqlConnection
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
    pg_dump_major: int | None   # the version of the tool that wrote it: the other machine needs at least this


def _major_reported_by(tool: str) -> int | None:
    """The major version a tool says it is (`pg_dump (PostgreSQL) 17.6`); None if it will not say."""
    try:
        done = subprocess.run([tool, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = re.search(r"\) (\d+)", done.stdout)
    return int(found.group(1)) if found else None


def _install_patterns() -> list[str]:
    """Where installers put the PostgreSQL tools, ``{major}`` standing for the major version."""
    if os.name == "nt":
        return [os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "PostgreSQL", "{major}", "bin")]
    return ["/opt/homebrew/opt/postgresql@{major}/bin", "/usr/local/opt/postgresql@{major}/bin",   # Homebrew
            "/Applications/Postgres.app/Contents/Versions/{major}/bin",
            "/Library/PostgreSQL/{major}/bin",                                                     # EDB, macOS
            "/usr/lib/postgresql/{major}/bin", "/usr/pgsql-{major}/bin"]                           # Debian, Red Hat


def find_pg_tool(name: str, server_major: int) -> Path:
    """``pg_dump`` / ``pg_restore`` of the server's major version, else of the lowest newer one. Never a newer one
    when the server's is installed: a dump from a newer pg_dump may not restore on the PostgreSQL 17 of another
    machine, and an older tool refuses the server. Looks on PATH (asking the tool its version) and in the
    folders PostgreSQL's installers use (``_install_patterns``)."""
    candidates: dict[int, Path] = {}
    patterns = _install_patterns()
    for pattern in reversed(patterns):   # the first pattern wins a tie
        for bin_dir in glob.glob(pattern.format(major="[0-9]*")):
            major = re.fullmatch(re.escape(pattern).replace(r"\{major\}", r"(\d+)"), bin_dir)
            if major and (found := shutil.which(name, path=bin_dir)):
                candidates[int(major.group(1))] = Path(found)
    on_path = shutil.which(name)
    path_major = _major_reported_by(on_path) if on_path else None
    if on_path and path_major is not None:
        candidates[path_major] = Path(on_path)   # PATH is the user's own choice: it wins a tie
    usable = [major for major in candidates if major >= server_major]
    if usable:
        return candidates[min(usable)]
    raise SystemExit(f"{name} for PostgreSQL {server_major} or newer not found: searched PATH "
                     f"({f'found major {path_major}' if path_major is not None else 'not found'}) and "
                     f"{', '.join(p.format(major='<major>') for p in patterns)} (majors with {name}: {sorted(candidates) or 'none'}). "
                     f"Install the PostgreSQL {server_major} command line tools or put their folder on PATH.")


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
    """The database as the tools take it: the whole URL, so ``sslmode`` and other parameters count here too, but
    without the password (``_run_tool`` passes that in the environment)."""
    if "sslpassword" in parsed.query:
        raise SystemExit("the database URL has an sslpassword, which the PostgreSQL tools only take on their command "
                         "line, where every user of this machine can read it; use a client key without a password")
    url = URL.create("postgresql", parsed.username, host=parsed.host, port=parsed.port, database=parsed.database,
                     query=parsed.query)       # URL.set(password=None) would keep the password
    address, question_mark, query = url.difference_update_query(["password"]).render_as_string().partition("?")
    return ["--dbname", address + question_mark + query.replace("+", "%20"), "--no-password"]   # libpq keeps a "+"


def _password(parsed: URL) -> str | None:
    in_query = parsed.query.get("password")
    return in_query if isinstance(in_query, str) else parsed.password


def _run_tool(argv: list, parsed: URL, timeout_s: int) -> str:
    """Run one PostgreSQL tool and return its stdout; SystemExit with its own error text if it fails or hangs."""
    tool = Path(argv[0]).stem
    env = {**os.environ, "PGCONNECT_TIMEOUT": "10"}
    if password := _password(parsed):
        env["PGPASSWORD"] = password
    try:
        done = subprocess.run([str(a) for a in argv], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"{tool} did not finish within {timeout_s // 60} minutes and was stopped") from None
    if done.returncode:
        raise SystemExit(f"{tool} failed (exit code {done.returncode}): {done.stderr.strip()[-2000:]}")
    return done.stdout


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
    final = out_dir / f"{parsed.database}_{now_utc.astimezone(UTC):%Y-%m-%dT%H%M}Z.dump"
    if final.exists():
        raise SystemExit(f"{final} already exists (backups are named by the minute); not overwriting it")
    partial = final.with_name(final.name + ".partial")
    started = time.monotonic()
    try:
        _run_tool([pg_dump, "--format=custom", "--no-owner", "--file", partial, *_connection_args(parsed)],
                  parsed, TOOL_TIMEOUT_S)
        contents = _run_tool([pg_restore, "--list", partial, "--no-password"], parsed, LIST_TIMEOUT_S)
        os.replace(partial, final)
    except BaseException:
        try:
            partial.unlink(missing_ok=True)
        except OSError as exc:      # Windows: a tool that was just stopped can still hold it; keep the real error
            print(f"could not delete the unfinished {partial} ({exc}); delete it by hand", file=sys.stderr)
        raise
    written_by = re.search(r"Dumped by pg_dump version: (\d+)", contents)
    return BackupResult(final, final.stat().st_size, time.monotonic() - started,
                        int(written_by.group(1)) if written_by else None)


def delete_old_backups(newest: Path, keep: int) -> list[Path]:
    """Delete all but the ``keep`` newest dumps of the same database in ``newest``'s folder; the deleted ones. Goes
    by the time in the file names, and touches only files named like a backup, finished or not."""
    if keep < 1:
        raise ValueError(f"keep must be at least 1, got {keep}")
    stamp = re.compile(r"_\d{4}-\d{2}-\d{2}T\d{4}Z\.dump")
    database = newest.name[:-len("_YYYY-MM-DDTHHMMZ.dump")]
    dumps = sorted((p for p in newest.parent.iterdir()
                    if p.name.startswith(database) and stamp.fullmatch(p.name[len(database):])), key=lambda p: p.name)
    others = [p for p in dumps if p != newest]      # a file from a clock that ran ahead must not push out the new one
    old = others[:max(len(others) - (keep - 1), 0)]
    # Collected data only grows. A much smaller dump means the database was wiped or replaced: keep the old ones.
    if any(newest.stat().st_size < path.stat().st_size / 2 for path in old):
        raise SystemExit(f"{newest} is less than half the size of an older backup: is the data still in the database? "
                         f"No old backup was deleted. If this is right, move the old ones out of {newest.parent}")
    for path in newest.parent.glob("*.dump.partial"):       # left behind by a backup that was killed, e.g. by a reboot
        if path.name.startswith(database) and stamp.fullmatch(path.name[len(database):-len(".partial")]):
            path.unlink()
    for path in old:
        path.unlink()
    return old


def _refuse_if_in_use(conn: SqlConnection, name: str) -> None:
    conn.execute(text("SELECT pg_stat_clear_snapshot()"))      # else a second look repeats the first answer
    # client backends only: TimescaleDB's own background workers are always connected to its database
    others = conn.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                               "AND pid <> pg_backend_pid() AND backend_type = 'client backend'")).scalar()
    if others:
        raise SystemExit(f"{others} other connections to {name}; stop the collector and anything else using it first")


def _timescaledb_version_of(dump: Path, pg_restore: Path, parsed: URL) -> str | None:
    """The TimescaleDB version in the dump's own metadata table; None for a dump without one."""
    metadata = _run_tool([pg_restore, "--data-only", "--table=metadata", "--file=-", dump], parsed, TOOL_TIMEOUT_S)
    found = re.search(r"^timescaledb_version\t(\S+)", metadata, re.MULTILINE)
    return found and found.group(1)


def restore_database(dump: Path, url: str, *, replace: str | None = None) -> None:
    """Restore ``dump`` into the existing database ``url`` names, with TimescaleDB's pre/post-restore procedure.
    Refuses a deny-listed database and one that already has the market-data schema (a ``runs`` table), unless
    ``replace`` names the target database: then, and only if no other connection is using it, everything in its
    public schema is dropped first. Nothing is dropped without ``replace``."""
    parsed = make_url(url)
    name = parsed.database
    if not name:
        raise SystemExit("refusing to restore: the database URL names no database")
    db.refuse_denied_database(name, "restore into")
    if replace is not None and replace != name:
        raise SystemExit(f"--replace must name the database it wipes, which is {name!r} (from "
                         f"{db.MARKET_DB_ENV}), got {replace!r}")
    if not dump.is_file():
        raise SystemExit(f"no such file: {dump}")
    major, _ = _server_major_and_size(url)   # also proves the target database exists and is reachable
    pg_restore = find_pg_tool("pg_restore", major)
    dumped = _timescaledb_version_of(dump, pg_restore, parsed)
    engine = db.make_engine(url, connect_args=db.DB_CONNECT_ARGS, poolclass=NullPool)   # fresh session per step
    try:
        with engine.begin() as conn:
            has_schema = conn.execute(text("SELECT to_regclass('public.runs') IS NOT NULL")).scalar()
            if has_schema and replace is None:
                raise SystemExit(f"database {name!r} already has the market-data schema (a runs table); restoring "
                                 f"would mix two databases. To wipe it first: --replace {name}")
            # without a wipe, an extension that is already there stays; else the server's default version is created
            version = "default_version" if has_schema else "coalesce(installed_version, default_version)"
            offered = conn.execute(text(f"SELECT {version} FROM pg_available_extensions WHERE name = 'timescaledb'")).scalar()
            if dumped and dumped != offered:
                raise SystemExit(f"{dump.name} was made with TimescaleDB {dumped} and restores only onto exactly that version; "
                                 f"this server has {offered or 'none'}. Nothing was changed")
            if replace is not None:
                _refuse_if_in_use(conn, name)
            if has_schema:
                # Whoever connects from here on cannot write any more, and whoever did just before is seen.
                tables = conn.execute(text("SELECT string_agg(format('public.%I', tablename), ', ') FROM pg_tables "
                                           "WHERE schemaname = 'public'")).scalar()
                conn.execute(text("SET LOCAL lock_timeout = '30s'"))
                conn.execute(text(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE"))
                _refuse_if_in_use(conn, name)
                conn.execute(text("DROP EXTENSION IF EXISTS timescaledb CASCADE"))
                conn.execute(text("DROP SCHEMA public CASCADE"))
                conn.execute(text("CREATE SCHEMA public"))
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
            conn.execute(text("SELECT timescaledb_pre_restore()"))
        try:
            _run_tool([pg_restore, "--no-owner", *_connection_args(parsed), dump], parsed,
                      TOOL_TIMEOUT_S)
        finally:
            with engine.begin() as conn:
                conn.execute(text("SELECT timescaledb_post_restore()"))
    finally:
        engine.dispose()


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def add_backup_parser(subparsers) -> None:
    p = subparsers.add_parser("backup", help="copy the whole database (MARKET_DATA_DATABASE_URL) to one dump file "
                                             "for another machine; read-only for the database")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, metavar="DIR",
                   help=f"folder for the dump, e.g. an external drive (default {DEFAULT_OUT_DIR}/)")
    p.add_argument("--keep", type=_positive_int, metavar="N",
                   help="after a good backup, delete all but the N newest dumps of this database in DIR (default: keep all)")
    p.set_defaults(func=run_backup)


def run_backup(args) -> None:
    result = backup_database(db.database_url(), args.out, now_utc=datetime.now(UTC))
    needs = f"  made by pg_dump {result.pg_dump_major}: restore needs PostgreSQL {result.pg_dump_major} or newer" \
        if result.pg_dump_major else ""
    print(f"wrote {result.path}  {result.size_bytes / 1024 ** 2:,.1f} MB  in {result.seconds:,.0f} s{needs}")
    if args.keep is not None:
        for path in delete_old_backups(result.path, args.keep):
            print(f"deleted the older {path}")


def add_restore_parser(subparsers) -> None:
    p = subparsers.add_parser("restore", help="restore a backup file into the existing, empty database in "
                                              "MARKET_DATA_DATABASE_URL (createdb it first)")
    p.add_argument("--from", dest="dump", type=Path, required=True, metavar="FILE", help="the .dump file")
    p.add_argument("--replace", metavar="DATABASE",
                   help="wipe the target database first when it already has the market-data schema; give its name "
                        "(as in MARKET_DATA_DATABASE_URL) to confirm. Refused while anything else is connected to it")
    p.set_defaults(func=run_restore)


def run_restore(args) -> None:
    restore_database(args.dump, db.database_url(), replace=args.replace)
    print(f"restored {args.dump}")
