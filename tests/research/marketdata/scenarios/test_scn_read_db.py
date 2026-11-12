"""Scenario tests: read helpers on awkward data (empty windows, gaps, duplicate block times,
many connections, same-name spot asset) against hl_general_test."""

import pandas as pd
import pytest

from research.marketdata.read import bbo_frame, coverage, trades_frame
from research.marketdata.schema import Asset, Bbo, Trade
from research.marketdata.tracker import CollectionTracker
from research.marketdata.units import PX_SCALE
from research.marketdata.ws_client import DisconnectInfo

pytestmark = pytest.mark.integration


def _asset(session, name="BTC", asset_type="perpetual", index=0):
    a = Asset(name=name, asset_type=asset_type, asset_index=index, sz_decimals=5, first_seen_at=0)
    session.add(a)
    session.commit()
    return a.id


def _bbo(coin_id, conn, t, bid, recv=None):
    return Bbo(coin_id=coin_id, connection_id=conn, server_time=t, local_recv_time=recv or t,
               bid_px=bid * PX_SCALE, bid_sz=PX_SCALE, bid_n=1, ask_px=(bid + 1) * PX_SCALE,
               ask_sz=PX_SCALE, ask_n=1)


def test_window_with_no_rows_inside(md_session):
    """Rows exist only outside the window: both frames are empty, typed, and do not raise."""
    coin = _asset(md_session)
    md_session.add(_bbo(coin, None, 50, 100))
    md_session.add(Trade(coin_id=coin, tid=1, server_time=50, local_recv_time=50, side="B", px=1, sz=1))
    md_session.commit()
    for start, end in [(100, 200), (51, 51), (200, 100)]:
        b = bbo_frame(md_session, "BTC", start, end, exclude_subscribe_snapshots=True)
        t = trades_frame(md_session, "BTC", start, end)
        assert len(b) == 0 and len(t) == 0
        assert b["bid_px"].dtype == float and t["px"].dtype == float


def test_gap_between_connections_and_readme_ffill_with_duplicate_times(md_session, md_session_factory):
    """Two connections with a gap: coverage shows the gap, and the README carry-forward recipe
    works although several rows share a server_time (the last stored one wins)."""
    coin = _asset(md_session)
    tracker = CollectionTracker(md_session_factory)
    run_id = tracker.start_run(0, None, None)
    c1 = tracker.open_connection(run_id, 1_000)
    tracker.add_subscription(c1, coin, "bbo", 1_000)
    c2 = tracker.open_connection(run_id, 6_000)
    tracker.add_subscription(c2, coin, "bbo", 6_000)
    md_session.add_all([
        _bbo(coin, c1, 1_000, 100), _bbo(coin, c1, 2_000, 101), _bbo(coin, c1, 2_000, 102),
        _bbo(coin, c2, 6_000, 110), _bbo(coin, c2, 6_000, 111), _bbo(coin, c2, 7_000, 112),
    ])
    md_session.commit()
    tracker.close_connection(c1, DisconnectInfo("timeout", "network", None, 4_000), 4_000, 3, 0)
    tracker.close_connection(c2, DisconnectInfo("shutdown", "us", None, 9_000), 9_000, 3, 0)

    cov = coverage(md_session, run_id)
    assert cov[["connection_id", "start_ms", "end_ms"]].values.tolist() == [[c1, 1_000, 4_000], [c2, 6_000, 9_000]]
    gap = cov["start_ms"].iloc[1] - cov["end_ms"].iloc[0]
    assert gap == 2_000

    bbo = bbo_frame(md_session, "BTC", 0, 10_000)
    grid = [1_500, 2_000, 3_000, 5_000, 6_500, 8_000]
    book = bbo.drop_duplicates("server_time", keep="last").set_index("server_time").reindex(grid, method="ffill")
    assert book["bid_px"].tolist() == [100.0, 102.0, 102.0, 102.0, 111.0, 112.0]
    with pytest.raises(ValueError):  # without dropping duplicates the recipe would fail loudly
        bbo.set_index("server_time").reindex(grid, method="ffill")
    # ffill alone carries 102 into the gap (t=5_000); coverage is what identifies it as a gap.
    in_gap = pd.Series(grid).between(cov["end_ms"].iloc[0], cov["start_ms"].iloc[1], inclusive="neither")
    assert in_gap.tolist() == [False, False, False, True, False, False]


def test_exclude_subscribe_snapshots_across_three_connections(md_session, md_session_factory):
    """Three connections: exactly the first row of each is dropped, even when snapshots share a
    server_time with other connections' rows and the window starts mid-connection."""
    coin = _asset(md_session)
    tracker = CollectionTracker(md_session_factory)
    run_id = tracker.start_run(0, None, None)
    c1, c2, c3 = (tracker.open_connection(run_id, t) for t in (1_000, 3_000, 5_000))
    md_session.add_all([
        _bbo(coin, c1, 1_000, 1), _bbo(coin, c1, 2_000, 2), _bbo(coin, c1, 3_000, 3),
        _bbo(coin, c2, 3_000, 4), _bbo(coin, c2, 4_000, 5),
        _bbo(coin, c3, 5_000, 6), _bbo(coin, c3, 5_000, 7), _bbo(coin, c3, 6_000, 8),
    ])
    md_session.commit()

    all_rows = bbo_frame(md_session, "BTC", 0, 10_000, exclude_subscribe_snapshots=True)
    assert all_rows["bid_px"].tolist() == [2.0, 3.0, 5.0, 7.0, 8.0]
    window = bbo_frame(md_session, "BTC", 2_500, 5_001, exclude_subscribe_snapshots=True)
    assert window["bid_px"].tolist() == [3.0, 5.0, 7.0]


def test_spot_pairs_are_readable_and_perps_win_name_clashes(md_session):
    """Stablecoin/USDC spot pairs (e.g. "@230") are read like perps; if a perp and a spot asset
    ever shared a name, the perp is returned. Unknown names still raise naming the coin."""
    _asset(md_session, "@230", "spot", 10_230)
    assert len(bbo_frame(md_session, "@230", 0, 1)) == 0
    assert len(trades_frame(md_session, "@230", 0, 1)) == 0
    spot_id = _asset(md_session, "PURR", "spot", 10_000)
    perp_id = _asset(md_session, "PURR", "perpetual", 7)
    from research.marketdata.read import _coin_id
    assert _coin_id(md_session, "PURR") == perp_id != spot_id
    with pytest.raises(ValueError, match="NOPE"):
        bbo_frame(md_session, "NOPE", 0, 1)
