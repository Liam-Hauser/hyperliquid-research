"""Status file + `watch`: no websocket, no database, no real terminal."""
import io
import json
import logging
import os
import re
import statistics
import threading
import time
from dataclasses import fields
from unittest.mock import patch

import pytest

from research.cli import build_arg_parser, main
from research.marketdata import collect_cli
from research.marketdata.collect_cli import StatusWatcher, run_watch
from research.marketdata.collector import CoinSnapshot, CollectorSnapshot
from research.marketdata.dashboard import (
    EventBuffer, Extras, RemoteFrame, TerminalDashboard, render,
)
from research.marketdata.parsers import BboRecord
from research.marketdata.stablecoins import QuoteInfo
from research.marketdata.status_file import (
    StatusFileWriter, extras_from_json, read_status_file, snapshot_from_json, snapshot_to_json,
)
from test_collector import make_collector

PX = 10**8
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def make_snap(n_coins=2, **kw):
    coins = [
        CoinSnapshot("BTC", BboRecord("BTC", 1_700_000_000_123, 73748 * PX, PX, 3, 73749 * PX, PX // 2, 2),
                     5_000, 400, 4_599_500),
        CoinSnapshot("xyz:NVDA", BboRecord("xyz:NVDA", 7, None, None, None, 23103 * PX // 100, 3 * PX, 1),
                     3, 0, None),                 # one side missing, no message yet
        CoinSnapshot("@230", None, 0, 0, 4_000_000),   # no book at all
    ][:n_coins]
    base = dict(
        run_id=12, now_ms=4_600_000, started_ms=1_000_000, elapsed_s=3_600.5, duration_s=86_400.0,
        channels=["bbo", "trades"], coins_requested=[c.coin for c in coins], connected=True,
        connected_since_ms=1_000_000, down_since_ms=None, reconnects=2, outages=1, outage_ms=1_800,
        writer={"written": {"bbo": 1_204_331, "trades": 98_412}, "queued": 12, "quarantined": 0,
                "failed_attempts": 1, "alive": True, "spilled": 0},
        dropped_unattributed=4, coins=coins, malformed=7, disk_free_gb=123.456)
    base.update(kw)
    return CollectorSnapshot(**base)


QUOTES = QuoteInfo({"BTC": "USDC", "xyz:NVDA": "USDH"}, {"USDH": "@230"}, {"@230": "USDH/USDC"})


def big_snap(n):
    coins = [CoinSnapshot(f"COIN{i}", BboRecord(f"COIN{i}", 1_700_000_000_000 + i, (100 + i) * PX, PX, 3,
                                                (101 + i) * PX, PX, 2), 10_000 + i, 500 + i, 4_599_000)
             for i in range(n)]
    return make_snap(0, coins=coins, coins_requested=[c.coin for c in coins])


# -- JSON round trip -------------------------------------------------------------------------------

def test_round_trip_is_exact_through_real_json():
    snap = make_snap(3)
    doc = json.loads(json.dumps(snapshot_to_json(snap, QUOTES)))
    back, quotes = snapshot_from_json(doc)
    assert back == snap and quotes == QUOTES
    assert doc["version"] == 1
    assert back.coins[1].bbo.bid_px is None and back.coins[2].bbo is None and back.coins[1].last_msg_ms is None
    assert (back.malformed, back.disk_free_gb) == (7, 123.456)
    big = back.coins[0].bbo.server_time
    assert type(big) is int and big == 1_700_000_000_123      # ints stay ints
    assert type(back.coins[0].bbo.bid_px) is int


def test_round_trip_without_quotes_and_with_defaults():
    snap = make_snap(1, run_id=None, started_ms=None, connected=False, down_since_ms=5, disk_free_gb=None,
                     connected_since_ms=None)
    back, quotes = snapshot_from_json(json.loads(json.dumps(snapshot_to_json(snap, None))))
    assert back == snap and quotes is None


def test_every_snapshot_field_is_serialised():
    doc = snapshot_to_json(make_snap(), None)
    missing = [f.name for f in fields(CollectorSnapshot) if f.name not in doc]
    assert missing == []


def test_from_json_rejects_other_versions_and_garbage():
    doc = snapshot_to_json(make_snap(), None)
    with pytest.raises(ValueError):
        snapshot_from_json({**doc, "version": 2})
    with pytest.raises(KeyError):
        snapshot_from_json({"version": 1})


# -- writer ----------------------------------------------------------------------------------------

def test_writer_writes_at_most_every_every_s_and_builds_the_snapshot_only_when_due(tmp_path):
    path = tmp_path / "status.json"
    w = StatusFileWriter(path, every_s=2.0, wall_ms=lambda: 42)
    built = []

    def fn():
        built.append(1)
        return make_snap()
    assert w.maybe_write(fn, QUOTES, 100.0) is True
    assert w.flush()
    assert [w.maybe_write(fn, QUOTES, 100.0 + t) for t in (0.1, 1.0, 1.99)] == [False] * 3
    assert len(built) == 1
    assert w.maybe_write(fn, QUOTES, 102.0) is True
    assert w.flush() and len(built) == 2 and w.writes == 2
    doc = read_status_file(path)
    assert doc["written_at"] == 42 and doc["process"] == {"cpu_pct": None, "rss_mb": None}
    assert snapshot_from_json(doc) == (make_snap(), QUOTES)
    assert not (tmp_path / "status.json.tmp").exists()


def test_writer_adds_process_numbers_and_events(tmp_path):
    events = EventBuffer()
    events.emit(logging.LogRecord("x", logging.WARNING, "f", 1, "disk is %s", ("slow",), None))
    events.emit(logging.LogRecord("x", logging.ERROR, "f", 1, "write failed", (), None))
    w = StatusFileWriter(tmp_path / "s.json", events=events)
    w.set_process(12.5, 340.0)
    w.maybe_write(make_snap, None, 0.0)
    assert w.flush()
    extras = extras_from_json(read_status_file(tmp_path / "s.json"))
    assert (extras.cpu_pct, extras.rss_mb, extras.errors) == (12.5, 340.0, 1)
    assert [(lvl, msg) for _, lvl, msg in extras.events] == [
        (logging.WARNING, "disk is slow"), (logging.ERROR, "write failed")]


def test_a_reader_looping_during_200_writes_always_sees_valid_json(tmp_path):
    path = tmp_path / "status.json"
    w = StatusFileWriter(path, every_s=0.0)
    snap = big_snap(50)
    w.maybe_write(lambda: snap, QUOTES, 0.0)          # the file exists from the start
    w.flush()
    stop = threading.Event()
    seen = {"ok": 0, "bad": 0, "none": 0}

    def reader():
        while not stop.is_set():
            try:
                raw = path.read_bytes()
            except OSError:                              # sharing violation while replaced: poll again
                seen["none"] += 1
                continue
            try:
                snapshot_from_json(json.loads(raw))
                seen["ok"] += 1
            except Exception:  # noqa: BLE001
                seen["bad"] += 1
    t = threading.Thread(target=reader)
    t.start()
    try:
        for i in range(200):
            w.maybe_write(lambda: snap, QUOTES, float(i + 1))
            w.flush()                                    # every one of the 200 really hits the disk
    finally:
        stop.set()
        t.join()
    assert seen["bad"] == 0 and seen["ok"] > 0
    assert w.writes > 100                                # most writes got through despite the reader
    w.close()
    assert snapshot_from_json(read_status_file(path))[0] == snap


def test_write_error_is_logged_once_and_never_raised(tmp_path, caplog):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, so the parent directory cannot be created")
    w = StatusFileWriter(blocker / "sub" / "status.json", every_s=0.0)
    with caplog.at_level(logging.WARNING):
        results = [w.maybe_write(make_snap, None, float(i)) for i in range(5)]   # never raises
        assert w.flush()
    assert all(isinstance(r, bool) for r in results) and w.writes == 0
    warnings = [r for r in caplog.records if "status file" in r.getMessage()]
    assert len(warnings) == 1


def test_a_failing_snapshot_function_is_logged_once_and_never_raised(tmp_path, caplog):
    w = StatusFileWriter(tmp_path / "s.json", every_s=0.0)

    def boom():
        raise RuntimeError("snapshot bug")
    with caplog.at_level(logging.WARNING):
        assert [w.maybe_write(boom, None, float(i)) for i in range(3)] == [False] * 3
    assert len([r for r in caplog.records if "status file" in r.getMessage()]) == 1


def test_replace_retries_when_a_reader_holds_the_file_then_gives_up(tmp_path, caplog):
    real_replace, calls = os.replace, []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        real_replace(src, dst)
    sleeps = []
    w = StatusFileWriter(tmp_path / "s.json", every_s=0.0, sleep=sleeps.append)
    with patch("research.marketdata.status_file.os.replace", flaky):
        assert w.maybe_write(make_snap, None, 0.0) is True
        assert w.flush()
    assert len(calls) == 3 and len(sleeps) == 2 and read_status_file(tmp_path / "s.json") is not None

    def always(src, dst):
        raise PermissionError("in use")
    with patch("research.marketdata.status_file.os.replace", always), caplog.at_level(logging.WARNING):
        w.maybe_write(make_snap, None, 1.0)
        w.flush()
        w.maybe_write(make_snap, None, 2.0)
        w.flush()
    assert w.writes == 1
    assert len([r for r in caplog.records if "status file" in r.getMessage()]) == 1
    assert read_status_file(tmp_path / "s.json") is not None     # the previous good file is intact
    w.close()


def real_collector(n):
    """A real MarketDataCollector (no network) with n coins and realistic per-coin state."""
    coins = [f"COIN{i}" for i in range(n)]
    collector, *_ = make_collector([], coins=("BTC",), raise_after=KeyboardInterrupt())
    collector._coins = coins
    collector._latest_bbo = {c: BboRecord(c, 1_700_000_000_000 + i, (100 + i) * PX, PX, 3, (101 + i) * PX, PX, 2)
                             for i, c in enumerate(coins)}
    collector._coin_bbo = {c: 10_000 + i for i, c in enumerate(coins)}
    collector._coin_trades = {c: 500 + i for i, c in enumerate(coins)}
    collector._last_msg_ms = {(ch, c): 4_599_000 for c in coins for ch in ("bbo", "trades")}
    return collector


def test_writing_300_coins_costs_the_collector_loop_under_5_ms_median(tmp_path):
    """What the collector's loop pays per due write with the REAL collector.snapshot() (building the
    snapshot included); serialising and the disk work happen on the writer thread."""
    collector = real_collector(300)
    w = StatusFileWriter(tmp_path / "status.json", every_s=0.0)
    times, end_to_end = [], []
    for i in range(60):
        t0 = time.perf_counter()
        assert w.maybe_write(collector.snapshot, QUOTES, float(i))
        times.append((time.perf_counter() - t0) * 1000)
        w.flush()
        end_to_end.append((time.perf_counter() - t0) * 1000)
    median = statistics.median(times)
    print(f"300-coin status write: loop cost median {median:.2f} ms max {max(times):.2f} ms; "
          f"end to end (incl. serialise, temp file, replace) median {statistics.median(end_to_end):.2f} ms; "
          f"{(tmp_path / 'status.json').stat().st_size} bytes")
    w.close()
    assert median < 5.0                     # ~0.4 ms here; generous so a busy machine cannot flake it
    assert snapshot_from_json(read_status_file(tmp_path / "status.json"))[0].coins == collector.snapshot().coins


def test_the_write_period_stretches_so_a_costly_write_stays_within_the_cpu_budget(tmp_path):
    w = StatusFileWriter(tmp_path / "s.json", every_s=2.0)
    assert w.maybe_write(make_snap, None, 0.0)
    w.flush()
    w._cost_s = 0.004                       # a 300-coin write on a slow disk: 4 ms = 0.2 % of 2 s
    assert w.maybe_write(make_snap, None, 2.0)       # period was set from the cost at the last write
    assert [w.maybe_write(make_snap, None, t) for t in (3.9, 5.9)] == [False, False]
    assert w.maybe_write(make_snap, None, 6.0)       # 2.0 + 4 ms / 0.1 % = 4 s later
    w.flush()                               # the writer thread sets _cost_s after each write: let it finish
    w._cost_s = 10.0                        # absurd: capped so `watch` does not call the file stale
    w.maybe_write(make_snap, None, 100.0)
    assert not w.maybe_write(make_snap, None, 104.9) and w.maybe_write(make_snap, None, 105.0)
    w.close()
    plain_writer = StatusFileWriter(tmp_path / "t.json", every_s=0.0)   # every_s=0: no budget logic
    plain_writer._cost_s = 10.0
    assert plain_writer.maybe_write(make_snap, None, 0.0) and plain_writer.maybe_write(make_snap, None, 0.0)
    plain_writer.close()


def test_compact_encoding_round_trips_odd_cases():
    odd = make_snap(2, coins_requested=["xyz:NVDA", "BTC", "EXTRA"])          # order/members differ
    coins = [CoinSnapshot("BTC", BboRecord("OTHER", 1, PX, PX, 1, PX, PX, 1), 1, 1, 1)]
    other = make_snap(1, coins=coins, coins_requested=["BTC"])
    for snap in (odd, other):
        assert snapshot_from_json(json.loads(json.dumps(snapshot_to_json(snap, None))))[0] == snap


def test_close_writes_the_pending_document_and_stops_the_thread(tmp_path):
    w = StatusFileWriter(tmp_path / "s.json")
    w.maybe_write(make_snap, None, 0.0)
    w.close()
    assert read_status_file(tmp_path / "s.json") is not None and not w._thread.is_alive()
    assert w.maybe_write(make_snap, None, 100.0) is False


def test_reader_tolerates_missing_and_partial_files(tmp_path):
    assert read_status_file(tmp_path / "nope.json") is None
    (tmp_path / "half.json").write_text('{"version": 1, "coins": [[')
    assert read_status_file(tmp_path / "half.json") is None
    (tmp_path / "list.json").write_text("[1, 2]")
    assert read_status_file(tmp_path / "list.json") is None


# -- collector wiring ------------------------------------------------------------------------------

class RecordingWriter:
    def __init__(self, fail=False):
        self.calls, self.fail, self.process = [], fail, None
        self.every_s = 0.05

    def maybe_write(self, snapshot_fn, quotes, now):
        self.calls.append((snapshot_fn(), quotes, now))
        if self.fail:
            raise RuntimeError("status bug")

    def set_process(self, cpu, rss):
        self.process = (cpu, rss)


def test_collector_calls_the_status_writer_each_tick_with_the_snapshot_and_quotes():
    writer = RecordingWriter()
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)], status_writer=writer, quotes=QUOTES,
                                   duration_s=0.3)
    collector.run()
    assert len(writer.calls) >= 3                      # every loop tick, not just once
    assert all(isinstance(s, CollectorSnapshot) and q is QUOTES for s, q, _ in writer.calls)


def test_collector_hands_its_own_cpu_and_memory_to_the_writer_at_the_status_tick():
    writer = RecordingWriter()
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)], status_writer=writer,
                                   status_every_s=0.05, duration_s=0.3)
    collector.run()
    assert writer.process is not None and writer.process[0] >= 0.0


def test_a_failing_status_writer_never_stops_collection_and_is_dropped(caplog):
    writer = RecordingWriter(fail=True)
    collector, tracker, *_ = make_collector([lambda ws: ws.connect(1_000)], status_writer=writer,
                                            duration_s=0.3)
    with caplog.at_level(logging.ERROR):
        collector.run()
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert len(writer.calls) == 1
    assert len([r for r in caplog.records if "status file" in r.getMessage()]) == 1


def test_collector_writes_a_real_status_file_without_any_dashboard(tmp_path):
    path = tmp_path / "status.json"
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)], duration_s=0.2,
                                   status_writer=StatusFileWriter(path, every_s=0.0), quotes=QUOTES)
    collector.run()
    collector._status_writer.close()
    snap, quotes = snapshot_from_json(read_status_file(path))
    assert quotes == QUOTES and snap.coins_requested == ["BTC"] and snap.connected


# -- CLI -------------------------------------------------------------------------------------------

def test_collect_and_watch_parse_status_file():
    parser = build_arg_parser()
    base = ["collect", "--coins", "BTC", "--hours", "1"]
    assert parser.parse_args(base).status_file == "logs/status.json"
    assert parser.parse_args([*base, "--status-file", ""]).status_file == ""
    assert parser.parse_args([*base, "--status-file", "x/s.json"]).status_file == "x/s.json"
    assert parser.parse_args(["watch"]).status_file == "logs/status.json"
    assert parser.parse_args(["watch", "--status-file", "a.json"]).status_file == "a.json"


@pytest.fixture
def _cli_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", "postgresql://u:p@localhost:5432/hl_general")
    root = logging.getLogger()
    handlers = list(root.handlers)
    yield
    for h in list(root.handlers):
        if h not in handlers:
            root.removeHandler(h)
            h.close()


def _collect_kwargs(argv):
    with patch("research.marketdata.collect_cli.MarketDataCollector") as collector_cls, \
            patch("research.marketdata.collect_cli.HyperliquidMarketClient"), \
            patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None),             patch("research.marketdata.collect_cli.resolve_quotes", return_value=QUOTES):
        collector_cls.return_value.run.return_value = 1
        main(argv)
    return collector_cls.call_args.kwargs


def test_collect_passes_a_status_writer_headless_or_not_and_empty_disables_it(_cli_env):
    kwargs = _collect_kwargs(["collect", "--coins", "BTC", "--hours", "1"])
    assert isinstance(kwargs["status_writer"], StatusFileWriter)
    assert str(kwargs["status_writer"].path) == os.path.join("logs", "status.json")
    assert kwargs["quotes"] is QUOTES and kwargs["ui"] is None       # headless: no dashboard, still a file
    assert not any(isinstance(h, EventBuffer) for h in logging.getLogger().handlers)   # cleaned up
    kwargs = _collect_kwargs(["collect", "--coins", "BTC", "--hours", "1", "--status-file", ""])
    assert "status_writer" not in kwargs
    kwargs = _collect_kwargs(["collect", "--coins", "BTC", "--hours", "1", "--status-file", "x.json"])
    assert str(kwargs["status_writer"].path) == "x.json"


# -- watch -----------------------------------------------------------------------------------------

def write_fixture(path, *, written_at_ms, snap=None, cpu=37.5, rss=412.0, events=(), errors=0):
    doc = snapshot_to_json(snap or make_snap(3), QUOTES)
    doc.update(written_at=written_at_ms, process={"cpu_pct": cpu, "rss_mb": rss},
               events=[list(e) for e in events], errors=errors)
    path.write_text(json.dumps(doc))


def plain(text):
    return ANSI.sub("", text)


class Tty(io.StringIO):
    def isatty(self):
        return True


def run_tty(source, keys, *, view=None, ticks_before_keys=2):
    """Drive run_watch on a fake terminal: ``keys`` are fed one per key poll after some ticks."""
    pending = list(keys)
    polls = {"n": 0}

    def key_source():
        polls["n"] += 1
        if polls["n"] > ticks_before_keys and pending:
            return pending.pop(0)
        return None
    out = Tty()
    with patch.object(collect_cli, "dashboard_supported", return_value=True):
        code = run_watch(type("A", (), {"status_file": "unused"})(), stream=out, key_source=key_source,
                         size=lambda: (120, 40), source=source, view=view, poll_s=0, sleep=lambda s: None)
    return code, out.getvalue()


def test_watch_renders_the_coin_table_and_the_collectors_own_numbers(tmp_path):
    path = tmp_path / "status.json"
    now_ms = 4_600_000 + 3_000
    write_fixture(path, written_at_ms=now_ms, events=[("12:00:01", logging.WARNING, "db retry")], errors=2)
    source = StatusWatcher(path, clock=lambda: now_ms / 1000 + 1)
    code, out = run_tty(source, ["q"])
    text = plain(out)
    assert code == 0
    assert " BTC " in text and "73748" in text and "USDH/USDC" in text and "xyz:NVDA" in text
    assert "cpu 37.5%" in text and "mem 412 MB" in text          # the collector's, not this process's
    assert "db retry" in text and "2 errors" in text
    assert "STALE" not in text and "RUNNING" in text
    assert "\x1b[?1049h" in out and out.rstrip().endswith("\x1b[?1049l")   # alt screen entered and restored


def test_watch_shows_stale_in_red_with_the_age_when_the_file_is_over_10_seconds_old(tmp_path):
    path = tmp_path / "status.json"
    write_fixture(path, written_at_ms=1_000_000)
    source = StatusWatcher(path, clock=lambda: 1_000.0 + 30)
    code, out = run_tty(source, ["q"])
    assert code == 0 and "STALE 30s" in plain(out) and " BTC " in plain(out)
    assert "[31;1m hl collector | run 12 | STALE 30s " in out      # red title
    fresh = StatusWatcher(path, clock=lambda: 1_000.0 + 9)
    assert "STALE" not in plain(run_tty(fresh, ["q"])[1])


def test_watch_without_a_status_file_says_so_and_keeps_polling(tmp_path):
    path = tmp_path / "later.json"
    reads = []

    class Source(StatusWatcher):
        def _refresh(self):
            reads.append(self.path.exists())
            super()._refresh()
    source = Source(path, clock=lambda: 1_000.0, min_interval_s=0.0)
    pending = ["q"]
    polls = {"n": 0}

    def key_source():
        polls["n"] += 1
        if polls["n"] == 3:
            write_fixture(path, written_at_ms=1_000_000)     # the collector starts mid-watch
        return pending.pop(0) if polls["n"] > 4 else None
    out = Tty()
    with patch.object(collect_cli, "dashboard_supported", return_value=True):
        run_watch(type("A", (), {"status_file": str(path)})(), stream=out, key_source=key_source,
                  size=lambda: (120, 40), source=source, poll_s=0, sleep=lambda s: None,
                  redraw_interval_s=0)
    text = plain(out.getvalue())
    assert "no status file yet" in text                      # shown first, without crashing
    assert " BTC " in text                                   # then picked up the file
    assert text.index("no status file yet") < text.index(" BTC ")
    assert reads[0] is False and reads[-1] is True


def test_watch_keeps_the_last_frame_when_a_read_hits_a_partial_file(tmp_path):
    path = tmp_path / "status.json"
    write_fixture(path, written_at_ms=1_000_000)
    clock = {"t": 1_001.0, "m": 0.0}
    source = StatusWatcher(path, clock=lambda: clock["t"], monotonic=lambda: clock["m"])
    assert isinstance(source(), RemoteFrame)
    path.write_text('{"version": 1, "coins": [[')            # mid-write garbage (e.g. a non-atomic copy)
    clock["m"] += 2.0
    frame = source()
    assert isinstance(frame, RemoteFrame) and frame.stale_age_s is None   # last good frame, still fresh
    clock["t"] += 20
    clock["m"] += 2.0
    assert source().stale_age_s == pytest.approx(21.0)       # age keeps growing: visibly STALE
    path.write_text("not json at all")
    assert isinstance(StatusWatcher(path)(), str)            # never a good read: a message, no crash


def test_watch_reads_the_file_at_most_once_a_second(tmp_path):
    path = tmp_path / "status.json"
    write_fixture(path, written_at_ms=1_000_000)
    clock = {"m": 0.0}
    reads = []
    source = StatusWatcher(path, clock=lambda: 1_000.0, monotonic=lambda: clock["m"])
    real = collect_cli.read_status_file
    with patch.object(collect_cli, "read_status_file", lambda p: reads.append(1) or real(p)):
        for _ in range(10):                                   # keys are polled every 0.2 s
            source()
            clock["m"] += 0.2
    assert len(reads) == 2                                    # at t=0 and t=1.0 (within 2 s)


def test_q_escape_and_ctrl_c_quit_and_restore_the_terminal(tmp_path):
    path = tmp_path / "status.json"
    write_fixture(path, written_at_ms=1_000_000)
    for key in ("q", "\x1b", "\x03"):
        source = StatusWatcher(path, clock=lambda: 1_000.0)
        code, out = run_tty(source, [key])
        assert code == 0 and out.rstrip().endswith("\x1b[?1049l"), key

    def interrupt():
        raise KeyboardInterrupt
    out = Tty()
    with patch.object(collect_cli, "dashboard_supported", return_value=True):
        code = run_watch(type("A", (), {"status_file": "x"})(), stream=out, key_source=lambda: None,
                         size=lambda: (120, 40), source=StatusWatcher(path, clock=lambda: 1_000.0),
                         poll_s=0, sleep=lambda s: interrupt())
    assert code == 0 and out.getvalue().rstrip().endswith("\x1b[?1049l")


def test_i_without_a_database_url_shows_a_message_instead_of_loading():
    view = collect_cli._overview_view({})
    view.open()
    view._thread.join(5)
    assert view.inventory is not None and "MARKET_DATA_DATABASE_URL is not set" in view.inventory.error


def test_the_i_key_opens_the_overview_in_watch_and_q_still_quits(tmp_path):
    path = tmp_path / "status.json"
    write_fixture(path, written_at_ms=1_000_000)
    view = collect_cli._overview_view({})
    code, out = run_tty(StatusWatcher(path, clock=lambda: 1_000.0), ["i", None, "q"], view=view,
                        ticks_before_keys=1)
    assert code == 0 and out.rstrip().endswith("[?1049l")


def test_i_with_a_database_url_loads_through_load_inventory(tmp_path):
    seen = {}

    def fake_load(factory, client, **kw):
        seen["called"] = True
        raise RuntimeError("stop here")
    with patch.object(collect_cli, "load_inventory", fake_load), \
            patch.object(collect_cli, "HyperliquidMarketClient"), patch.object(collect_cli, "create_engine"):
        view = collect_cli._overview_view({"MARKET_DATA_DATABASE_URL": "postgresql://u:p@localhost/hl_general"})
        view.open()
        view._thread.join(5)
    assert seen == {"called": True}


def test_watch_not_on_a_terminal_prints_one_plain_frame_and_exits(tmp_path, capsys):
    path = tmp_path / "status.json"
    write_fixture(path, written_at_ms=1_000_000, snap=make_snap(3))
    out = io.StringIO()
    code = run_watch(type("A", (), {"status_file": str(path)})(), stream=out)
    text = out.getvalue()
    assert code == 0 and "\x1b" not in text
    assert " BTC " in text and "USDH/USDC" in text and "cpu 37.5%" in text
    assert text.count("hl collector") == 1 and "STALE" in text    # the fixture is long dead
    out = io.StringIO()
    assert run_watch(type("A", (), {"status_file": str(tmp_path / "none.json")})(), stream=out) == 1
    assert "no status file yet" in out.getvalue()


def test_watch_main_exits_1_without_a_file(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["watch", "--status-file", str(tmp_path / "none.json")])
    assert exc.value.code == 1
    assert "no status file yet" in capsys.readouterr().out


# -- dashboard changes -----------------------------------------------------------------------------

def test_render_stale_title_and_remote_hints():
    lines = [plain(line) for line in render(make_snap(), Extras({}), width=110, color=False,
                                            stale_age_s=125.0, remote=True)]
    assert "STALE 2m05s" in lines[0] and "RUNNING" not in lines[0]
    assert "[q] quit" in lines[-1] and "[d] hide" not in lines[-1]
    red = render(make_snap(), Extras({}), width=110, stale_age_s=125.0, remote=True)
    assert red[0].startswith("\x1b[31m")
    normal = [plain(line) for line in render(make_snap(), Extras({}), width=110, color=False)]
    assert "RUNNING" in normal[0] and "[d] hide dashboard" in normal[-1]


def test_remote_frame_uses_the_collectors_numbers_not_the_local_process():
    out = Tty()
    dash = TerminalDashboard(None, stream=out, key_source=lambda: None, size=lambda: (120, 40),
                             quick_edit_guard=False)
    from research.marketdata.status_file import RemoteExtras
    frame = RemoteFrame(make_snap(3), QUOTES, RemoteExtras(55.5, 999.0, (("01:02:03", logging.ERROR, "boom"),), 3))
    with patch("research.marketdata.dashboard.rss_mb", return_value=1.0):
        dash.tick(frame)
    dash.close()
    text = plain(out.getvalue())
    assert "cpu 55.5%" in text and "mem 999 MB" in text and "boom" in text and "3 errors" in text
    assert "mem 1 MB" not in text and "USDH/USDC" in text         # quotes come from the frame


def test_remote_rates_use_the_collectors_clock():
    out = Tty()
    dash = TerminalDashboard(None, stream=out, key_source=lambda: None, size=lambda: (120, 40),
                             quick_edit_guard=False, redraw_interval_s=0)
    from research.marketdata.status_file import RemoteExtras
    extras = RemoteExtras()
    first = make_snap(1)
    later = make_snap(1, now_ms=first.now_ms + 2_000,
                      coins=[CoinSnapshot("BTC", first.coins[0].bbo, 5_040, 400, 4_599_500)])
    dash.tick(RemoteFrame(first, None, extras))
    dash.tick(RemoteFrame(later, None, extras))                   # 40 bbo in 2 s of collector time
    last = plain(out.getvalue()).split("hl collector")[-1]
    btc = next(line for line in last.splitlines() if " BTC " in line)
    assert " 20.0 " in btc
    dash.close()


def test_dashboard_draws_a_message_source():
    out = Tty()
    dash = TerminalDashboard(None, stream=out, key_source=lambda: None, size=lambda: (80, 24),
                             quick_edit_guard=False)
    dash.tick(lambda: "no status file yet (logs/status.json)")
    dash.close()
    assert "no status file yet" in plain(out.getvalue())


def test_a_stale_file_does_not_grow_the_rate_history_and_rates_recover():
    out = Tty()
    dash = TerminalDashboard(None, stream=out, key_source=lambda: None, size=lambda: (120, 40),
                             quick_edit_guard=False, redraw_interval_s=0)
    from research.marketdata.status_file import RemoteExtras
    extras = RemoteExtras()
    first = make_snap(1)
    for _ in range(1500):                                     # the collector died: now_ms never advances
        dash.tick(RemoteFrame(first, None, extras))
    assert len(dash._history) <= 2
    later = make_snap(1, now_ms=first.now_ms + 60_000,
                      coins=[CoinSnapshot("BTC", first.coins[0].bbo, 5_000 + 600, 400, 4_599_500)])
    dash.tick(RemoteFrame(later, None, extras))               # it comes back
    even_later = make_snap(1, now_ms=first.now_ms + 62_000,
                           coins=[CoinSnapshot("BTC", first.coins[0].bbo, 5_000 + 640, 400, 4_599_500)])
    dash.tick(RemoteFrame(even_later, None, extras))
    assert len(dash._history) <= 3
    btc = next(line for line in plain(out.getvalue()).split("hl collector")[-1].splitlines() if " BTC " in line)
    assert " 20.0 " in btc                                    # 40 bbo in 2 s, not skewed by the stale spell
    restarted = make_snap(1, now_ms=first.now_ms - 5_000)     # clock went back (collector restarted)
    dash.tick(RemoteFrame(restarted, None, extras))
    assert len(dash._history) == 1
    dash.close()
