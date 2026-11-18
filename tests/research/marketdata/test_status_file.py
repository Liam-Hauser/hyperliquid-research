"""Status file + `watch`: no websocket, no database, no real terminal."""
import io
import json
import logging
import os
import re
import statistics
import threading
import time
from dataclasses import replace
from unittest.mock import patch

import pytest

from _fakes import PX, QUOTES, big_snap, make_collector, make_snap
from research.cli import main
from research.marketdata import collect_cli
from research.marketdata.collect_cli import StatusWatcher, run_watch
from research.marketdata import status_file
from research.marketdata.collector import CoinSnapshot, CollectorSnapshot
from research.marketdata.dashboard import EventBuffer, RemoteFrame, TerminalDashboard, render
from research.marketdata.parsers import BboRecord
from research.marketdata.stablecoins import NO_QUOTES
from research.marketdata.status_file import (
    Extras, StatusFileWriter, parse_status, quotes_to_json, read_status_file, snapshot_to_json, status_age_s,
)

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# -- JSON round trip -------------------------------------------------------------------------------

def good_doc(**kw):
    return {**snapshot_to_json(make_snap(), quotes_to_json(NO_QUOTES)), **kw}


def through_json(snap, quotes=NO_QUOTES):
    return parse_status(json.loads(json.dumps(snapshot_to_json(snap, quotes_to_json(quotes)))))


def test_round_trip_is_exact_through_real_json():
    snap = make_snap(3)
    doc = json.loads(json.dumps(snapshot_to_json(snap, quotes_to_json(QUOTES))))
    assert through_json(snap, QUOTES) == (snap, QUOTES, Extras())
    assert doc["version"] == 2
    assert doc["coins"][0] == ["BTC", 73748 * PX, 73749 * PX, 5_000, 400, 4_599_500]   # the whole row
    assert "channels" not in doc and "coins_requested" not in doc
    assert doc["quotes"]["stable_of"] == {"xyz:NVDA": "USDH"}          # USDC coins are not written
    back = through_json(snap, QUOTES)[0]
    assert back.coins[1].bid_px is None and back.coins[2].ask_px is None and back.coins[1].last_msg_ms is None
    assert (back.malformed, back.disk_free_gb) == (7, 123.456)
    assert type(back.coins[0].bid_px) is int and type(back.started_ms) is int


def test_round_trip_without_quotes_and_with_defaults():
    snap = make_snap(1, run_id=None, started_ms=None, connected=False, down_since_ms=5, disk_free_gb=None,
                     connected_since_ms=None)
    assert through_json(snap) == (snap, NO_QUOTES, Extras())


@pytest.mark.parametrize("doc", [
    {}, {"version": 1}, {"version": 2}, None, [], "x",
    good_doc(version=1), good_doc(coins="x"), good_doc(coins=[[1]]), good_doc(quotes=None),
    good_doc(events=[[1]]),
])
def test_parse_status_raises_only_value_error(doc):
    with pytest.raises(ValueError):
        parse_status(doc)


def test_status_age_is_none_unless_the_write_time_is_a_finite_number():
    assert status_age_s({"written_at": 1_000_000}, 1_030.0) == pytest.approx(30.0)
    assert status_age_s({"written_at": 1_000_000}, 990.0) == 0.0               # a clock a little behind
    for bad in ({}, {"written_at": None}, {"written_at": "soon"}, {"written_at": float("nan")},
                {"written_at": float("inf")}, None):
        assert status_age_s(bad, 1_000.0) is None, bad


# -- writer ----------------------------------------------------------------------------------------

def test_writer_writes_at_most_every_every_s_and_builds_the_snapshot_only_when_due(tmp_path, monkeypatch):
    path = tmp_path / "status.json"
    monkeypatch.setattr(status_file, "_wall_ms", lambda: 42)
    w = StatusFileWriter(path, every_s=2.0, quotes=QUOTES)
    built = []

    def fn():
        built.append(1)
        return make_snap()
    assert w.maybe_write(fn, 100.0) is True
    assert w.flush()
    assert [w.maybe_write(fn, 100.0 + t) for t in (0.1, 1.0, 1.99)] == [False] * 3
    assert len(built) == 1
    assert w.maybe_write(fn, 102.0) is True
    assert w.flush() and len(built) == 2 and w.writes == 2
    doc = read_status_file(path)
    assert doc["written_at"] == 42 and doc["process"] == {"cpu_pct": None, "rss_mb": None}
    assert parse_status(doc) == (make_snap(), QUOTES, Extras())
    assert not (tmp_path / "status.json.tmp").exists()


def test_writer_adds_process_numbers_and_events(tmp_path):
    events = EventBuffer()
    events.emit(logging.LogRecord("x", logging.WARNING, "f", 1, "disk is %s", ("slow",), None))
    events.emit(logging.LogRecord("x", logging.ERROR, "f", 1, "write failed", (), None))
    w = StatusFileWriter(tmp_path / "s.json", events=events)
    w.set_process(12.5, 340.0)
    w.maybe_write(make_snap, 0.0)
    assert w.flush()
    extras = parse_status(read_status_file(tmp_path / "s.json"))[2]
    assert (extras.cpu_pct, extras.rss_mb, extras.errors) == (12.5, 340.0, 1)
    assert [(lvl, msg) for _, lvl, msg in extras.events] == [
        (logging.WARNING, "disk is slow"), (logging.ERROR, "write failed")]


def test_a_reader_looping_during_200_writes_always_sees_valid_json(tmp_path):
    path = tmp_path / "status.json"
    w = StatusFileWriter(path, every_s=0.0)
    snap = big_snap(50)
    w.maybe_write(lambda: snap, 0.0)          # the file exists from the start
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
                parse_status(json.loads(raw))
                seen["ok"] += 1
            except Exception:  # noqa: BLE001
                seen["bad"] += 1
    t = threading.Thread(target=reader)
    t.start()
    try:
        for i in range(200):
            w.maybe_write(lambda: snap, float(i + 1))
            w.flush()                                    # every one of the 200 really hits the disk
    finally:
        stop.set()
        t.join()
    assert seen["bad"] == 0 and seen["ok"] > 0
    assert w.writes > 100                                # most writes got through despite the reader
    w.close()
    assert parse_status(read_status_file(path))[0] == snap


def test_write_error_is_logged_once_and_never_raised(tmp_path, caplog):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, so the parent directory cannot be created")
    w = StatusFileWriter(blocker / "sub" / "status.json", every_s=0.0)
    with caplog.at_level(logging.WARNING):
        results = [w.maybe_write(make_snap, float(i)) for i in range(5)]   # never raises
        assert w.flush()
    assert all(isinstance(r, bool) for r in results) and w.writes == 0
    warnings = [r for r in caplog.records if "status file" in r.getMessage()]
    assert len(warnings) == 1


def test_a_failing_snapshot_function_is_logged_once_and_never_raised(tmp_path, caplog):
    w = StatusFileWriter(tmp_path / "s.json", every_s=0.0)

    def boom():
        raise RuntimeError("snapshot bug")
    with caplog.at_level(logging.WARNING):
        assert [w.maybe_write(boom, float(i)) for i in range(3)] == [False] * 3
    assert len([r for r in caplog.records if "status file" in r.getMessage()]) == 1


def test_replace_retries_when_a_reader_holds_the_file_then_gives_up(tmp_path, caplog, monkeypatch):
    real_replace, calls = os.replace, []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        real_replace(src, dst)
    sleeps = []
    monkeypatch.setattr(status_file.time, "sleep", sleeps.append)
    w = StatusFileWriter(tmp_path / "s.json", every_s=0.0)
    with patch("research.marketdata.status_file.os.replace", flaky):
        assert w.maybe_write(make_snap, 0.0) is True
        assert w.flush()
    assert len(calls) == 3 and len(sleeps) == 2 and read_status_file(tmp_path / "s.json") is not None

    def always(src, dst):
        raise PermissionError("in use")
    with patch("research.marketdata.status_file.os.replace", always), caplog.at_level(logging.WARNING):
        w.maybe_write(make_snap, 1.0)
        w.flush()
        w.maybe_write(make_snap, 2.0)
        w.flush()
    assert w.writes == 1
    assert len([r for r in caplog.records if "status file" in r.getMessage()]) == 1
    assert read_status_file(tmp_path / "s.json") is not None     # the previous good file is intact
    w.close()


def real_collector(n):
    """A real MarketDataCollector (no network) with n coins and realistic per-coin state."""
    coins = [f"COIN{i}" for i in range(n)]
    collector, *_ = make_collector([], coins=("BTC",))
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
    w = StatusFileWriter(tmp_path / "status.json", every_s=0.0, quotes=QUOTES)
    times, end_to_end = [], []
    for i in range(60):
        t0 = time.perf_counter()
        assert w.maybe_write(collector.snapshot, float(i))
        times.append((time.perf_counter() - t0) * 1000)
        w.flush()
        end_to_end.append((time.perf_counter() - t0) * 1000)
    median = statistics.median(times)
    print(f"300-coin status write: loop cost median {median:.2f} ms max {max(times):.2f} ms; "
          f"end to end (incl. serialise, temp file, replace) median {statistics.median(end_to_end):.2f} ms; "
          f"{(tmp_path / 'status.json').stat().st_size} bytes")
    w.close()
    assert median < 5.0                     # ~0.4 ms here; generous so a busy machine cannot flake it
    assert parse_status(read_status_file(tmp_path / "status.json"))[0].coins == collector.snapshot().coins


def test_the_write_period_stretches_so_a_costly_write_stays_within_the_cpu_budget(tmp_path):
    w = StatusFileWriter(tmp_path / "s.json", every_s=2.0)
    assert w.maybe_write(make_snap, 0.0)
    w.flush()
    w._cost_s = 0.004                       # a 300-coin write on a slow disk: 4 ms = 0.2 % of 2 s
    assert w.maybe_write(make_snap, 2.0)       # period was set from the cost at the last write
    assert [w.maybe_write(make_snap, t) for t in (3.9, 5.9)] == [False, False]
    assert w.maybe_write(make_snap, 6.0)       # 2.0 + 4 ms / 0.1 % = 4 s later
    w.flush()                               # the writer thread sets _cost_s after each write: let it finish
    w._cost_s = 10.0                        # absurd: capped so `watch` does not call the file stale
    w.maybe_write(make_snap, 100.0)
    assert not w.maybe_write(make_snap, 104.9) and w.maybe_write(make_snap, 105.0)
    w.close()
    plain_writer = StatusFileWriter(tmp_path / "t.json", every_s=0.0)   # every_s=0: no budget logic
    plain_writer._cost_s = 10.0
    assert plain_writer.maybe_write(make_snap, 0.0) and plain_writer.maybe_write(make_snap, 0.0)
    plain_writer.close()


def test_close_writes_the_pending_document_and_stops_the_thread(tmp_path):
    w = StatusFileWriter(tmp_path / "s.json")
    w.maybe_write(make_snap, 0.0)
    w.close()
    assert read_status_file(tmp_path / "s.json") is not None and not w._thread.is_alive()
    assert w.maybe_write(make_snap, 100.0) is False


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

    def maybe_write(self, snapshot_fn, now):
        self.calls.append((snapshot_fn(), now))
        if self.fail:
            raise RuntimeError("status bug")

    def set_process(self, cpu, rss):
        self.process = (cpu, rss)


def test_collector_calls_the_status_writer_each_tick_with_the_snapshot():
    writer = RecordingWriter()
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)], status_writer=writer, duration_s=0.3)
    collector.run()
    assert len(writer.calls) >= 3                      # every loop tick, not just once
    assert all(isinstance(snap, CollectorSnapshot) for snap, _ in writer.calls)


def test_collector_hands_its_own_cpu_and_memory_to_the_writer_at_the_status_tick():
    writer = RecordingWriter()
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)], status_writer=writer,
                                   status_every_s=0.05, duration_s=0.3)
    collector.run()
    assert writer.process is not None and writer.process[0] >= 0.0


def test_a_failing_status_writer_never_stops_collection_and_is_dropped(caplog):
    writer = RecordingWriter(fail=True)
    collector, _, tracker, *_ = make_collector([lambda ws: ws.connect(1_000)], status_writer=writer,
                                            duration_s=0.3)
    with caplog.at_level(logging.ERROR):
        collector.run()
    assert tracker.named("end_run")[0][3] == "shutdown"
    assert len(writer.calls) == 1
    assert len([r for r in caplog.records if "status file" in r.getMessage()]) == 1


def test_collector_writes_a_real_status_file_without_any_dashboard(tmp_path):
    path = tmp_path / "status.json"
    collector, *_ = make_collector([lambda ws: ws.connect(1_000)], duration_s=0.2,
                                   status_writer=StatusFileWriter(path, every_s=0.0))
    collector.run()
    collector._status_writer.close()
    snap, quotes, _ = parse_status(read_status_file(path))
    assert quotes == NO_QUOTES and [c.coin for c in snap.coins] == ["BTC"] and snap.connected


# -- CLI -------------------------------------------------------------------------------------------

def _collect_kwargs(patched, argv):
    with patch("research.marketdata.collect_cli._postgres_data_dir", return_value=None), \
            patch("research.marketdata.collect_cli.resolve_quotes", return_value=QUOTES):
        main(argv)
    return patched.call_args.kwargs


@pytest.mark.usefixtures("isolated", "db_url")
def test_collect_passes_a_status_writer_headless_or_not_and_empty_disables_it(patched):
    kwargs = _collect_kwargs(patched, ["collect", "--coins", "BTC", "--hours", "1"])
    assert isinstance(kwargs["status_writer"], StatusFileWriter)
    assert str(kwargs["status_writer"].path) == os.path.join("logs", "status.json")
    assert kwargs["ui"] is None                                      # headless: no dashboard, still a file
    assert not any(isinstance(h, EventBuffer) for h in logging.getLogger().handlers)   # cleaned up
    kwargs = _collect_kwargs(patched, ["collect", "--coins", "BTC", "--hours", "1", "--status-file", ""])
    assert "status_writer" not in kwargs
    kwargs = _collect_kwargs(patched, ["collect", "--coins", "BTC", "--hours", "1", "--status-file", "x.json"])
    assert str(kwargs["status_writer"].path) == "x.json"


# -- watch -----------------------------------------------------------------------------------------

def write_fixture(path, *, written_at_ms, snap=None, cpu=37.5, rss=412.0, events=(), errors=0):
    doc = snapshot_to_json(snap or make_snap(3), quotes_to_json(QUOTES))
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
    source = StatusWatcher(path, clock=lambda: 1_000.0)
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


def test_watch_keeps_the_last_frame_when_a_read_hits_a_partial_file(tmp_path):
    path = tmp_path / "status.json"
    write_fixture(path, written_at_ms=1_000_000)
    clock = {"t": 1_001.0}
    source = StatusWatcher(path, clock=lambda: clock["t"])
    assert isinstance(source(), RemoteFrame)
    path.write_text('{"version": 1, "coins": [[')            # mid-write garbage (e.g. a non-atomic copy)
    frame = source()
    assert isinstance(frame, RemoteFrame) and frame.age_s == pytest.approx(1.0)   # last good frame, still fresh
    clock["t"] += 20
    assert source().age_s == pytest.approx(21.0)             # age keeps growing: visibly STALE
    path.write_text("not json at all")
    assert isinstance(StatusWatcher(path)(), str)            # never a good read: a message, no crash


def test_watch_parses_again_only_after_the_file_changed(tmp_path):
    path = tmp_path / "status.json"
    write_fixture(path, written_at_ms=1_000_000)
    source = StatusWatcher(path, clock=lambda: 1_000.0)
    parses, real = [], collect_cli.parse_status
    with patch.object(collect_cli, "parse_status", lambda doc: parses.append(1) or real(doc)):
        first = source()
        for _ in range(10):                                   # keys are polled every 0.2 s
            frame = source()
        assert len(parses) == 1 and frame.snap is first.snap
        write_fixture(path, written_at_ms=1_002_000)
        assert source().snap is not first.snap and len(parses) == 2


def test_watch_shows_a_file_without_a_valid_write_time_as_stale(tmp_path):
    path = tmp_path / "status.json"
    write_fixture(path, written_at_ms=float("nan"))
    code, out = run_tty(StatusWatcher(path, clock=lambda: 1_000.0), ["q"])
    text = plain(out)
    assert code == 0 and "STALE" in text and "RUNNING" not in text and " BTC " in text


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
            patch.object(collect_cli, "default_client"), patch("research.db.create_engine"):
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


def test_watch_plain_output_converts_to_usdc_with_the_quotes_the_collector_wrote(tmp_path):
    path = tmp_path / "status.json"
    coins = [CoinSnapshot("BTC", 100 * PX, 102 * PX, 11, 1, 4_599_500),
             CoinSnapshot("xyz:NVDA", 230 * PX, 232 * PX, 12, 2, 4_599_500),
             CoinSnapshot("@230", 99 * PX // 100, 101 * PX // 100, 13, 3, 4_599_500)]   # USDH/USDC mid 1.0
    writer = StatusFileWriter(path, every_s=0.0, quotes=QUOTES)
    writer.maybe_write(lambda: make_snap(0, coins=coins), 0.0)
    writer.close()
    out = io.StringIO()
    assert run_watch(type("A", (), {"status_file": str(path)})(), stream=out) == 0
    lines = out.getvalue().splitlines()
    assert "stable" in next(line for line in lines if "mid USDC" in line)
    nvda = next(line for line in lines if "xyz:NVDA" in line).split()
    assert "USDH" in nvda and nvda.count("231") == 2                  # mid, and mid in USDC (pair at 1.0)
    assert "USDH/USDC" in out.getvalue() and "@230" not in out.getvalue()


def test_watch_main_exits_1_without_a_file(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["watch", "--status-file", str(tmp_path / "none.json")])
    assert exc.value.code == 1
    assert "no status file yet" in capsys.readouterr().out


# -- dashboard changes -----------------------------------------------------------------------------

def test_render_stale_title_and_remote_hints():
    lines = [plain(line) for line in render(make_snap(), Extras(), width=110, color=False,
                                            age_s=125.0, remote=True)]
    assert "STALE 2m05s" in lines[0] and "RUNNING" not in lines[0]
    assert "[q] quit" in lines[-1] and "[d] hide" not in lines[-1]
    red = render(make_snap(), Extras(), width=110, age_s=125.0, remote=True)
    assert red[0].startswith("\x1b[31m")
    unknown = plain(render(make_snap(), Extras(), width=110, color=False, age_s=None, remote=True)[0])
    assert "STALE" in unknown and not re.search(r"STALE \d", unknown) and "RUNNING" not in unknown   # no age to show
    fresh = plain(render(make_snap(), Extras(), width=110, color=False, age_s=9.0, remote=True)[0])
    assert "RUNNING" in fresh
    normal = [plain(line) for line in render(make_snap(), Extras(), width=110, color=False)]
    assert "RUNNING" in normal[0] and "[d] hide dashboard" in normal[-1]


def test_remote_frame_uses_the_collectors_numbers_not_the_local_process():
    out = Tty()
    dash = TerminalDashboard(None, stream=out, key_source=lambda: None, size=lambda: (120, 40),
                             quick_edit_guard=False)
    frame = RemoteFrame(make_snap(3), QUOTES, Extras(55.5, 999.0, (("01:02:03", logging.ERROR, "boom"),), 3), 1.0)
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
    first = make_snap(1)
    later = make_snap(1, now_ms=first.now_ms + 2_000, coins=[replace(first.coins[0], bbo_count=5_040)])
    dash.tick(RemoteFrame(first, NO_QUOTES, Extras(), 1.0))
    dash.tick(RemoteFrame(later, NO_QUOTES, Extras(), 1.0))       # 40 bbo in 2 s of collector time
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
    first = make_snap(1)
    for _ in range(1500):                                     # the collector died: now_ms never advances
        dash.tick(RemoteFrame(first, NO_QUOTES, Extras(), 1.0))
    assert len(dash._history) <= 2
    later = make_snap(1, now_ms=first.now_ms + 60_000, coins=[replace(first.coins[0], bbo_count=5_600)])
    dash.tick(RemoteFrame(later, NO_QUOTES, Extras(), 1.0))   # it comes back
    even_later = make_snap(1, now_ms=first.now_ms + 62_000, coins=[replace(first.coins[0], bbo_count=5_640)])
    dash.tick(RemoteFrame(even_later, NO_QUOTES, Extras(), 1.0))
    assert len(dash._history) <= 3
    btc = next(line for line in plain(out.getvalue()).split("hl collector")[-1].splitlines() if " BTC " in line)
    assert " 20.0 " in btc                                    # 40 bbo in 2 s, not skewed by the stale spell
    restarted = make_snap(1, now_ms=first.now_ms - 5_000)     # clock went back (collector restarted)
    dash.tick(RemoteFrame(restarted, NO_QUOTES, Extras(), 1.0))
    assert len(dash._history) == 1
    dash.close()
