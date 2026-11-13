"""Read-only status page of a headless collector, for a phone browser over Tailscale.

``serve`` answers ``GET``/``HEAD`` on ``/`` (a small self-contained HTML page that refreshes itself every
10 s: no scripts, no external resources) and ``/status.json`` (the collector's status file). The file
is read on every request; the collector writes it, this process never writes anything.

Reachability is the point: the page must be visible only on this machine or on the Tailscale interface
(a private WireGuard network), never on the LAN or the internet. ``allowed_bind`` is the allow-list
(loopback, ``localhost``, IPv4 in 100.64.0.0/10) and ``make_server`` refuses any other host before it
binds a socket. There is no wildcard bind and no way to turn the check off.

No database access, no network client.
"""

from __future__ import annotations

import collections
import html as _html
import ipaddress
import json
import math
import logging
import os
import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from research.marketdata.collector import CollectorSnapshot
from research.marketdata.dashboard import RATE_WINDOW_S, STALE_S, _usdc_mid, fmt_duration, fmt_price
from research.marketdata.stablecoins import is_spot
from research.marketdata.status_file import (
    DEFAULT_PATH, STALE_AFTER_S, extras_from_json, read_status_file, snapshot_from_json,
)
from research.marketdata.units import PX_SCALE

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
REFRESH_S = 10
EVENT_LINES = 5
REQUEST_TIMEOUT_S = 10.0         # a stalled client must not hold a thread forever
MAX_DRAIN_BYTES = 64 * 1024      # request body read (and discarded) before a 405
_TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")   # CGNAT range Tailscale assigns from


# -- who may be bound to -----------------------------------------------------------------------------

def allowed_bind(host: str) -> bool:
    """True for ``localhost``, an IPv4/IPv6 loopback address, or an IPv4 address in 100.64.0.0/10
    (Tailscale). Everything else (``0.0.0.0``, ``::``, LAN and public addresses, other host names,
    IPv4-mapped IPv6) is False."""
    if host.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return ip == ipaddress.IPv6Address("::1")
    return ip.is_loopback or ip in _TAILSCALE_V4


# -- bbo/s (the file holds counters, not rates) -------------------------------------------------------

class RateTracker:
    """bbo/s per coin over at least the last ``window_s`` seconds of the COLLECTOR's clock
    (``snap.now_ms``), built from the snapshots the page has seen (the baseline is the newest point
    at or beyond the window, so a page that refreshes every ``window_s`` still has one; the first
    request has none and gets ``{}``). Bounded: a stale file that is read again and again
    replaces its own newest point instead of adding one."""

    def __init__(self, window_s: float = RATE_WINDOW_S) -> None:
        self.window_s = window_s
        self._history: collections.deque[tuple[float, dict[str, int]]] = collections.deque()
        self._run_id: int | None = None
        self._lock = threading.Lock()

    def update(self, snap: CollectorSnapshot) -> dict[str, float]:
        now = snap.now_ms / 1000
        counts = {c.coin: c.bbo_count for c in snap.coins}
        with self._lock:
            h = self._history
            if h and (now < h[-1][0] or snap.run_id != self._run_id
                      or any(n < h[-1][1].get(coin, 0) for coin, n in counts.items())):
                h.clear()          # the collector restarted: its counters start again, so show "-" not 0
            self._run_id = snap.run_id
            if h and now <= h[-1][0]:
                h[-1] = (h[-1][0], counts)
            else:
                h.append((now, counts))
            # Keep the newest point that is at least window_s old (the baseline), drop older ones:
            # a page refreshed every ~10 s must still find its previous point, never evict it.
            while len(h) > 1 and now - h[1][0] >= self.window_s:
                h.popleft()
            then, old = h[0]
        span = now - then
        if span <= 0:
            return {}
        # a coin that was not in the baseline has no rate yet ("-"), not a spike from zero
        return {coin: max(0.0, (n - old[coin]) / span) for coin, n in counts.items() if coin in old}


# -- HTML --------------------------------------------------------------------------------------------

_CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1b1f23;--dim:#6a737d;--line:#d8dee4;--card:#f6f8fa;
--green:#1a7f37;--yellow:#9a6700;--red:#cf222e;--cyan:#0969da}
@media(prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--dim:#8b949e;--line:#30363d;
--card:#161b22;--green:#3fb950;--yellow:#d29922;--red:#f85149;--cyan:#58a6ff}}
*{box-sizing:border-box}
body{margin:0;padding:12px 16px;background:var(--bg);color:var(--fg);
font:15px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
h1{font-size:17px;margin:0 0 8px}
.state{padding:10px 12px;border-radius:8px;border:2px solid var(--line);font-weight:700;font-size:18px}
.st-green{border-color:var(--green);color:var(--green)}
.st-yellow{border-color:var(--yellow);color:var(--yellow)}
.st-red{border-color:var(--red);color:var(--red)}
.state small{display:block;font-weight:400;font-size:13px;color:var(--fg)}
.bar{height:8px;background:var(--line);border-radius:4px;margin:8px 0}
.bar i{display:block;height:100%;background:var(--green);border-radius:4px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin:12px 0}
.card{background:var(--card);border-radius:8px;padding:8px 10px}
.card b{display:block;font-size:12px;font-weight:600;color:var(--dim);text-transform:uppercase}
.card span{display:block;overflow-wrap:anywhere}
.g{color:var(--green)}.y{color:var(--yellow)}.r{color:var(--red)}.c{color:var(--cyan)}.d{color:var(--dim)}
.wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
table{border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap}
th,td{padding:4px 8px;text-align:right;border-bottom:1px solid var(--line)}
th{position:sticky;top:0;background:var(--bg);color:var(--dim);font-weight:600}
th:first-child,td:first-child{text-align:left;position:sticky;left:0;background:var(--bg)}
ul{margin:4px 0;padding-left:18px;font-size:13px}
footer{margin:12px 0;font-size:12px;color:var(--dim)}
"""


def _e(value: Any) -> str:
    return _html.escape(str(value), quote=True)


def _page(body: str, title: str = "hl collector") -> str:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta http-equiv="refresh" content="{REFRESH_S}">'
            f'<title>{_e(title)}</title><style>{_CSS}</style></head><body>{body}</body></html>')


def _message_page(message: str, style: str = "st-yellow") -> str:
    return _page(f'<h1>hl collector</h1><div class="state {style}">{_e(message)}</div>'
                 f'<footer>read-only; refreshes every {REFRESH_S} s</footer>')


def _card(label: str, value: str, cls: str = "") -> str:
    attr = f' class="{cls}"' if cls else ""
    return f'<div class="card"><b>{_e(label)}</b><span{attr}>{value}</span></div>'


def _state(snap: CollectorSnapshot, age_s: float | None) -> tuple[str, str, str]:
    """(label, css class, detail) of the collector."""
    if age_s is None or not math.isfinite(age_s):
        return "STALE", "st-red", "status time unknown: the status file has no valid write time"
    if age_s > STALE_AFTER_S:
        return (f"STALE {fmt_duration(age_s)}", "st-red",
                f"status file last written {fmt_duration(age_s)} ago: the collector is not running "
                f"(or its status file is not being updated)")
    if snap.connected:
        return "RUNNING", "st-green", ""
    if snap.down_since_ms is not None:
        return "RECONNECTING", "st-red", f"websocket down for {fmt_duration((snap.now_ms - snap.down_since_ms) / 1000)}"
    return "STARTING", "st-yellow", "waiting for the websocket"


def _fmt_rate(rate: float | None) -> str:
    return "-" if rate is None else f"{rate:.1f}"


def render_status_html(status: dict | None, age_s: float | None,
                       rates: dict[str, float] | None = None) -> str:
    """The whole page for one status document (``None``: no file yet) whose age is ``age_s``.
    ``rates`` (coin -> bbo/s) adds a bbo/s column when given ("-" for a coin without a rate yet).
    ``age_s`` None with a document means the write time is unknown: shown as STALE. Pure: no clock, no I/O. Every piece of
    text from the document is HTML-escaped."""
    if status is None:
        return _message_page("no status file yet: is the collector running?")
    try:
        snap, quotes = snapshot_from_json(status)
        extras = extras_from_json(status)
    except (KeyError, TypeError, ValueError, IndexError):
        return _message_page("not a collector status file; waiting", "st-red")

    label, style, detail = _state(snap, age_s)
    run = f"run {snap.run_id}" if snap.run_id is not None else "run -"
    out = [f'<h1>hl collector &middot; {_e(run)}</h1>',
           f'<div class="state {style}">{_e(label)}'
           + (f'<small>{_e(detail)}</small>' if detail else "") + "</div>"]

    frac = min(1.0, snap.elapsed_s / snap.duration_s) if snap.duration_s > 0 else 0.0
    out.append(f'<div class="bar"><i style="width:{frac * 100:.0f}%"></i></div>')
    out.append(f'<div class="d">elapsed {_e(fmt_duration(snap.elapsed_s))} / '
               f'{_e(fmt_duration(snap.duration_s))} &middot; {frac * 100:.0f}%</div>')

    now_s = snap.now_ms / 1000
    if snap.connected:
        up = fmt_duration(now_s - snap.connected_since_ms / 1000) if snap.connected_since_ms else "-"
        conn = _card("websocket", f"connected {_e(up)}", "g")
    elif snap.down_since_ms is not None:
        conn = _card("websocket", f"DOWN for {_e(fmt_duration(now_s - snap.down_since_ms / 1000))}", "r")
    else:
        conn = _card("websocket", "connecting", "y")
    w = snap.writer
    written = w.get("written", {})
    if not w.get("alive", True):
        db = _card("database", "WRITER DEAD", "r")
    elif w.get("quarantined", 0):
        db = _card("database", f"{int(w['quarantined']):,} rows quarantined", "r")
    elif w.get("failed_attempts", 0):
        db = _card("database", f"{int(w['failed_attempts']):,} failed writes (retried)", "y")
    else:
        db = _card("database", "ok", "g")
    queued = int(w.get("queued", 0))
    n_err = extras.errors
    outages = snap.outages + (1 if snap.down_since_ms is not None else 0)
    cards = [
        conn,
        _card("reconnects / outages",
              f"{snap.reconnects} / {snap.outages} (total {_e(fmt_duration(snap.outage_ms / 1000))})",
              "y" if snap.outages else ""),
        db,
        _card("rows written", f"{int(written.get('bbo', 0)):,} bbo<br>{int(written.get('trades', 0)):,} trades"),
        _card("queue", f"{queued:,}", "y" if queued > 10_000 else ""),
        _card("errors", f"{n_err} errors &middot; {outages} outages", "r" if n_err else ""),
        _card("collector cpu / mem",
              (f"{extras.cpu_pct:.1f}%" if extras.cpu_pct is not None else "-") + " / "
              + (f"{extras.rss_mb:.0f} MB" if extras.rss_mb is not None else "-")),
    ]
    if snap.disk_free_gb is not None:
        cards.append(_card("disk free", f"{snap.disk_free_gb:.0f} GB",
                           "r" if snap.disk_free_gb < 5 else "y" if snap.disk_free_gb < 20 else ""))
    if snap.dropped_unattributed:
        cards.append(_card("dropped", f"{snap.dropped_unattributed:,}", "y"))
    if snap.malformed:
        cards.append(_card("unparseable msgs", f"{snap.malformed:,}", "y"))
    out.append('<div class="grid">' + "".join(cards) + "</div>")

    out.append(_coin_table(snap, quotes, rates))

    out.append("<h1>recent warnings and errors</h1>")
    if extras.events:
        out.append("<ul>" + "".join(
            f'<li><span class="d">{_e(stamp)}</span> '
            f'<span class="{"r" if level >= logging.ERROR else "y"}">{_e(logging.getLevelName(level)[:5])}</span> '
            f'{_e(msg)}</li>' for stamp, level, msg in extras.events[-EVENT_LINES:]) + "</ul>")
    else:
        out.append('<div class="d">none</div>')
    age = "" if age_s is None or not math.isfinite(age_s) else f" &middot; file age {_e(fmt_duration(age_s))}"
    out.append(f'<footer>read-only &middot; refreshes every {REFRESH_S} s{age}</footer>')
    return _page("".join(out), f"hl collector {label}")


def _coin_table(snap: CollectorSnapshot, quotes, rates: dict[str, float] | None) -> str:
    labels = quotes.labels if quotes is not None else {}
    by_coin = {c.coin: c for c in snap.coins}
    convert = bool(quotes is not None and quotes.pair_of)
    head = ["coin"] + (["stable"] if convert else []) + ["bid", "ask", "spread bp", "mid"]
    head += ["mid USDC"] if convert else []
    head += (["bbo/s"] if rates is not None else []) + ["bbo", "trades", "last"]
    rows = ["<tr>" + "".join(f"<th>{_e(h)}</th>" for h in head) + "</tr>"]
    ordered = ([c for c in snap.coins if not is_spot(c.coin)]      # stablecoin pairs last, as the dashboard
               + [c for c in snap.coins if is_spot(c.coin)])
    for c in ordered:
        age = None if c.last_msg_ms is None else (snap.now_ms - c.last_msg_ms) / 1000
        health = "r" if not snap.connected else "y" if age is None or age > STALE_S else "g"
        b = c.bbo
        bid, ask = (b.bid_px, b.ask_px) if b else (None, None)
        if bid is not None and ask is not None and bid + ask > 0:
            spread = f"{(ask - bid) / ((bid + ask) / 2) * 1e4:.1f}"
            mid = fmt_price((bid + ask) // 2)
            usdc = _usdc_mid(c.coin, (bid + ask) / 2 / PX_SCALE, quotes, by_coin)
        else:
            spread = mid = usdc = "-"
        stable = (quotes.stable_of.get(c.coin) if quotes is not None else None) or (
            "USDC" if c.coin in labels else "-")
        cells = [f'<td><span class="{health}">&#9679;</span> {_e(labels.get(c.coin, c.coin))}</td>']
        if convert:
            cells.append(f'<td class="{"d" if stable in ("USDC", "-") else "c"}">{_e(stable)}</td>')
        cells += [f"<td>{_e(fmt_price(bid))}</td>", f"<td>{_e(fmt_price(ask))}</td>",
                  f"<td>{_e(spread)}</td>", f"<td>{_e(mid)}</td>"]
        if convert:
            cells.append(f"<td>{_e(usdc)}</td>")
        if rates is not None:
            cells.append(f"<td>{_fmt_rate(rates.get(c.coin))}</td>")
        cells += [f"<td>{c.bbo_count:,}</td>", f"<td>{c.trade_count:,}</td>",
                  f'<td class="{"y" if health == "y" else ""}">{"-" if age is None else _e(fmt_duration(age))}</td>']
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return f'<div class="wrap"><table>{"".join(rows)}</table></div>'


# -- the server --------------------------------------------------------------------------------------

_HTML = "text/html; charset=utf-8"
_JSON = "application/json"
# default-src 'none': even if text got through unescaped, nothing could load or run
_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


class StatusHandler(BaseHTTPRequestHandler):
    server_version = "hl-status"
    sys_version = ""
    protocol_version = "HTTP/1.0"
    timeout = REQUEST_TIMEOUT_S

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - silence request logging
        pass

    def _send(self, code: int, content_type: str, body: bytes, *, head: bool = False,
              extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", _CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _serve(self, head: bool) -> None:
        path = self.path.split("?", 1)[0].split("#", 1)[0]   # not urlsplit: "//host/x" would parse as a host
        if path not in ("/", "/status.json"):
            self._send(404, "text/plain; charset=utf-8", b"not found\n", head=head)
            return
        status = read_status_file(self.server.status_file)      # type: ignore[attr-defined]
        if path == "/status.json":
            if status is None:
                self._send(503, _JSON, b'{"error":"no status file yet"}', head=head)
            else:
                self._send(200, _JSON, json.dumps(status, separators=(",", ":")).encode(), head=head)
            return
        self._send(200, _HTML, self.server.page(status).encode(), head=head)   # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802
        self._serve(head=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve(head=True)

    def _not_allowed(self) -> None:
        # Read the request body first (at most 64 KiB): closing a socket with unread bytes makes
        # Windows send a reset, which the client can see before it has read the 405.
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            length = 0
        if length > 0:
            try:
                self.rfile.read(min(length, MAX_DRAIN_BYTES))
            except OSError:   # timed out or reset: reply anyway
                pass
        self._send(405, "text/plain; charset=utf-8", b"read-only: GET and HEAD only\n",
                   extra={"Allow": "GET, HEAD"})

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _not_allowed  # noqa: N815


class _StatusServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows' SO_REUSEADDR lets another process bind the same port: leave it off there.
    allow_reuse_address = os.name != "nt"
    status_file: Path
    rates: RateTracker

    def server_bind(self) -> None:
        # HTTPServer.server_bind = TCPServer.server_bind (SO_REUSEADDR/PORT, bind) + socket.getfqdn(host),
        # a reverse DNS lookup that can stall for seconds at startup on a Tailscale address. Do the
        # first part only; the name is informational.
        socketserver.TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = self.server_address[1]

    def page(self, status: dict | None) -> str:
        """HTML for ``status`` using its age on this machine's clock."""
        age = None
        rates = None
        if status is not None:
            try:
                raw = time.time() - float(status["written_at"]) / 1000
                age = max(0.0, raw) if math.isfinite(raw) else None    # max() would turn nan into 0
                rates = self.rates.update(snapshot_from_json(status)[0])
            except (KeyError, TypeError, ValueError, IndexError):
                age = None
        return render_status_html(status, age, rates)


class _StatusServerV6(_StatusServer):
    address_family = socket.AF_INET6


def server_class_for(host: str) -> type[_StatusServer]:
    """An IPv6 literal (``::1``) needs an AF_INET6 server; everything else is IPv4."""
    return _StatusServerV6 if ":" in host else _StatusServer


def make_server(host: str, port: int, status_file: str | os.PathLike = DEFAULT_PATH) -> _StatusServer:
    """A bound (not yet serving) server. Raises ValueError, before creating any socket, if ``host``
    is not allowed. ``localhost`` binds 127.0.0.1 explicitly (no name resolution)."""
    if not allowed_bind(host):
        raise ValueError(f"refusing to bind {host!r}: only loopback or a Tailscale (100.64.0.0/10) "
                         f"address is allowed")
    if host.lower() == "localhost":
        host = "127.0.0.1"
    srv = server_class_for(host)((host, port), StatusHandler)
    srv.status_file = Path(status_file)
    srv.rates = RateTracker()
    return srv


def serve(host: str, port: int, status_file: str | os.PathLike = DEFAULT_PATH) -> None:
    """Bind, then serve until interrupted (Ctrl+C)."""
    serve_server(make_server(host, port, status_file))


def serve_server(srv: _StatusServer) -> None:
    """Serve an already bound server until interrupted (Ctrl+C), then close it."""
    host = str(srv.server_address[0])
    shown = f"[{host}]" if ":" in host else host
    print(f"status page: http://{shown}:{srv.server_address[1]}/  (read-only; status file "
          f"{srv.status_file}; Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


__all__ = ["DEFAULT_HOST", "DEFAULT_PORT", "RateTracker", "allowed_bind", "make_server",
           "render_status_html", "serve", "serve_server", "server_class_for"]
