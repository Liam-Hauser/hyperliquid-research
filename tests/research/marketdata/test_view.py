"""The view model shared by the terminal dashboard and the status page: rates, states, coin rows."""
import logging

import pytest
from _fakes import PX, QUOTES, make_snap

from research.marketdata.stablecoins import NO_QUOTES, StableMap
from research.marketdata.status_file import CoinSnapshot, Extras
from research.marketdata.view import (
    RateTracker,
    coin_rows,
    collector_state,
    db_state,
    disk_level,
    fmt_duration,
    fmt_price,
    outage_count,
    queue_level,
    recent_events,
)
from research.marketdata.writer import WriterStats


def snap_of(ms, n, *, run=12, coin="BTC"):
    return make_snap(0, now_ms=ms, run_id=run, coins=[CoinSnapshot(coin, None, None, n, 0, None)])


def test_formatting_helpers():
    assert [fmt_duration(s) for s in (0, 41, 125, 11_520)] == ["0s", "41s", "2m05s", "3h12m"]
    assert fmt_price(None) == "-"
    assert fmt_price(73748 * PX) == "73748"
    assert fmt_price(7_110_000) == "0.0711"


# -- RateTracker -----------------------------------------------------------------------------------

def test_rate_tracker_averages_over_its_window_and_is_bounded():
    t = RateTracker()
    assert t.update(snap_of(1_000, 0)) == {}                    # one point: no rate yet
    assert t.update(snap_of(3_000, 20))["BTC"] == pytest.approx(10.0)
    for _ in range(1_000):                                      # a stale file re-read forever
        t.update(snap_of(3_000, 20))
    assert len(t._history) <= 3
    t.update(snap_of(15_000, 300))
    r = t.update(snap_of(20_000, 400))               # baseline: the newest point at/beyond the window
    assert r["BTC"] == pytest.approx((400 - 20) / 17)
    t.update(snap_of(30_000, 500))                   # 20 000 is now the baseline
    assert t.update(snap_of(31_000, 520))["BTC"] == pytest.approx((520 - 400) / 11)
    assert len(t._history) <= 4


def test_rate_tracker_forgets_everything_when_the_clock_goes_back():
    t = RateTracker()
    t.update(snap_of(10_000, 1))
    t.update(snap_of(20_000, 2))
    t.update(snap_of(5_000, 1))                      # the collector restarted
    assert len(t._history) == 1


def test_a_stale_file_is_bounded_and_rates_recover_when_the_collector_comes_back():
    t = RateTracker()
    for _ in range(1_500):                           # the collector died: now_ms never advances
        t.update(snap_of(1_000_000, 5_000))
    assert len(t._history) <= 2
    t.update(snap_of(1_060_000, 5_600))              # it comes back
    assert t.update(snap_of(1_070_000, 5_800))["BTC"] == pytest.approx(20.0)   # not skewed by the stale spell


def test_rate_tracker_at_the_pages_real_refresh_cadence():
    t = RateTracker()                                            # window = 10 s
    assert t.update(snap_of(1_000_000, 0)) == {}                 # first request: no rate yet
    now_ms, n = 1_000_000, 0
    for gap_s in (10.2, 11.0, 12.0, 10.0, 10.5, 10.1):           # refresh + load time, +/- jitter
        now_ms += int(gap_s * 1000)
        n += int(gap_s * 40)                                     # 40 bbo/s
        assert t.update(snap_of(now_ms, n))["BTC"] == pytest.approx(40.0, rel=0.01)
    assert len(t._history) <= 3


def test_rates_show_nothing_not_zero_after_a_collector_restart():
    t = RateTracker()
    t.update(snap_of(1_000_000, 100_000))
    assert t.update(snap_of(1_010_000, 100_400))["BTC"] == pytest.approx(40.0)
    assert t.update(snap_of(1_020_000, 30)) == {}                  # counters reset (same run id, clock ahead)
    assert t.update(snap_of(1_030_000, 430))["BTC"] == pytest.approx(40.0)
    assert t.update(snap_of(1_040_000, 830, run=13)) == {}         # new run id
    # a coin that appears later has no rate yet rather than a spike from zero
    two = make_snap(2, now_ms=1_050_000, run_id=13, coins=[
        CoinSnapshot("BTC", None, None, 1_230, 0, None), CoinSnapshot("ETH", None, None, 9_000, 0, None)])
    r = t.update(two)
    assert r["BTC"] == pytest.approx(40.0) and "ETH" not in r


# -- states and levels -----------------------------------------------------------------------------

def test_collector_state_by_connection_and_file_age():
    assert collector_state(make_snap(), 1.0) == ("RUNNING", "g")
    down = make_snap(connected=False, down_since_ms=4_000_000)
    assert collector_state(down, 1.0) == ("RECONNECTING", "r")
    assert collector_state(make_snap(connected=False, down_since_ms=None), 1.0) == ("STARTING", "y")
    assert collector_state(make_snap(), 9.9) == ("RUNNING", "g")
    assert collector_state(make_snap(), 125.0) == ("STALE 2m05s", "r")      # beats RUNNING
    assert collector_state(make_snap(), None) == ("STALE", "r")             # write time unknown


def test_db_state_orders_dead_then_quarantined_then_failed_writes():
    assert db_state(WriterStats()) == ("ok", "g")
    assert db_state(WriterStats(failed_attempts=2)) == ("2 failed writes (retried)", "y")
    assert db_state(WriterStats(quarantined=1200, failed_attempts=2)) == ("1,200 rows quarantined", "r")
    assert db_state(WriterStats(alive=False, quarantined=3)) == ("WRITER DEAD", "r")


def test_disk_level_uses_the_disk_guards_thresholds():
    assert [disk_level(gb) for gb in (4.9, 19.9, 50)] == ["r", "y", "g"]
    assert disk_level(5.0) == "y" and disk_level(20.0) == "g"
    assert disk_level(None) == ""


def test_queue_level_and_outage_count():
    assert queue_level(10_000) == "" and queue_level(10_001) == "y"
    assert outage_count(make_snap(outages=1, down_since_ms=None)) == 1
    assert outage_count(make_snap(outages=1, down_since_ms=4_000_000)) == 2      # one ongoing


def test_recent_events_keep_the_last_five_with_a_level():
    events = tuple((f"12:00:0{i}", logging.WARNING if i % 2 else logging.ERROR, f"m{i}") for i in range(7))
    shown = recent_events(Extras(events=events))
    assert [e[3] for e in shown] == ["m2", "m3", "m4", "m5", "m6"]
    assert shown[0] == ("12:00:02", "ERROR", "r", "m2") and shown[1][1:3] == ("WARNI", "y")


# -- coin rows -------------------------------------------------------------------------------------

def test_coin_rows_list_stablecoin_pairs_last_and_fill_usdc_only_when_a_coin_is_not_usdc():
    coins = [CoinSnapshot("@230", 99_000_000, 100_000_000, 9, 0, 4_599_000),
             CoinSnapshot("BTC", 100 * PX, 102 * PX, 5_000, 400, 4_599_500),
             CoinSnapshot("xyz:NVDA", 2000 * PX, 2002 * PX, 3, 0, 4_599_000)]
    snap = make_snap(0, coins=coins)
    rows = coin_rows(snap, QUOTES, {"BTC": 12.5})
    assert [r.label for r in rows] == ["BTC", "xyz:NVDA", "USDH/USDC"]
    btc, nvda, pair = rows
    assert (btc.bid, btc.ask, btc.spread_bp, btc.mid, btc.usdc) == ("100", "102", "198.0", "101", "101")
    assert (nvda.stable, nvda.stable_level, nvda.mid, nvda.usdc) == ("USDH", "c", "2001", "1990.995")
    assert (btc.stable_level, pair.stable) == ("", "USDC")
    assert (btc.rate, nvda.rate) == ("12.5", "-")                      # no rate yet: a dash, not 0.0
    assert (btc.bbo, btc.trades, btc.last, btc.level) == ("5,000", "400", "0s", "g")
    unknown = coin_rows(snap, NO_QUOTES, {})[0]
    foreign = make_snap(0, coins=[*coins, CoinSnapshot("@232", 2000 * PX, 2002 * PX, 1, 0, 0), CoinSnapshot("@9", PX, PX, 1, 0, 0)])
    hype, stranger = coin_rows(foreign, QUOTES, {})[-2:]
    assert (hype.stable, hype.stable_level, hype.usdc) == ("USDH", "c", "1990.995")      # as nvda: USDH/USDC is 0.995
    assert (stranger.stable, stranger.usdc) == ("?", "-")
    assert (unknown.usdc, unknown.stable, unknown.stable_level) == ("", "?", "")   # no non-USDC coin: no such column


def test_a_coin_without_a_book_or_a_message_shows_dashes_and_is_quiet():
    snap = make_snap(0, coins=[CoinSnapshot("A", None, 5 * PX, 0, 0, None),
                               CoinSnapshot("flx:G", 2 * PX, 3 * PX, 0, 0, 4_000_000)])
    quotes = StableMap({"": "USDC", "flx": "USDH"}, {"USDH": "@230"})
    a, g = coin_rows(snap, quotes, {})
    assert (a.bid, a.ask, a.spread_bp, a.mid, a.usdc, a.last, a.level) == ("-", "5", "-", "-", "-", "-", "y")
    assert (g.usdc, g.last, g.level) == ("-", "10m00s", "y")           # its pair has no book: "-"
    assert coin_rows(make_snap(0, coins=snap.coins, connected=False), quotes, {})[0].level == "r"


def test_coin_rows_slice_after_ordering_pairs_last():
    coins = [CoinSnapshot(n, None, None, 0, 0, None) for n in ("@1", "B", "C", "D")]
    snap = make_snap(0, coins=coins)
    assert [r.label for r in coin_rows(snap, NO_QUOTES, {}, 1, 3)] == ["C", "D"]
    assert [r.label for r in coin_rows(snap, NO_QUOTES, {}, 2)] == ["D", "@1"]
