"""The read-only viewing commands: `inventory` (what the database holds), `watch` (live dashboard of a
running collector, drawn from its status file) and `status-page` (the same file as a web page for a phone).
None of them starts a collector, so they never take its instance lock."""

from __future__ import annotations

import functools
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

from research import db
from research.cli_types import number
from research.marketdata import status_page
from research.marketdata.dashboard import (
    FOOTER_ROWS,
    HEADER_ROWS,
    RemoteFrame,
    TerminalDashboard,
    dashboard_supported,
    glyphs_for,
    render,
)
from research.marketdata.inventory import InventoryView, make_loader, print_plain, run_viewer
from research.marketdata.stablecoins import QuoteInfo
from research.marketdata.status_file import DEFAULT_PATH as DEFAULT_STATUS_FILE
from research.marketdata.status_file import CollectorSnapshot, Extras, parse_status, status_age_s
from research.marketdata.terminal import key_input, read_key, terminal_size

# The status page retries a failed bind this often (Tailscale's address appears only once it is up).
STATUS_PAGE_RETRY_S = 30.0
WATCH_POLL_S = 0.2
_QUIT_KEYS = ("q", "Q", "\x1b", "\x03")


def _add_status_file_flag(p) -> None:
    p.add_argument("--status-file", default=DEFAULT_STATUS_FILE, metavar="PATH",
                   help=f"the collector's --status-file (default {DEFAULT_STATUS_FILE})")


# -- inventory ------------------------------------------------------------------------------------

def add_inventory_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "inventory", help="show what market data is in MARKET_DATA_DATABASE_URL (per coin: how much, when)")
    p.set_defaults(func=run_inventory)


def run_inventory(args) -> None:
    """Read-only overview of the market-data database; safe to run while a collector runs."""
    loader = make_loader(db.database_url(), db.DB_CONNECT_ARGS)
    if not dashboard_supported(sys.stdout):
        print_plain(loader, sys.stdout)
        return
    try:
        with key_input(sys.stdout):
            run_viewer(InventoryView(loader), stream=sys.stdout, key_source=read_key,
                       size=functools.partial(terminal_size, (120, 40)), glyphs=glyphs_for(sys.stdout), color=True)
    except KeyboardInterrupt:
        pass


# -- watch ----------------------------------------------------------------------------------------

def add_watch_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "watch", help="live dashboard of a running collector, read from its status file "
                      "(works over SSH; the collector need not show a dashboard)")
    _add_status_file_flag(p)
    p.set_defaults(func=run_watch)


class StatusWatcher:
    """Callable for ``TerminalDashboard.tick``: the latest ``RemoteFrame`` from the status file, or a
    message string. The file is parsed again only when its bytes changed; a missing or half-written
    file keeps the previous good frame (or a message) and is simply read again later."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self._clock = clock
        self._raw: bytes | None = None
        self._doc: dict = {}                  # the last good file, and what it says
        self._parsed: tuple[CollectorSnapshot, QuoteInfo, Extras] | None = None
        self._message = "no status file yet"

    def __call__(self) -> RemoteFrame | str:
        try:
            raw = self.path.read_bytes()
        except OSError:
            raw = None
        if raw is None:
            if self._parsed is None:
                self._message = (f"status file {self.path} unreadable, retrying" if self.path.exists()
                                 else f"no status file yet ({self.path}): is the collector running?")
        elif raw != self._raw:
            self._raw = raw
            try:
                doc = json.loads(raw)
                self._parsed, self._doc = parse_status(doc), doc
            except ValueError as exc:    # half-written, or not a status file: keep the last good frame
                if self._parsed is None:
                    self._message = f"{self.path}: {exc}; waiting"
        if self._parsed is None:
            return self._message
        snap, quotes, extras = self._parsed
        return RemoteFrame(snap, quotes, extras, status_age_s(self._doc, self._clock()))


def run_watch(args, *, stream=None, key_source: Callable[[], str | None] = read_key,
              size: Callable[[], tuple[int, int]] | None = None,
              source: Callable[[], RemoteFrame | str] | None = None,
              sleep: Callable[[float], None] = time.sleep) -> int:
    """Draw the collector's dashboard from its status file until q/Esc/Ctrl+C. Keys are polled every
    ``WATCH_POLL_S``; the file is read and the screen redrawn about once a second. Not a terminal:
    print one plain frame and return (exit code 1 if there is no readable status file)."""
    stream = stream or sys.stdout
    source = source or StatusWatcher(args.status_file or DEFAULT_STATUS_FILE)
    if not dashboard_supported(stream):
        frame = source()
        if isinstance(frame, str):
            print(frame, file=stream)
            return 1
        lines = render(frame.snap, frame.extras, width=terminal_size((120, 40))[0],
                       height=len(frame.snap.coins) + HEADER_ROWS + FOOTER_ROWS, color=False,
                       glyphs=glyphs_for(stream), quotes=frame.quotes, age_s=frame.age_s, remote=True)
        print("\n".join(line.rstrip() for line in lines), file=stream)
        return 0
    quit_requested = False

    def keys() -> str | None:
        nonlocal quit_requested
        key = key_source()
        if key in _QUIT_KEYS:
            quit_requested = True
            return None
        return key

    inventory = InventoryView(make_loader(os.environ.get(db.MARKET_DB_ENV), db.DB_CONNECT_ARGS))
    dash = TerminalDashboard(None, stream=stream, key_source=keys, size=size, inventory=inventory)
    try:
        while not quit_requested:
            dash.tick(source)
            if not quit_requested:
                sleep(WATCH_POLL_S)
    except KeyboardInterrupt:
        pass
    finally:
        dash.close()
    return 0


# -- status-page ----------------------------------------------------------------------------------

def add_status_page_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "status-page", help="read-only web page of the collector's status file for a phone browser "
                            "(loopback or Tailscale address only)")
    p.add_argument("--host", default=status_page.DEFAULT_HOST,
                   help="address to listen on: 127.0.0.1/::1/localhost or a Tailscale 100.64.0.0/10 "
                        f"address; anything else is refused (default {status_page.DEFAULT_HOST})")
    p.add_argument("--port", type=number(int, lo=1, hi=65535), default=status_page.DEFAULT_PORT,
                   help=f"TCP port (default {status_page.DEFAULT_PORT})")
    _add_status_file_flag(p)
    p.set_defaults(func=run_status_page)


def run_status_page(args, *, sleep: Callable[[float], None] = time.sleep,
                    retry_s: float = STATUS_PAGE_RETRY_S) -> int:
    """Serve the page until Ctrl+C. A host that is not loopback/Tailscale is refused at once (exit
    code 2, message on stderr). A failed bind (at boot the Tailscale address does not exist until
    Tailscale is up; or the port is taken) is retried every ``retry_s`` seconds forever, each
    distinct error reported once on stderr -- a scheduled task that exits might not be restarted."""
    if not status_page.allowed_bind(args.host):
        print(f"refusing to listen on {args.host!r}: the status page is only for this machine or "
              f"your Tailscale network. Use 127.0.0.1 (default) or this machine's Tailscale "
              f"address (100.x.y.z, see `tailscale ip -4`).", file=sys.stderr)
        return 2
    reported: tuple | None = None
    try:
        while True:
            try:
                srv = status_page.make_server(args.host, args.port, args.status_file)
                break
            except OSError as exc:
                key = (exc.errno, str(exc))
                if key != reported:
                    reported = key
                    print(f"cannot listen on {args.host}:{args.port}: {exc}; retrying every "
                          f"{retry_s:g} s (is Tailscale up? is the port free?)", file=sys.stderr, flush=True)
                sleep(retry_s)
    except KeyboardInterrupt:
        return 0
    if reported is not None:
        print(f"listening on {args.host}:{args.port} now", file=sys.stderr, flush=True)
    status_page.serve_server(srv)
    return 0
