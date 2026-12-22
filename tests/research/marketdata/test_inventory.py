"""Data overview: interval merging, rendering and scrolling offline; queries against hl_general_test."""
import io
import re
import threading
from unittest.mock import patch

import pytest
from _fakes import Keys, make_snap

from research.marketdata import dashboard, data, inventory
from research.marketdata.dashboard import ASCII_GLYPHS, UNICODE_GLYPHS, TerminalDashboard
from research.marketdata.inventory import (
    HOUR_MS,
    CoinInventory,
    Inventory,
    InventoryView,
    bucket_cells,
    build_inventory,
    load_counts,
    load_inventory,
    make_loader,
    print_plain,
    render_inventory,
)
from research.marketdata.schema import Asset, Bbo, Connection, ConnectionSubscription, Run, Trade
from research.marketdata.stablecoins import StableMap

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
H = HOUR_MS
T0 = 480_000 * H          # an hour boundary (2024-10-04)
USDC_ONLY = StableMap({"": "USDC"}, {})


def plain(lines):
    return [ANSI.sub("", line) for line in lines]


def test_bucket_cells_fractions():
    cells = bucket_cells([(T0 + H // 2, T0 + 2 * H)], T0 // H, 3, H)
    assert cells == [0.5, 1.0, 0.0]


def test_make_loader_without_a_url_says_so_when_called_not_when_made():
    for unset in (None, ""):                           # "" is a set-but-empty variable
        with pytest.raises(RuntimeError, match="MARKET_DATA_DATABASE_URL is not set: no database overview here"):
            make_loader(unset)()
    loader = make_loader(None)
    view = InventoryView(loader)                       # the view shows it as its error line
    view.open()
    view._thread.join(5)
    assert "MARKET_DATA_DATABASE_URL is not set" in view.inventory.error


def test_make_loader_builds_the_engine_and_the_api_client_on_first_use_only():
    url = "postgresql://u:p@localhost/hl_general"
    with patch("research.marketdata.inventory.db") as db, \
            patch("research.marketdata.inventory.default_client") as client, \
            patch("research.marketdata.inventory.load_inventory", return_value=("inv", None)) as load:
        loader = make_loader(url, {"connect_timeout": 10})
        db.session_factory.assert_not_called()
        client.assert_not_called()
        assert loader(stablecoins=None) == ("inv", None)
        loader()
    db.session_factory.assert_called_once_with(url, connect_args={"connect_timeout": 10})
    client.assert_called_once_with()
    assert load.call_count == 2
    assert load.call_args_list[0].args == (db.session_factory.return_value, client.return_value)


def test_ascii_glyphs_leave_no_unicode_even_while_counting():
    inv = Inventory((CoinInventory("BTC", "USDC", ((T0, T0 + H),), None, None, T0, T0 + H),),
                    T0 + 2 * H, counted=False)
    lines, *_ = render_inventory(inv, width=140, height=20, x_offset=None, y_offset=0, glyphs=ASCII_GLYPHS,
                                 color=False, loading=True)
    text = "\n".join(lines)
    text.encode("ascii")
    assert "counting rows..." in text
    waiting = render_inventory(None, width=80, height=10, x_offset=None, y_offset=0, glyphs=ASCII_GLYPHS,
                               color=False, loading=True)[0]
    assert waiting[-1].strip() == "loading coverage..."
    uni, *_ = render_inventory(inv, width=140, height=20, x_offset=None, y_offset=0, glyphs=UNICODE_GLYPHS,
                               color=False, loading=True)
    assert "counting rows…" in "\n".join(uni)


def test_print_plain_loads_once_and_prints_the_table_without_colour():
    out = io.StringIO()
    print_plain(lambda: (_inv(), None), out)
    text = out.getvalue()
    assert "\x1b" not in text and " C0 " in text and "3 coins" in text


def test_build_inventory_counts_coverage_and_stablecoins():
    coverage = {"BTC": ((T0, T0 + 2 * H), (T0 + 3 * H, T0 + 4 * H)),
                "flx:GOLD": ((T0, T0 + H),)}
    counts = {"bbo": {"BTC": (10, T0 + 1, T0 + 4 * H - 1)}, "trades": {"BTC": (4, T0 + 5, T0 + 3 * H)}}
    inv = build_inventory(coverage, counts, StableMap({"": "USDC", "flx": "USDH"}, {}), T0 + 5 * H)
    btc, gold = inv.coins
    assert (btc.coin, btc.stablecoin, btc.bbo_rows, btc.trade_rows) == ("BTC", "USDC", 10, 4)
    assert (btc.first_ms, btc.last_ms, btc.covered_ms, btc.gaps) == (T0 + 1, T0 + 4 * H - 1, 3 * H, 1)
    assert (gold.stablecoin, gold.bbo_rows, gold.first_ms) == ("USDH", 0, T0)
    uncounted = build_inventory(coverage, {}, None, T0)
    assert uncounted.coins[0].bbo_rows is None and not uncounted.counted
    assert uncounted.coins[0].stablecoin is None                 # lookup not (yet) succeeded


def _inv(n_coins=3, hours=10):
    coins = tuple(CoinInventory(f"C{i}", "USDC", ((T0, T0 + (hours - 2) * H),), 1_234_567, 89,
                                T0, T0 + (hours - 2) * H) for i in range(n_coins))
    return Inventory(coins, T0 + hours * H - 1, counted=True)


def test_render_table_timeline_and_totals():
    gap = CoinInventory("flx:GAPPY", "USDH", ((T0, T0 + H), (T0 + 3 * H, T0 + 4 * H)), 5, 1, T0, T0 + 4 * H)
    inv = Inventory((gap,), T0 + 6 * H - 1, counted=True)
    lines, x, y, max_x = render_inventory(inv, width=140, height=30, x_offset=None, y_offset=0,
                                          glyphs=ASCII_GLYPHS, color=False)
    text = "\n".join(plain(lines))
    assert "1 coins   5 bbo rows | 1 trades" in text
    row = next(line for line in plain(lines) if line.startswith(" flx:GAPPY"))
    assert "hip3" in row and "USDH" in row and "2.0h" in row
    assert row.rstrip().endswith("#..#")          # collected, gap, gap, collected; then nothing
    assert (x, y, max_x) == (0, 0, 0)


def test_render_scrolls_sideways_and_vertically():
    inv = _inv(n_coins=40, hours=500)
    lines, x, _y, max_x = render_inventory(inv, width=120, height=20, x_offset=None, y_offset=0,
                                           glyphs=UNICODE_GLYPHS, color=False)
    assert max_x > 0 and x == max_x                # default: latest hours
    text = "\n".join(plain(lines))
    assert "of 500" in text and "coins 1-" in text
    assert all(len(line) <= 120 for line in plain(lines)) and len(lines) <= 20
    _, x0, y5, _ = render_inventory(inv, width=120, height=20, x_offset=0, y_offset=5,
                                    glyphs=UNICODE_GLYPHS, color=False)
    assert (x0, y5) == (0, 5)
    _, _, yc, _ = render_inventory(inv, width=120, height=20, x_offset=0, y_offset=999,
                                   glyphs=UNICODE_GLYPHS, color=False)
    assert yc == 40 - (20 - 3 - 3)                 # 14 rows fit: clamped to the last page


def test_view_loads_in_background_only_when_opened_and_scrolls():
    calls = []
    release = threading.Event()

    def loader(on_partial, stablecoins, **_):
        calls.append(stablecoins)
        on_partial(_inv(hours=500))
        release.wait(5)
        return _inv(hours=500), USDC_ONLY

    view = InventoryView(loader)
    assert calls == [] and view.inventory is None        # nothing until opened
    view.open()
    for _ in range(200):
        if view.inventory is not None:
            break
        threading.Event().wait(0.01)
    assert view.loading and view.inventory is not None   # partial result while still loading
    view.refresh()                                       # ignored while a load runs
    release.set()
    view._thread.join(5)
    assert not view.loading and len(calls) == 1
    view.zoom = 3                                        # hourly cells: 500 h needs sideways scrolling
    view.render(width=120, height=20, glyphs=ASCII_GLYPHS, color=False)
    assert view.key("left", 10) and view.x_offset == view._max_x - 6
    assert view.key("right", 10) and view.x_offset is None          # back to following the latest
    assert view.key("down", 10) and view.y_offset == 1
    assert not view.key("z", 10)
    view.refresh()
    view._thread.join(5)
    assert calls[1] == USDC_ONLY                      # stablecoins fetched once, then reused
    view.close()
    assert view.inventory is None


def test_view_shows_load_errors_instead_of_raising():
    def loader(on_partial, stablecoins, **_):
        raise RuntimeError("database is down\nmore")

    view = InventoryView(loader)
    view.open()
    view._thread.join(5)
    assert view.inventory.error == "database is down"
    text = "\n".join(plain(view.render(width=100, height=20, glyphs=ASCII_GLYPHS, color=False)))
    assert "could not load: database is down" in text


def test_dashboard_i_opens_and_closes_the_overview(monkeypatch):
    monkeypatch.setattr(dashboard, "terminal_size", lambda: (130, 40))
    monkeypatch.setattr(dashboard, "REDRAW_INTERVAL_S", 0)
    loads = []

    def loader(on_partial, stablecoins, **_):
        loads.append(1)
        return _inv(), {}

    view = InventoryView(loader)
    out, keys = io.StringIO(), Keys()
    dash = TerminalDashboard(None, stream=out, key_source=keys, inventory=view)
    dash.tick(make_snap)
    assert loads == []                                   # closed: nothing loaded
    keys.keys.append("i")
    dash.tick(make_snap)
    view._thread.join(5)
    out.truncate(0)
    out.seek(0)
    dash.tick(make_snap)
    frame = ANSI.sub("", out.getvalue().split("\x1b[H")[-1])
    assert "data in the database" in frame and "RUNNING" in frame and " C0 " in frame
    keys.keys.append("i")
    out.truncate(0)
    out.seek(0)
    dash.tick(make_snap)
    assert view.inventory is None and "coin" in ANSI.sub("", out.getvalue())
    dash.close()


@pytest.mark.integration
def test_queries_against_the_test_database(md_session, md_session_factory, monkeypatch):
    btc = Asset(name="BTC", asset_type="perpetual", asset_index=0, sz_decimals=5, first_seen_at=0)
    gold = Asset(name="flx:GOLD", asset_type="hip3", asset_index=110_000, sz_decimals=2, first_seen_at=0)
    md_session.add_all([btc, gold])
    md_session.flush()
    run = Run(kind="collector", init_time=T0)
    md_session.add(run)
    md_session.flush()
    closed = Connection(run_id=run.id, init_time=T0, ended_time=T0 + 2 * H)
    live = Connection(run_id=run.id, init_time=T0 + 3 * H)
    md_session.add_all([closed, live])
    md_session.flush()
    md_session.add_all([
        ConnectionSubscription(connection_id=closed.id, coin_id=btc.id, channel="bbo", subscribed_at=T0),
        ConnectionSubscription(connection_id=closed.id, coin_id=btc.id, channel="trades",
                               subscribed_at=T0, unsubscribed_at=T0 + H),
        ConnectionSubscription(connection_id=live.id, coin_id=btc.id, channel="bbo", subscribed_at=T0 + 3 * H),
        Bbo(coin_id=btc.id, connection_id=closed.id, server_time=T0 + 10, local_recv_time=T0 + 10),
        Bbo(coin_id=btc.id, connection_id=live.id, server_time=T0 + 3 * H + 10, local_recv_time=T0 + 3 * H),
        Trade(coin_id=btc.id, connection_id=closed.id, tid=1, server_time=T0 + 20, local_recv_time=T0,
              side="B", px=1, sz=1),
    ])
    md_session.commit()

    counts = load_counts(md_session)
    assert counts["bbo"] == {"BTC": (2, T0 + 10, T0 + 3 * H + 10)}
    assert counts["trades"] == {"BTC": (1, T0 + 20, T0 + 20)}

    partials = []
    with monkeypatch.context() as patch_now:
        patch_now.setattr(inventory.timeutil, "now_ms", lambda: T0 + 5 * H)
        inv, stable = load_inventory(md_session_factory, None, on_partial=partials.append)
    assert partials and not partials[0].counted and inv.counted
    assert [c.coin for c in inv.coins] == ["BTC"] and inv.coins[0].bbo_rows == 2 and stable is None
    # one coverage rule: the connection that never closed crashed (its last row is hours old), so it ends at
    # that row, exactly as data.load_coverage says, not at "now"
    assert inv.coins[0].intervals == ((T0, T0 + 2 * H), (T0 + 3 * H, T0 + 3 * H + 10))
    shown = data.load_coverage("BTC", T0, T0 + 5 * H, channel="bbo", source=md_session_factory)
    assert [(t.value // 10**6, e.value // 10**6) for t, e in zip(shown["start"], shown["end"], strict=True)] \
               == [(T0, T0 + 2 * H), (T0 + 3 * H, T0 + 3 * H + 10)]


def test_spot_pairs_get_their_label_and_usdc_as_stable():
    coverage = {"@230": ((T0, T0 + H),), "flx:GOLD": ((T0, T0 + H),)}
    stables = StableMap({"": "USDC", "flx": "USDH"}, {"USDH": "@230"})
    inv = build_inventory(coverage, {}, stables, T0 + 2 * H)
    pair = next(c for c in inv.coins if c.coin == "@230")
    assert (pair.label, pair.stablecoin) == ("USDH/USDC", "USDC")
    lines, *_ = render_inventory(inv, width=140, height=20, x_offset=None, y_offset=0,
                                 glyphs=ASCII_GLYPHS, color=False)
    assert any(line.startswith(" USDH/USDC spot") for line in plain(lines))


def test_overview_lists_stablecoin_pairs_last():
    coverage = {"@230": (), "zed": (), "ALPHA": ()}
    inv = build_inventory(coverage, {}, StableMap({}, {"USDH": "@230"}), T0)
    assert [c.coin for c in inv.coins] == ["ALPHA", "zed", "@230"]


def test_close_during_a_load_cancels_it_and_never_shows_the_result():
    started, release, cancelled = threading.Event(), threading.Event(), []

    def loader(on_partial, stablecoins, register_cancel):
        register_cancel(lambda: (cancelled.append(1), release.set()))
        started.set()
        release.wait(5)
        return _inv(), USDC_ONLY

    view = InventoryView(loader)
    view.open()
    assert started.wait(5)
    view.close()
    view._thread.join(5)
    assert cancelled == [1] and view.inventory is None              # cancelled, not shown


def test_reopen_within_max_age_reuses_the_result_and_r_reloads(monkeypatch):
    loads = []

    def loader(on_partial, stablecoins, register_cancel):
        loads.append(stablecoins)
        return _inv(), None                                         # None: stablecoin lookup failed

    view = InventoryView(loader)
    view.open()
    view._thread.join(5)
    view.close()
    view.open()                                                      # fresh cache: no new load
    assert len(loads) == 1 and view.inventory is not None
    assert view.key("r", 10)
    view._thread.join(5)
    assert len(loads) == 2 and loads[1] is None                     # stablecoins retried, not cached {}
    monkeypatch.setattr(inventory, "CACHE_MAX_AGE_S", 0)
    view.close()
    view.open()
    view._thread.join(5)
    assert len(loads) == 3


@pytest.mark.integration
def test_counts_run_with_a_timeout_one_worker_and_a_cancel_hook(md_session):
    from sqlalchemy import text
    hooks = []
    load_counts(md_session, hooks.append)
    assert len(hooks) == 1 and callable(hooks[0])
    assert md_session.execute(text("SHOW statement_timeout")).scalar() == "2min"
    assert md_session.execute(text("SHOW max_parallel_workers_per_gather")).scalar() == "0"
    md_session.rollback()                                            # SET LOCAL ends with the transaction
    assert md_session.execute(text("SHOW max_parallel_workers_per_gather")).scalar() != "0"



def test_zoom_shows_a_short_clean_run_as_fully_collected():
    from research.marketdata.inventory import ZOOMS, auto_zoom
    start = T0 + 2 * 60_000 + 57_000                              # like run 16: hh:02:57 for 30 min
    run = CoinInventory("BTC", "USDC", ((start, start + 30 * 60_000),), 1, 1, start,
                        start + 30 * 60_000)
    inv = Inventory((run,), start + 30 * 60_000 + 1, counted=True)
    assert ZOOMS[auto_zoom(inv, 140)][1] == "1m"                   # 33 minutes fit at 1 minute per cell
    hourly, *_ = render_inventory(inv, width=140, height=20, x_offset=None, y_offset=0,
                                  glyphs=ASCII_GLYPHS, color=False)
    assert next(l for l in plain(hourly) if l.startswith(" BTC")).rstrip().endswith("+")   # 1 partial hour
    minutes, *_ = render_inventory(inv, width=140, height=20, x_offset=None, y_offset=0,
                                   glyphs=ASCII_GLYPHS, color=False, bucket_ms=60_000)
    text = plain(minutes)
    timeline = next(l for l in text if l.startswith(" BTC")).split()[-1]
    assert timeline == "+" + "#" * 30          # first minute 5% covered; the last 95% (counts as full)
    assert any("|" in l and "1 cell = 1m" not in l and "coin" in l for l in text)
    assert any("1 cell = 1m" in l for l in text)


def test_zoom_keys_step_from_the_level_shown_and_clamp():
    view = InventoryView(lambda **kw: (_inv(hours=500), {}))
    view.inventory = _inv(hours=500)
    view.render(width=120, height=20, glyphs=ASCII_GLYPHS, color=False)
    auto = view._shown_zoom
    assert view.key("+", 10) and view.zoom == auto - 1 and view.x_offset is None
    assert view.key("-", 10) and view.key("-", 10) and view.zoom == min(4, auto + 1)
    for _ in range(10):
        view.key("-", 10)
    assert view.zoom == 4
    for _ in range(10):
        view.key("+", 10)
    assert view.zoom == 0


def test_timeline_header_labels_fit_each_zoom():
    from research.marketdata.inventory import _timeline_header
    minutes = _timeline_header(T0 // 60_000, 0, 130, 60_000)
    assert minutes.startswith("|10-04") and "|01:00" in minutes and "|02:00" in minutes
    days = _timeline_header(T0 // (24 * H), 0, 40, 24 * H)
    assert days.startswith("|10-04") and days.count("|") >= 2
