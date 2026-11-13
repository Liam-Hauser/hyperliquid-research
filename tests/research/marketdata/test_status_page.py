"""Status page for a phone over Tailscale: pure HTML rendering, the bind allow-list, the HTTP server
(127.0.0.1 only, ephemeral port), and the CLI. No websocket, no database."""
import dataclasses
import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from _fakes import PX, QUOTES, big_snap, make_snap
from research.cli import build_arg_parser, main
from research.marketdata import status_page
from research.marketdata.collector import CoinSnapshot
from research.marketdata.parsers import BboRecord
from research.marketdata.status_page import (
    RateTracker, allowed_bind, make_server, render_status_html, server_class_for,
)
from research.marketdata.status_file import snapshot_from_json, snapshot_to_json


def make_doc(snap=None, quotes=QUOTES, *, written_at_ms=None, events=(), errors=0):
    doc = snapshot_to_json(snap or make_snap(3), quotes)
    doc["written_at"] = int(time.time() * 1000) if written_at_ms is None else written_at_ms
    doc["process"] = {"cpu_pct": 3.25, "rss_mb": 412.0}
    doc["events"] = [list(e) for e in events]
    doc["errors"] = errors
    return doc


# -- allowed_bind ----------------------------------------------------------------------------------

@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "LocalHost", "100.64.0.1",
                                  "100.100.100.100", "100.127.255.254"])
def test_allowed_bind_accepts_loopback_and_tailscale(host):
    assert allowed_bind(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", "192.168.1.10", "10.0.0.5", "172.16.0.1",
                                  "100.128.0.1", "100.63.255.255", "8.8.8.8", "example.com",
                                  "::ffff:192.168.1.10", "fd7a:115c:a1e0::1", "127.0.0.1 ",
                                  "not an ip", "*"])
def test_allowed_bind_refuses_everything_else(host):
    assert not allowed_bind(host)


# -- render_status_html ----------------------------------------------------------------------------

def test_html_shows_state_numbers_and_coin_rows():
    html = render_status_html(make_doc(), 2.0)
    assert '<meta http-equiv="refresh" content="10">' in html
    assert 'name="viewport"' in html
    assert "RUNNING" in html and "STALE" not in html
    assert "run 12" in html
    assert "reconnects" in html and "outages" in html
    assert "1,204,331" in html and "98,412" in html                   # rows written
    assert "queue" in html
    assert "123 GB" in html                                             # disk free
    assert "3.2%" in html or "3.3%" in html                             # collector cpu
    assert "412 MB" in html                                             # collector memory
    for coin in ("BTC", "xyz:NVDA", "USDH/USDC"):      # @230 is shown by its label
        assert f"&nbsp;{coin}" in html or f"</span> {coin}</td>" in html
    assert ">@230<" not in html and "</span> @230</td>" not in html
    assert "73748" in html and "73749" in html                          # bid, ask
    assert "USDH" in html                                               # stable column
    assert "5,000" in html                                              # bbo count
    assert "1h00m" in html                                              # elapsed 3600.5 s
    assert "4%" in html                                                 # progress 3600/86400


def test_html_uses_stablecoin_labels_and_converts_to_usdc():
    snap = make_snap(3)
    nvda = CoinSnapshot("xyz:NVDA", BboRecord("xyz:NVDA", 1, 230 * PX, PX, 1, 232 * PX, PX, 1), 3, 0, 4_599_000)
    pair = CoinSnapshot("@230", BboRecord("@230", 1, 99 * PX // 100, PX, 1, 101 * PX // 100, PX, 1), 9, 0, 4_599_000)
    snap = dataclasses.replace(snap, coins=[nvda, pair], coins_requested=["xyz:NVDA", "@230"])
    html = render_status_html(make_doc(snap), 1.0)
    assert "USDH/USDC" in html and ">@230<" not in html
    assert "mid USDC" in html
    assert html.count("<td>231</td>") == 2           # mid, and mid USDC (the pair trades at 1.0)


def test_html_stablecoin_pairs_are_listed_last():
    html = render_status_html(make_doc(), 1.0)
    assert html.index("BTC") < html.index("xyz:NVDA") < html.index("USDH/USDC", html.index("xyz:NVDA"))


def test_html_without_quotes_has_no_stable_columns():
    html = render_status_html(make_doc(quotes=None), 1.0)
    assert "mid USDC" not in html and ">stable<" not in html


def test_state_colours():
    ok = render_status_html(make_doc(), 1.0)
    assert "st-green" in ok and "RUNNING" in ok
    down = render_status_html(make_doc(make_snap(3, connected=False, down_since_ms=4_000_000,
                                                connected_since_ms=None)), 1.0)
    assert "st-red" in down and "RECONNECTING" in down
    starting = render_status_html(make_doc(make_snap(3, connected=False, down_since_ms=None,
                                                    connected_since_ms=None)), 1.0)
    assert "st-yellow" in starting and "STARTING" in starting


def test_stale_banner_when_older_than_ten_seconds():
    html = render_status_html(make_doc(), 30.0)
    assert "STALE" in html and "st-red" in html and "30s" in html
    assert "STALE" not in render_status_html(make_doc(), 9.9)
    assert "STALE" in render_status_html(make_doc(), 10.5)


def test_missing_file_says_no_status_file_yet():
    html = render_status_html(None, None)
    assert "no status file yet" in html
    assert '<meta http-equiv="refresh" content="10">' in html


def test_unrecognised_document_is_a_message_not_a_crash():
    for doc in ({}, {"version": 99}, {"version": 1, "coins": "x"}):
        html = render_status_html(doc, 1.0)
        assert "not a collector status file" in html


def test_html_escapes_exchange_supplied_text():
    evil = '<script>alert(1)</script>&"\''
    snap = make_snap(1)
    snap = dataclasses.replace(snap, coins=[CoinSnapshot(evil, None, 0, 0, None)],
                               coins_requested=[evil])
    doc = make_doc(snap, QUOTES.__class__({}, {}, {evil: '<b>x</b>'}),
                   events=[("12:00:00", 40, "<img src=x onerror=alert(1)>")])
    html = render_status_html(doc, 1.0)
    assert "<script>" not in html and "<img" not in html and "<b>x</b>" not in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html and "&lt;img" in html
    # and without a label the raw name is escaped too
    doc = make_doc(snap, None)
    assert "<script>" not in render_status_html(doc, 1.0)


def test_html_is_self_contained_no_scripts_no_external_resources():
    html = render_status_html(make_doc(big_snap(5)), 1.0)
    low = html.lower()
    assert "<script" not in low and "http://" not in low and "https://" not in low
    assert "<link" not in low and "src=" not in low and "@import" not in low


def test_html_for_300_coins_is_small():
    html = render_status_html(make_doc(big_snap(300)), 1.0)
    assert "COIN299" in html
    assert len(html.encode()) < 200_000


def test_events_and_errors_are_shown():
    html = render_status_html(make_doc(events=[("12:00:00", 30, "slow write"),
                                               ("12:00:01", 40, "boom")], errors=3), 1.0)
    assert "slow write" in html and "boom" in html and "3 errors" in html


def test_rates_column_only_when_rates_are_known():
    snap = make_snap(3)
    doc = make_doc(snap)
    assert "bbo/s" not in render_status_html(doc, 1.0)
    assert "12.5" in render_status_html(doc, 1.0, rates={"BTC": 12.5})
    assert "bbo/s" in render_status_html(doc, 1.0, rates={"BTC": 12.5})


def test_rate_tracker_averages_over_its_window_and_is_bounded():
    t = RateTracker(window_s=10.0)
    snap = lambda ms, n: make_snap(1, now_ms=ms, coins=[CoinSnapshot("BTC", None, n, 0, None)])
    assert t.update(snap(1_000, 0)) == {}                       # one point: no rate yet
    assert t.update(snap(3_000, 20))["BTC"] == pytest.approx(10.0)
    for i in range(1_000):                                      # a stale file re-read forever
        t.update(snap(3_000, 20))
    assert len(t._history) <= 3
    t.update(snap(15_000, 300))
    r = t.update(snap(20_000, 400))                  # baseline: the newest point at/beyond the window
    assert r["BTC"] == pytest.approx((400 - 20) / 17)
    t.update(snap(30_000, 500))                      # 20 000 is now the baseline
    assert t.update(snap(31_000, 520))["BTC"] == pytest.approx((520 - 400) / 11)
    assert len(t._history) <= 4
    t.update(snap(5_000, 1))                                    # collector restarted: clock went back
    assert len(t._history) == 1


def test_rate_tracker_at_the_pages_real_refresh_cadence():
    t = RateTracker()                                            # default window = 10 s
    snap = lambda ms, n: make_snap(1, now_ms=ms, coins=[CoinSnapshot("BTC", None, n, 0, None)])
    assert t.update(snap(1_000_000, 0)) == {}                    # first request: no rate yet
    now_ms, n = 1_000_000, 0
    for gap_s in (10.2, 11.0, 12.0, 10.0, 10.5, 10.1):           # refresh + load time, +/- jitter
        now_ms += int(gap_s * 1000)
        n += int(gap_s * 40)                                     # 40 bbo/s
        assert t.update(snap(now_ms, n))["BTC"] == pytest.approx(40.0, rel=0.01)
    assert len(t._history) <= 3


def test_first_request_shows_dashes_not_zero_rates():
    html = render_status_html(make_doc(), 1.0, rates={})
    assert "bbo/s" in html and "<td>0.0</td>" not in html
    assert html.count("<td>-</td>") >= 3


def test_server_page_shows_real_rates_across_refreshes(tmp_path):
    srv = make_server("127.0.0.1", 0, tmp_path / "s.json")
    try:
        def doc(now_ms, n):
            snap = make_snap(1, now_ms=now_ms, coins=[CoinSnapshot("BTC", None, n, 0, None)])
            return make_doc(snap)
        first = srv.page(doc(1_000_000, 100))
        assert "<td>0.0</td>" not in first and "bbo/s" in first
        second = srv.page(doc(1_011_000, 100 + 11 * 25))
        assert "<td>25.0</td>" in second
    finally:
        srv.server_close()


# -- the server ------------------------------------------------------------------------------------

@pytest.fixture
def served(tmp_path):
    path = tmp_path / "status.json"
    srv = make_server("127.0.0.1", 0, path)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    host, port = srv.server_address[:2]
    try:
        yield path, f"http://{host}:{port}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def fetch(url, method="GET", data=None):
    req = urllib.request.Request(url, method=method, data=data)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_server_serves_html_and_json(served):
    path, base = served
    doc = make_doc(big_snap(4))
    path.write_text(json.dumps(doc))
    status, headers, body = fetch(base + "/")
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    assert headers["Cache-Control"] == "no-store"
    assert "COIN3" in body.decode() and "RUNNING" in body.decode()
    status, headers, body = fetch(base + "/status.json")
    assert status == 200 and headers["Content-Type"].startswith("application/json")
    assert headers["Cache-Control"] == "no-store"
    assert json.loads(body) == doc
    assert fetch(base + "/?x=1")[0] == 200                       # a query string is ignored
    assert fetch(base + "/status.json?t=5")[0] == 200


def test_server_rereads_the_file_on_every_request(served):
    path, base = served
    path.write_text(json.dumps(make_doc(make_snap(3, run_id=41))))
    assert "run 41" in fetch(base + "/")[2].decode()
    path.write_text(json.dumps(make_doc(make_snap(3, run_id=42))))
    assert "run 42" in fetch(base + "/")[2].decode()


def test_server_page_marks_an_old_file_stale(served):
    path, base = served
    path.write_text(json.dumps(make_doc(written_at_ms=int((time.time() - 60) * 1000))))
    assert "STALE" in fetch(base + "/")[2].decode()


def test_server_without_a_file(served):
    path, base = served
    status, headers, body = fetch(base + "/")
    assert status == 200 and "no status file yet" in body.decode()
    status, headers, body = fetch(base + "/status.json")
    assert status == 503 and headers["Cache-Control"] == "no-store"
    path.write_text("{ not json")                                # half-written / corrupt
    assert "no status file yet" in fetch(base + "/")[2].decode()
    assert fetch(base + "/status.json")[0] == 503


def test_server_head_matches_get_without_a_body(served):
    path, base = served
    path.write_text(json.dumps(make_doc()))
    for p in ("/", "/status.json"):
        g_status, g_headers, g_body = fetch(base + p)
        h_status, h_headers, h_body = fetch(base + p, "HEAD")
        assert h_status == 200 and h_body == b""
        assert h_headers["Content-Type"] == g_headers["Content-Type"]
        assert int(h_headers["Content-Length"]) > 0


def test_server_404_for_everything_else_and_no_directory_listing(served):
    path, base = served
    path.write_text(json.dumps(make_doc()))
    for p in ("/x", "/index.html", "/status.json/", "/../status.json", "/%2e%2e/etc", "/logs/",
              "/status.json.tmp", "/status"):
        status, headers, body = fetch(base + p)
        assert status == 404, p
        assert headers["Cache-Control"] == "no-store"
        assert b"Directory listing" not in body


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def test_server_other_methods_are_405(served, method):
    _, base = served
    status, headers, _ = fetch(base + "/", method, data=b"x" if method in ("POST", "PUT", "PATCH") else None)
    assert status == 405
    assert headers["Allow"] == "GET, HEAD"
    assert fetch(base + "/status.json", method)[0] == 405


def test_server_survives_garbage_and_keeps_answering(served):
    path, base = served
    path.write_text(json.dumps(make_doc()))
    host, port = base[len("http://"):].split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(b"\x00\xffGARBAGE\r\n\r\n")
        s.recv(4096)
    assert fetch(base + "/")[0] == 200


def test_server_sends_hardening_headers(served):
    path, base = served
    path.write_text(json.dumps(make_doc()))
    _, headers, _ = fetch(base + "/")
    assert headers["X-Content-Type-Options"] == "nosniff"
    csp = headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "script-src" not in csp.replace("default-src 'none'", "")


def test_server_does_not_log_requests(served, capsys):
    path, base = served
    fetch(base + "/")
    fetch(base + "/nope")
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_missing_or_invalid_write_time_is_stale_not_running(tmp_path):
    srv = make_server("127.0.0.1", 0, tmp_path / "s.json")
    try:
        for bad in ("missing", None, "soon", float("nan"), float("inf")):
            doc = make_doc()
            if bad == "missing":
                del doc["written_at"]
            else:
                doc["written_at"] = bad
            html = srv.page(doc)
            assert "STALE" in html and "st-red" in html and "status time unknown" in html, bad
            assert "RUNNING" not in html, bad
        assert "RUNNING" in srv.page(make_doc())
    finally:
        srv.server_close()
    assert "status time unknown" in render_status_html(make_doc(), None)
    assert "STALE" in render_status_html(make_doc(), float("nan"))


@pytest.mark.parametrize("reuse", [True, False])
def test_server_bind_sets_reuse_options_per_class_flag_and_does_no_dns(tmp_path, monkeypatch, reuse):
    def no_dns(*a, **k):
        raise AssertionError("getfqdn (reverse DNS) must not be called")
    monkeypatch.setattr(socket, "getfqdn", no_dns)
    monkeypatch.setattr(status_page._StatusServer, "allow_reuse_address", reuse)
    calls = []
    real = socket.socket.setsockopt
    monkeypatch.setattr(socket.socket, "setsockopt",
                        lambda self, level, opt, *a: (calls.append((level, opt)), real(self, level, opt, *a))[1])
    srv = make_server("127.0.0.1", 0, tmp_path / "s.json")
    try:
        assert ((socket.SOL_SOCKET, socket.SO_REUSEADDR) in calls) is reuse
        assert srv.server_name == "127.0.0.1" and srv.server_port == srv.server_address[1] != 0
    finally:
        srv.server_close()


def test_ipv6_server_bind_sets_name_and_port_without_dns(monkeypatch):
    monkeypatch.setattr(socket, "getfqdn", lambda *a, **k: pytest.fail("reverse DNS"))

    class FakeSocket:                      # nothing is bound: tests never open a non-127.0.0.1 socket
        def setsockopt(self, *a): pass
        def bind(self, addr): self.addr = addr
        def getsockname(self): return ("::1", 54321, 0, 0)
    srv = object.__new__(status_page._StatusServerV6)
    srv.socket, srv.server_address = FakeSocket(), ("::1", 0)
    srv.server_bind()
    assert (srv.server_name, srv.server_port) == ("::1", 54321)


def test_rates_show_dashes_not_zero_after_a_collector_restart():
    t = RateTracker()
    snap = lambda ms, n, run=12: make_snap(1, now_ms=ms, run_id=run,
                                           coins=[CoinSnapshot("BTC", None, n, 0, None)])
    t.update(snap(1_000_000, 100_000))
    assert t.update(snap(1_010_000, 100_400))["BTC"] == pytest.approx(40.0)
    assert t.update(snap(1_020_000, 30)) == {}                      # counters reset (same run id, clock ahead)
    assert t.update(snap(1_030_000, 430))["BTC"] == pytest.approx(40.0)
    assert t.update(snap(1_040_000, 830, run=13)) == {}            # new run id
    # a coin that appears later has no rate yet rather than a spike from zero
    two = lambda ms: make_snap(2, now_ms=ms, run_id=13, coins=[
        CoinSnapshot("BTC", None, 1_230, 0, None), CoinSnapshot("ETH", None, 9_000, 0, None)])
    r = t.update(two(1_050_000))
    assert r["BTC"] == pytest.approx(40.0) and "ETH" not in r
    html = render_status_html(make_doc(make_snap(2)), 1.0, rates=r)
    assert "<td>-</td>" in html


def test_server_threads_are_daemons_and_reuse_is_safe(tmp_path):
    srv = make_server("127.0.0.1", 0, tmp_path / "s.json")
    try:
        assert srv.daemon_threads is True
        assert srv.server_address[0] == "127.0.0.1"
        import os
        assert srv.allow_reuse_address is (os.name != "nt")   # Windows SO_REUSEADDR lets others share the port
    finally:
        srv.server_close()


def test_make_server_refuses_a_forbidden_host_before_binding(tmp_path):
    for host in ("0.0.0.0", "192.168.1.10", "::"):
        with pytest.raises(ValueError, match="refusing"):
            make_server(host, 0, tmp_path / "s.json")


def test_ipv6_loopback_uses_an_ipv6_server_class_and_ipv4_stays_ipv4():
    # pinned without binding anything: ::1 must not be handed to an AF_INET server
    assert server_class_for("::1").address_family == socket.AF_INET6
    assert server_class_for("127.0.0.1").address_family == socket.AF_INET
    assert server_class_for("100.64.0.1").address_family == socket.AF_INET
    assert allowed_bind("::1")


def test_localhost_binds_the_ipv4_loopback_explicitly(tmp_path):
    srv = make_server("localhost", 0, tmp_path / "s.json")
    try:
        assert srv.server_address[0] == "127.0.0.1"
    finally:
        srv.server_close()


# -- CLI -------------------------------------------------------------------------------------------

def test_parser_defaults_and_the_status_file_flag_of_collect_watch_and_status_page():
    parser = build_arg_parser()
    args = parser.parse_args(["status-page"])
    assert (args.host, args.port, args.status_file) == ("127.0.0.1", 8787, "logs/status.json")
    base = ["collect", "--coins", "BTC", "--hours", "1"]
    assert parser.parse_args(base).status_file == "logs/status.json"
    assert parser.parse_args([*base, "--status-file", ""]).status_file == ""
    assert parser.parse_args([*base, "--status-file", "x/s.json"]).status_file == "x/s.json"
    assert parser.parse_args(["watch"]).status_file == "logs/status.json"
    assert parser.parse_args(["watch", "--status-file", "a.json"]).status_file == "a.json"


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::", "8.8.8.8"])
def test_cli_refuses_forbidden_hosts_with_a_message(host, capsys, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not bind")
    monkeypatch.setattr(status_page, "make_server", boom)
    with pytest.raises(SystemExit) as e:
        main(["status-page", "--host", host])
    assert e.value.code not in (0, None)
    err = capsys.readouterr().err
    assert host in err and "127.0.0.1" in err and "Tailscale" in err


def test_cli_rejects_a_bad_port(capsys):
    with pytest.raises(SystemExit) as e:
        main(["status-page", "--port", "70000"])
    assert e.value.code not in (0, None)


def test_cli_serves_until_interrupted_and_closes(tmp_path, capsys, monkeypatch):
    seen = {}
    real = status_page.make_server

    def fake_make(host, port, path):
        srv = real(host, 0, path)
        seen["srv"], seen["host"], seen["path"] = srv, host, path
        srv.serve_forever = lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt())
        return srv
    monkeypatch.setattr(status_page, "make_server", fake_make)
    main(["status-page", "--host", "127.0.0.1", "--port", "8787", "--status-file", str(tmp_path / "x.json")])
    assert str(seen["path"]) == str(tmp_path / "x.json")
    assert seen["srv"].socket.fileno() == -1                     # closed
    assert "127.0.0.1" in capsys.readouterr().out


class _StopRetrying(BaseException):
    pass


def _sleeps_then_stop(n):
    calls = []

    def sleep(seconds):
        calls.append(seconds)
        if len(calls) >= n:
            raise _StopRetrying()

    return sleep, calls


def test_cli_reports_a_port_in_use_and_keeps_retrying(tmp_path, capsys):
    from research.marketdata.collect_cli import run_status_page

    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    port = blocker.getsockname()[1]
    args = build_arg_parser().parse_args(
        ["status-page", "--port", str(port), "--status-file", str(tmp_path / "x.json")])
    sleep, calls = _sleeps_then_stop(3)
    try:
        with pytest.raises(_StopRetrying):
            run_status_page(args, sleep=sleep)
    finally:
        blocker.close()
    assert calls == [30.0, 30.0, 30.0]                 # retried every 30 s, never gave up
    err = capsys.readouterr().err
    assert err.count(str(port)) == 1                    # the same error is reported once, not per try


def test_status_page_waits_for_tailscale_at_boot(tmp_path, capsys, monkeypatch):
    """Binding a 100.x address before Tailscale is up fails; the page retries until it binds instead
    of exiting (Task Scheduler may not restart a task that exits non-zero)."""
    from research.marketdata.collect_cli import run_status_page

    real = status_page.make_server
    attempts = []
    errors = [OSError(10049, "The requested address is not valid in its context"),
              OSError(10049, "The requested address is not valid in its context")]

    def fake_make(host, port, path):
        attempts.append(host)
        if errors:
            raise errors.pop(0)
        srv = real("127.0.0.1", 0, path)
        srv.serve_forever = lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt())
        return srv

    monkeypatch.setattr(status_page, "make_server", fake_make)
    sleep, calls = _sleeps_then_stop(99)
    args = build_arg_parser().parse_args(
        ["status-page", "--host", "100.101.102.103", "--status-file", str(tmp_path / "x.json")])
    assert run_status_page(args, sleep=sleep) == 0
    assert attempts == ["100.101.102.103"] * 3
    assert calls == [30.0, 30.0]
    err = capsys.readouterr().err
    assert err.count("not valid in its context") == 1   # logged once per distinct error


def test_a_different_bind_error_is_reported_again(tmp_path, capsys, monkeypatch):
    from research.marketdata.collect_cli import run_status_page

    errors = [OSError(10049, "address not available"), OSError(10049, "address not available"),
              OSError(10048, "address in use"), OSError(10049, "address not available")]

    def fake_make(host, port, path):
        raise errors.pop(0)

    monkeypatch.setattr(status_page, "make_server", fake_make)
    sleep, calls = _sleeps_then_stop(4)
    args = build_arg_parser().parse_args(["status-page", "--status-file", str(tmp_path / "x.json")])
    with pytest.raises(_StopRetrying):
        run_status_page(args, sleep=sleep)
    err = capsys.readouterr().err
    assert err.count("address not available") == 2 and err.count("address in use") == 1


def test_a_forbidden_host_is_refused_at_once_not_retried(capsys):
    from research.marketdata.collect_cli import run_status_page

    sleep, calls = _sleeps_then_stop(1)
    args = build_arg_parser().parse_args(["status-page", "--host", "0.0.0.0"])
    assert run_status_page(args, sleep=sleep) == 2
    assert calls == []


def _bare_handler(body: bytes, content_length: str | None):
    import io
    from email.message import Message

    handler = status_page.StatusHandler.__new__(status_page.StatusHandler)
    handler.headers = Message()
    if content_length is not None:
        handler.headers["Content-Length"] = content_length
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.request_version = "HTTP/1.0"
    handler.requestline = "POST / HTTP/1.0"
    handler.command = "POST"
    return handler


@pytest.mark.parametrize("size, length, drained", [
    (10, "10", 10),                              # a small body is read before the reply ...
    (200_000, "200000", 64 * 1024),              # ... a big one only up to 64 KiB
    (10, None, 0), (10, "garbage", 0), (10, "-5", 0),
])
def test_405_drains_at_most_64_kib_of_the_request_body_first(size, length, drained):
    """Replying and closing with unread request bytes makes Windows send a reset, which the client
    can see before the 405 (the flaky POST case): the body is read first, capped at 64 KiB."""
    handler = _bare_handler(b"x" * size, length)
    handler._not_allowed()
    assert handler.rfile.tell() == drained
    assert handler.wfile.getvalue().startswith(b"HTTP/1.0 405")
