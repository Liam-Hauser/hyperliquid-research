"""Read-only status page of a headless collector, for a phone browser over Tailscale.

The server answers ``GET /`` with a small self-contained HTML page that refreshes itself every 10 s
(no scripts, no external resources); every other path is a 404 and every other method the stdlib's
501. The status file is read on every request; the collector writes it, this process never does.

The page must be visible only on this machine or on the Tailscale interface (a private WireGuard
network), never on the LAN or the internet: ``allowed_bind`` is the allow-list (loopback,
``localhost``, IPv4 in 100.64.0.0/10) and ``make_server`` refuses any other host before it binds.
"""

from __future__ import annotations

import html as _html
import ipaddress
import os
import socket
import socketserver
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from research.marketdata.stablecoins import QuoteInfo
from research.marketdata.status_file import (
    DEFAULT_PATH,
    CollectorSnapshot,
    Extras,
    parse_status,
    read_status_file,
    status_age_s,
)
from research.marketdata.view import (
    RateTracker,
    coin_rows,
    collector_state,
    db_state,
    disk_level,
    fmt_duration,
    outage_count,
    queue_level,
    recent_events,
)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
REFRESH_S = 10
REQUEST_TIMEOUT_S = 10.0         # a stalled client must not hold a thread forever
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


_STATE_CLASS = {"g": "st-green", "y": "st-yellow", "r": "st-red"}   # view.py level -> CSS class


def _message_page(message: str, level: str = "y") -> str:
    return _page(f'<h1>hl collector</h1><div class="state {_STATE_CLASS[level]}">{_e(message)}</div>'
                 f'<footer>read-only; refreshes every {REFRESH_S} s</footer>')


def _card(label: str, value: str, level: str = "") -> str:
    attr = f' class="{level}"' if level else ""
    return f'<div class="card"><b>{_e(label)}</b><span{attr}>{value}</span></div>'


def _state_detail(snap: CollectorSnapshot, label: str, age_s: float | None) -> str:
    if label.startswith("STALE"):
        if age_s is None:
            return "status time unknown: the status file has no valid write time"
        return (f"status file last written {fmt_duration(age_s)} ago: the collector is not running "
                f"(or its status file is not being updated)")
    if snap.down_since_ms is not None and label == "RECONNECTING":
        return f"websocket down for {fmt_duration((snap.now_ms - snap.down_since_ms) / 1000)}"
    return "waiting for the websocket" if label == "STARTING" else ""


def render_status_html(snap: CollectorSnapshot, quotes: QuoteInfo, extras: Extras, age_s: float | None,
                       rates: dict[str, float]) -> str:
    """The whole page for one parsed status document whose age is ``age_s`` (None: the write time is
    unknown, shown as STALE). ``rates``: bbo/s per coin ("-" for a coin without one yet). Pure: no
    clock, no I/O. Every piece of text from the document is HTML-escaped."""
    label, level = collector_state(snap, age_s)
    detail = _state_detail(snap, label, age_s)
    run = f"run {snap.run_id}" if snap.run_id is not None else "run -"
    out = [f'<h1>hl collector &middot; {_e(run)}</h1>',
           f'<div class="state {_STATE_CLASS[level]}">{_e(label)}'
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
    db_text, db_level = db_state(w)
    queued = int(w.get("queued", 0))
    n_err = extras.errors
    cards = [
        conn,
        _card("reconnects / outages",
              f"{snap.reconnects} / {snap.outages} (total {_e(fmt_duration(snap.outage_ms / 1000))})",
              "y" if snap.outages else ""),
        _card("database", _e(db_text), db_level),
        _card("rows written", f"{int(written.get('bbo', 0)):,} bbo<br>{int(written.get('trades', 0)):,} trades"),
        _card("queue", f"{queued:,}", queue_level(queued)),
        _card("errors", f"{n_err} errors &middot; {outage_count(snap)} outages", "r" if n_err else ""),
        _card("collector cpu / mem",
              (f"{extras.cpu_pct:.1f}%" if extras.cpu_pct is not None else "-") + " / "
              + (f"{extras.rss_mb:.0f} MB" if extras.rss_mb is not None else "-")),
    ]
    if snap.disk_free_gb is not None:
        cards.append(_card("disk free", f"{snap.disk_free_gb:.0f} GB",
                           "" if (disk := disk_level(snap.disk_free_gb, snap.disk_stop_gb)) == "g" else disk))
    if snap.dropped_unattributed:
        cards.append(_card("dropped", f"{snap.dropped_unattributed:,}", "y"))
    if snap.ctx_rows:
        cards.append(_card("ctx rows", f"{snap.ctx_rows:,}"))
    if snap.malformed:
        cards.append(_card("unparseable msgs", f"{snap.malformed:,}", "y"))
    out.append('<div class="grid">' + "".join(cards) + "</div>")

    out.append(_coin_table(snap, quotes, rates))

    out.append("<h1>recent warnings and errors</h1>")
    if extras.events:
        out.append("<ul>" + "".join(
            f'<li><span class="d">{_e(stamp)}</span> <span class="{event_level}">{_e(name)}</span> {_e(msg)}</li>'
            for stamp, name, event_level, msg in recent_events(extras)) + "</ul>")
    else:
        out.append('<div class="d">none</div>')
    age = "" if age_s is None else f" &middot; file age {_e(fmt_duration(age_s))}"
    out.append(f'<footer>read-only &middot; refreshes every {REFRESH_S} s{age}</footer>')
    return _page("".join(out), f"hl collector {label}")


def _coin_table(snap: CollectorSnapshot, quotes: QuoteInfo, rates: dict[str, float]) -> str:
    convert = bool(quotes.pair_of)
    head = ["coin"] + (["stable"] if convert else []) + ["bid", "ask", "spread bp", "mid"]
    head += ["mid USDC"] if convert else []
    head += ["bbo/s", "bbo", "trades", "last"]
    rows = ["<tr>" + "".join(f"<th>{_e(h)}</th>" for h in head) + "</tr>"]
    for r in coin_rows(snap, quotes, rates):
        cells = [f'<td><span class="{r.level}">&#9679;</span> {_e(r.label)}</td>']
        if convert:
            cells.append(f'<td class="{r.stable_level or "d"}">{_e(r.stable)}</td>')
        cells += [f"<td>{_e(cell)}</td>" for cell in (r.bid, r.ask, r.spread_bp, r.mid)]
        if convert:
            cells.append(f"<td>{_e(r.usdc)}</td>")
        cells += [f"<td>{_e(cell)}</td>" for cell in (r.rate, r.bbo, r.trades)]
        cells.append(f'<td class="{"y" if r.level == "y" else ""}">{_e(r.last)}</td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return f'<div class="wrap"><table>{"".join(rows)}</table></div>'


# -- the server --------------------------------------------------------------------------------------

_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    # default-src 'none': even if text got through unescaped, nothing could load or run
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
}


class StatusHandler(BaseHTTPRequestHandler):
    server_version = "hl-status"
    sys_version = ""
    protocol_version = "HTTP/1.0"
    timeout = REQUEST_TIMEOUT_S

    def log_message(self, format: str, *args: Any) -> None:   # silence request logging
        pass

    def _send(self, code: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in _HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].split("#", 1)[0]   # not urlsplit: "//host/x" would parse as a host
        if path != "/":
            self._send(404, b"not found\n", "text/plain; charset=utf-8")
            return
        self._send(200, self.server.page(read_status_file(self.server.status_file)).encode())   # type: ignore[attr-defined]


class _StatusServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows' SO_REUSEADDR lets another process bind the same port: leave it off there.
    allow_reuse_address = os.name != "nt"
    status_file: Path
    rates: RateTracker

    def server_bind(self) -> None:
        # HTTPServer.server_bind also calls socket.getfqdn(host): a reverse DNS lookup that can stall
        # for seconds on a Tailscale address. Do the TCPServer part only; the name is informational.
        socketserver.TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = self.server_address[1]

    def page(self, doc: dict | None) -> str:
        """HTML for the status document ``doc`` (None: no file yet), aged on this machine's clock."""
        if doc is None:
            return _message_page("no status file yet: is the collector running?")
        try:
            snap, quotes, extras = parse_status(doc)
        except ValueError as exc:
            return _message_page(f"{exc}; waiting", "r")
        return render_status_html(snap, quotes, extras, status_age_s(doc, time.time()), self.rates.update(snap))


class _StatusServerV6(_StatusServer):
    address_family = socket.AF_INET6


def make_server(host: str, port: int, status_file: str | os.PathLike = DEFAULT_PATH) -> _StatusServer:
    """A bound (not yet serving) server. Raises ValueError, before creating any socket, if ``host``
    is not allowed. ``localhost`` binds 127.0.0.1 explicitly (no name resolution)."""
    if not allowed_bind(host):
        raise ValueError(f"refusing to bind {host!r}: only loopback or a Tailscale (100.64.0.0/10) "
                         f"address is allowed")
    if host.lower() == "localhost":
        host = "127.0.0.1"
    srv = (_StatusServerV6 if ":" in host else _StatusServer)((host, port), StatusHandler)   # ::1 needs AF_INET6
    srv.status_file = Path(status_file)
    srv.rates = RateTracker()
    return srv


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
