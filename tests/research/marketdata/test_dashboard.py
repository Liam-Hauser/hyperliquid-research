"""Dashboard rendering and terminal driver; no real terminal, network or database."""
import io
import logging
import re

from _fakes import Keys, make_snap
from research.marketdata.status_file import CoinSnapshot
from research.marketdata.dashboard import EventBuffer, Extras, TerminalDashboard, render

PX = 10**8
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def snap(**kw):
    """A healthy hour-old run: BTC live, para:CRWD quiet for 41 minutes."""
    coins = [
        CoinSnapshot("BTC", 73748 * PX, 73749 * PX, 5_000, 400, 4_600_000 - 500),
        CoinSnapshot("para:CRWD", 22420 * PX // 100, 23103 * PX // 100, 3, 1, 4_600_000 - 2_460_000),
    ]
    base = dict(
        elapsed_s=3_600.0, reconnects=0, outages=0, outage_ms=0,
        writer={"written": {"bbo": 1_204_331, "trades": 98_412}, "queued": 12, "quarantined": 0,
                "failed_attempts": 0, "alive": True},
        dropped_unattributed=0, coins=coins, malformed=0, disk_free_gb=None)
    base.update(kw)
    return make_snap(0, **base)


def plain(lines):
    return [ANSI.sub("", line) for line in lines]


def test_render_shows_state_progress_coins_and_summary():
    lines = plain(render(snap(), Extras(), width=110, color=False, rates={"BTC": 11.2}))
    text = "\n".join(lines)
    assert "hl collector · run 12 · RUNNING" in lines[0] and lines[0].startswith("=")
    assert "elapsed 1h00m / 24h00m" in text and "4%" in text
    assert "● connected 1h00m" in text and "outages 0" in text
    assert "written 1,204,331 bbo · 98,412 trades" in text
    btc = next(line for line in lines if " BTC " in line)
    assert "73748" in btc and "73749" in btc and " 0.1 " in btc and "11.2" in btc and "5,000" in btc
    crwd = next(line for line in lines if "para:CRWD" in line)
    assert "41m00s" in crwd                       # quiet coin: last message 41 min ago
    assert "0 errors · 0 outages · 1h00m" in lines[-2]
    assert all(len(line) <= 110 for line in lines)


def test_colors_follow_health():
    green = render(snap(), Extras(), width=110)
    assert green[0].startswith("\x1b[32m") and green[-2].startswith("\x1b[32m")
    crwd = next(line for line in green if "para:CRWD" in line)
    assert crwd.startswith("\x1b[33m")                                  # quiet coin: yellow dot
    down = render(snap(connected=False, down_since_ms=4_590_000, outages=1, outage_ms=1_800),
                  Extras(), width=110)
    assert "RECONNECTING" in ANSI.sub("", down[0]) and down[0].startswith("\x1b[31m")
    assert "2 outages" in ANSI.sub("", down[-2])                        # 1 done + 1 ongoing
    assert down[-2].startswith("\x1b[33m")                               # outages -> yellow bar
    err = render(snap(), Extras(errors=2), width=110)
    assert err[-2].startswith("\x1b[31m") and "2 errors" in ANSI.sub("", err[-2])
    dead = render(snap(writer={"written": {}, "queued": 9, "quarantined": 0, "alive": False}),
                  Extras(), width=110)
    assert any("WRITER DEAD" in ANSI.sub("", line) for line in dead)
    assert dead[-2].startswith("\x1b[31m")


def test_narrow_and_short_terminals_are_cut_not_wrapped():
    many = [CoinSnapshot(f"C{i}", None, None, 0, 0, None) for i in range(50)]
    lines = plain(render(snap(coins=many), Extras(), width=50, height=20, color=False))
    assert all(len(line) <= 50 for line in lines)
    assert len(lines) <= 20
    assert any("coins 1-" in line and "of 50" in line for line in lines)


def test_ctx_row_count_is_shown_once_there_are_ctx_rows():
    shown = lambda **kw: any("ctx rows 1,234" in line for line in plain(render(snap(**kw), Extras(), width=110, color=False)))  # noqa: E731
    assert shown(ctx_rows=1234) and not shown()


def test_events_box_and_frame_before_first_bbo():
    s = snap(coins=[CoinSnapshot("BTC", None, None, 0, 0, None)], started_ms=None, run_id=None)
    events = (("11:02:17", logging.WARNING, "websocket dropped"),)
    lines = plain(render(s, Extras(events=events), width=110, color=False))
    assert any("11:02:17 WARNI websocket dropped" in line for line in lines)
    assert "run -" in lines[0]


def test_event_buffer_skips_staleness_but_counts_errors():
    buf = EventBuffer(maxlen=3)
    log = logging.getLogger("research.test.events")
    log.addHandler(buf)
    log.propagate = False
    try:
        log.warning("stale: no bbo message for X in 400 s")
        log.warning("resumed: bbo for X after 400 s quiet")
        log.error("db write failed")
        log.warning("a")
        log.warning("b")
        log.info("ignored")
    finally:
        log.removeHandler(buf)
        log.propagate = True
    assert [m for _, _, m in buf.events] == ["db write failed", "a", "b"]
    assert buf.errors == 1


def _reset(out):
    out.truncate(0)
    out.seek(0)


def test_driver_draws_mutes_console_toggles_and_restores():
    out = io.StringIO()
    console = logging.StreamHandler(io.StringIO())
    console.setLevel(logging.INFO)
    keys = Keys()
    dash = TerminalDashboard(console, stream=out, key_source=keys, size=lambda: (110, 40),
                             redraw_interval_s=0)
    dash.tick(lambda: snap())
    assert "\x1b[?1049h" in out.getvalue() and "RUNNING" in out.getvalue()
    assert console.level > logging.CRITICAL                       # console muted while shown

    logging.getLogger("research.test").warning("websocket dropped")
    _reset(out)
    dash.tick(lambda: snap())
    assert "websocket dropped" in out.getvalue()

    keys.keys.append("d")                                        # hide: nothing drawn afterwards
    _reset(out)
    dash.tick(lambda: snap())
    assert "\x1b[?1049l" in out.getvalue() and console.level == logging.INFO
    _reset(out)
    dash.tick(lambda: snap())
    assert out.getvalue() == ""

    keys.keys.append("D")                                        # show again
    dash.tick(lambda: snap())
    assert "RUNNING" in out.getvalue()
    dash.close()
    dash.close()                                                 # idempotent
    assert console.level == logging.INFO
    assert out.getvalue().endswith("\x1b[?25h\x1b[?1049l")
    assert not any(isinstance(h, EventBuffer) for h in logging.getLogger().handlers)
    _reset(out)
    dash.tick(lambda: snap())                                            # ticks after close draw nothing
    assert out.getvalue() == ""


def test_driver_hidden_from_start_draws_nothing_and_survives_broken_stream():
    class Broken(io.StringIO):
        def write(self, _):
            raise OSError("console gone")

    hidden = TerminalDashboard(None, stream=io.StringIO(), key_source=Keys(), visible=False)
    hidden.tick(lambda: snap())
    assert hidden._stream.getvalue() == ""
    hidden.close()
    broken = TerminalDashboard(None, stream=Broken(), key_source=Keys(), size=lambda: (80, 30))
    broken.tick(lambda: snap())                                          # write fails silently
    broken.close()


def test_driver_shows_bbo_rate_from_consecutive_snapshots():
    out = io.StringIO()
    dash = TerminalDashboard(None, stream=out, key_source=Keys(), size=lambda: (110, 40), redraw_interval_s=0)
    first = snap()
    later = snap(now_ms=first.now_ms + 2_000, coins=[CoinSnapshot("BTC", 73748 * PX, 73749 * PX, 5_040, 0, None)])
    btc_line = lambda: next(l for l in ANSI.sub("", out.getvalue()).splitlines() if " BTC " in l)
    dash.tick(lambda: first)
    assert " 0.0 " not in btc_line()                  # one snapshot: no rate yet, not zero
    _reset(out)
    dash.tick(lambda: later)                          # 40 bbo in 2 s of the snapshots' own clock
    assert " 20.0 " in btc_line()
    dash.close()


def test_ascii_fallback_when_the_terminal_encoding_lacks_the_glyphs():
    from research.marketdata.dashboard import ASCII_GLYPHS, UNICODE_GLYPHS, glyphs_for

    class Cp1252(io.StringIO):
        encoding = "cp1252"

    class Utf8(io.StringIO):
        encoding = "utf-8"

    assert glyphs_for(Cp1252()) is ASCII_GLYPHS
    assert glyphs_for(Utf8()) is UNICODE_GLYPHS
    lines = render(snap(), Extras(), width=110, glyphs=ASCII_GLYPHS)
    "\n".join(lines).encode("cp1252")                          # every character is encodable
    out = Cp1252()
    dash = TerminalDashboard(None, stream=out, key_source=Keys(), size=lambda: (110, 40))
    dash.tick(lambda: snap())
    dash.close()
    assert "hl collector | run 12 | RUNNING" in ANSI.sub("", out.getvalue())


def test_function_keys_never_toggle(keyboard):
    from research.marketdata import dashboard as d
    keyboard(["\x00", "D", "\xe0", "d", "d"])            # F10, Ctrl+F7-ish, then a real 'd'
    assert d.windows_key() is None
    assert d.windows_key() is None
    assert d.windows_key() == "d"
    assert d.windows_key() is None


def test_close_restores_console_even_if_interrupted_mid_write():
    class Interrupting(io.StringIO):
        armed = False

        def write(self, text):
            if self.armed:
                raise KeyboardInterrupt
            return super().write(text)

    out = Interrupting()
    console = logging.StreamHandler(io.StringIO())
    console.setLevel(logging.INFO)
    dash = TerminalDashboard(console, stream=out, key_source=Keys(), size=lambda: (110, 40))
    dash.tick(lambda: snap())
    out.armed = True
    try:
        dash.close()
    except KeyboardInterrupt:
        pass
    assert console.level == logging.INFO
    assert dash._events not in logging.getLogger().handlers


def test_event_messages_are_stripped_of_control_characters():
    buf = EventBuffer()
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "bad \x1b[2J\rtext\x07", None, None)
    buf.emit(record)
    assert buf.events[-1][2] == "bad  [2J text "


def _coins(n):
    return [CoinSnapshot(f"C{i:03d}", None, None, i, 0, None) for i in range(n)]


def test_table_scrolls_with_offset_and_shows_position():
    from research.marketdata.dashboard import table_rows
    page = table_rows(30)
    lines = plain(render(snap(coins=_coins(100)), Extras(), width=110, height=30, color=False,
                         offset=10))
    names = [l.split()[1] for l in lines if l.startswith(" ● C")]
    assert names == [f"C{i:03d}" for i in range(10, 10 + page)]
    assert any(f"coins 11-{10 + page} of 100" in l for l in lines)
    assert len(lines) <= 30


def test_offset_is_clamped_and_no_indicator_when_everything_fits():
    lines = plain(render(snap(coins=_coins(100)), Extras(), width=110, height=30, color=False,
                         offset=10_000))
    names = [l.split()[1] for l in lines if l.startswith(" ● C")]
    assert names[-1] == "C099"                                  # last page, not past the end
    few = plain(render(snap(coins=_coins(3)), Extras(), width=110, height=30, color=False, offset=2))
    assert [l.split()[1] for l in few if l.startswith(" ● C")] == ["C000", "C001", "C002"]
    assert not any("coins " in l and " of " in l for l in few)


def test_arrow_and_page_keys_map_to_names(keyboard):
    from research.marketdata import dashboard as d
    keyboard(["\xe0", "H", "\xe0", "P", "\x00", "I", "\xe0", "Q", "\xe0", "G", "\xe0", "O", "\x00", "D"])
    assert [d.windows_key() for _ in range(7)] == ["up", "down", "pgup", "pgdn", "home", "end", None]


def test_driver_scrolls_on_keys_and_redraws_at_once(monkeypatch):
    import research.marketdata.dashboard as d
    from research.marketdata.dashboard import table_rows
    clock = [100.0]
    monkeypatch.setattr(d.time, "monotonic", lambda: clock[0])
    out = io.StringIO()
    keys = Keys()
    dash = TerminalDashboard(None, stream=out, key_source=keys, size=lambda: (111, 30))
    s = snap(coins=_coins(100))
    page = table_rows(30)

    def frame():
        return ANSI.sub("", out.getvalue().split("\x1b[H")[-1])

    dash.tick(lambda: s)
    assert "coins 1-" in frame()
    _reset(out)
    dash.tick(lambda: s)                                   # same second, no key: nothing redrawn
    assert out.getvalue() == ""
    keys.keys += ["down", "j"]
    dash.tick(lambda: s)                                   # key: redrawn immediately
    assert f"coins 3-{2 + page} of 100" in frame()
    keys.keys += ["pgdn"]
    dash.tick(lambda: s)
    assert f"coins {3 + page}-" in frame()
    keys.keys += ["end"]
    dash.tick(lambda: s)
    assert f"-100 of 100" in frame()
    keys.keys += ["home", "up", "k"]
    dash.tick(lambda: s)
    assert "coins 1-" in frame()
    _reset(out)
    clock[0] += 1.0                                 # a second later: regular redraw
    dash.tick(lambda: s)
    assert "coins 1-" in frame()
    dash.close()


def test_driver_builds_the_snapshot_only_when_it_draws(monkeypatch):
    import research.marketdata.dashboard as d
    clock = [100.0]
    monkeypatch.setattr(d.time, "monotonic", lambda: clock[0])
    built = []

    def source():
        built.append(1)
        return snap()

    dash = TerminalDashboard(None, stream=io.StringIO(), key_source=Keys(), size=lambda: (110, 40))
    dash.tick(source)
    dash.tick(source)
    dash.tick(source)
    assert len(built) == 1
    clock[0] += 1.0
    dash.tick(source)
    assert len(built) == 2
    dash.close()


def test_non_usdc_coins_show_their_stablecoin_and_a_usdc_converted_mid():
    from research.marketdata.stablecoins import QuoteInfo
    quotes = QuoteInfo({"BTC": "USDC", "flx:GOLD": "USDH"}, {"USDH": "@230"}, {"@230": "USDH/USDC"})
    coins = [
        CoinSnapshot("BTC", 100 * PX, 102 * PX, 1, 0, 4_600_000),
        CoinSnapshot("flx:GOLD", 2000 * PX, 2002 * PX, 1, 0, 4_600_000),
        CoinSnapshot("@230", 99_000_000, 100_000_000, 1, 0, 4_600_000),
    ]
    lines = plain(render(snap(coins=coins), Extras(), width=160, color=False, quotes=quotes))
    head = next(line for line in lines if "mid USDC" in line)
    assert "stable" in head and "spread bp" in head
    gold = next(line for line in lines if "flx:GOLD" in line)
    assert "USDH" in gold and "2001 " in gold and "1990.995" in gold        # 2001 x 0.995
    btc = next(line for line in lines if " BTC " in line)
    assert btc.count("101") == 2                                            # USDC: mid == mid USDC
    pair = next(line for line in lines if "USDH/USDC" in line)
    assert "@230" not in pair and " USDC " in pair
    no_pair_yet = [c if c.coin != "@230" else CoinSnapshot("@230", None, None, 0, 0, None) for c in coins]
    gold = next(line for line in plain(render(snap(coins=no_pair_yet), Extras(), width=160, color=False,
                                              quotes=quotes)) if "flx:GOLD" in line)
    assert gold.split()[-5] == "-" and gold.split()[-6] == "2001"           # no pair book yet: "-"


def test_all_usdc_runs_keep_the_narrow_table():
    from research.marketdata.stablecoins import QuoteInfo
    lines = plain(render(snap(), Extras(), width=110, color=False,
                         quotes=QuoteInfo({"BTC": "USDC", "para:CRWD": "USDC"}, {})))
    assert not any("mid USDC" in line for line in lines)


def test_stablecoin_pairs_are_always_listed_last():
    from research.marketdata.stablecoins import QuoteInfo
    quotes = QuoteInfo({"A": "USDC", "flx:B": "USDH"}, {"USDH": "@230"}, {"@230": "USDH/USDC"})
    coins = [CoinSnapshot(n, None, None, 0, 0, None) for n in ("@230", "A", "flx:B")]
    lines = plain(render(snap(coins=coins), Extras(), width=160, color=False, quotes=quotes))
    order = [name for line in lines for name in ("USDH/USDC", "flx:B", " A ") if name in line]
    assert order == [" A ", "flx:B", "USDH/USDC"]


def test_disk_free_is_shown_yellow_below_20_red_below_5_and_absent_when_unknown():
    def disk_line(**kw):
        lines = render(snap(**kw), Extras(), width=110)
        return next((line for line in lines if "disk" in ANSI.sub("", line)), None)

    assert disk_line() is None
    assert disk_line(disk_free_gb=None) is None
    ok = disk_line(disk_free_gb=120.4)
    assert "disk 120 GB free" in ANSI.sub("", ok) and "\x1b[33m" not in ok and "\x1b[31m" not in ok
    warn = disk_line(disk_free_gb=12.0)
    assert "disk 12 GB free" in ANSI.sub("", warn) and "\x1b[33mdisk 12 GB free" in warn.replace("   ", "")
    low = disk_line(disk_free_gb=3.2)
    assert "disk 3 GB free" in ANSI.sub("", low) and "\x1b[31m" in low


def test_screen_helpers_are_the_one_definition_of_entering_leaving_and_painting():
    from research.marketdata.dashboard import ENTER_SCREEN, LEAVE_SCREEN, paint
    assert paint(["a", "b"]) == "\x1b[H" + "a\x1b[K\nb\x1b[K\x1b[J"
    out = io.StringIO()
    dash = TerminalDashboard(None, stream=out, key_source=Keys(), size=lambda: (110, 40))
    dash.tick(lambda: snap())
    dash.close()
    assert out.getvalue().startswith(ENTER_SCREEN) and out.getvalue().endswith(LEAVE_SCREEN)


def test_disk_colours_follow_the_configured_stop_level():
    from research.marketdata.view import disk_level
    assert [disk_level(gb, 25.0) for gb in (10, 60, 120)] == ["r", "y", "g"]       # warn below 4 x 25
    assert [disk_level(gb) for gb in (3, 12, 30)] == ["r", "y", "g"]               # the default 5 / 20
    warn = next(line for line in render(snap(disk_free_gb=60.0, disk_stop_gb=25.0), Extras(), width=110)
                if "disk" in ANSI.sub("", line))
    assert "\x1b[33mdisk 60 GB free" in warn.replace("   ", "")
