import math

import pandas as pd
import pytest

from _fakes import make_asset
from research.marketdata.read import _coin_id, bbo_frame, coverage, trades_frame
from research.marketdata.schema import (
    Bbo,
    Connection,
    ConnectionSubscription,
    Run,
    Trade,
)
from research.marketdata.tracker import CollectionTracker
from research.marketdata.units import PX_SCALE, SZ_SCALE
from research.marketdata.ws_client import DisconnectInfo

BBO_COLUMNS = [
    "server_time",
    "local_recv_time",
    "connection_id",
    "bid_px",
    "bid_sz",
    "bid_n",
    "ask_px",
    "ask_sz",
    "ask_n",
    "mid",
]
TRADES_COLUMNS = [
    "server_time",
    "local_recv_time",
    "connection_id",
    "tid",
    "side",
    "px",
    "sz",
    "hash",
    "buyer",
    "seller",
    "mid_at_recv",
    "best_bid_at_recv",
    "best_ask_at_recv",
]
COVERAGE_COLUMNS = ["coin", "channel", "connection_id", "start_ms", "end_ms"]


def _run_conn(session, n_conns=1) -> tuple[int, list[int]]:
    run = Run(kind="collector", init_time=0)
    session.add(run)
    session.flush()
    conns = [Connection(run_id=run.id, init_time=0) for _ in range(n_conns)]
    session.add_all(conns)
    session.commit()
    return run.id, [c.id for c in conns]


def _bbo(coin_id, conn_id, t, bid=None, ask=None, recv=None) -> Bbo:
    kwargs = {}
    if bid is not None:
        kwargs.update(bid_px=bid[0] * PX_SCALE, bid_sz=bid[1] * SZ_SCALE, bid_n=bid[2])
    if ask is not None:
        kwargs.update(ask_px=ask[0] * PX_SCALE, ask_sz=ask[1] * SZ_SCALE, ask_n=ask[2])
    return Bbo(
        coin_id=coin_id,
        connection_id=conn_id,
        server_time=t,
        local_recv_time=recv if recv is not None else t + 5,
        **kwargs,
    )


def test_bbo_frame_floats_and_mid(md_session):
    coin_id = make_asset(md_session)
    _, (conn,) = _run_conn(md_session)
    md_session.add_all(
        [
            _bbo(coin_id, conn, 2_000, bid=(100, 2, 3), ask=(101, 4, 5)),
            _bbo(coin_id, conn, 1_000, bid=(99, 1, 1), ask=(100, 1, 2), recv=1_007),
            _bbo(coin_id, conn, 3_000, bid=(100, 2, 3)),  # empty ask side
            _bbo(coin_id, conn, 4_000, bid=(100, 2, 3), ask=(101, 4, 5)),  # outside window
        ]
    )
    md_session.commit()

    df = bbo_frame(md_session, "BTC", 1_000, 4_000)

    assert list(df.columns) == BBO_COLUMNS
    assert df["server_time"].tolist() == [1_000, 2_000, 3_000]  # sorted, half-open
    first = df.iloc[0]
    assert first["local_recv_time"] == 1_007
    assert first["connection_id"] == conn
    assert (first["bid_px"], first["bid_sz"], first["bid_n"]) == (99.0, 1.0, 1)
    assert (first["ask_px"], first["ask_sz"], first["ask_n"]) == (100.0, 1.0, 2)
    assert first["mid"] == 99.5
    assert df.iloc[1]["mid"] == 100.5
    assert math.isnan(df.iloc[2]["ask_px"])
    assert math.isnan(df.iloc[2]["mid"])
    assert df["bid_px"].dtype == float


def test_bbo_frame_excludes_snapshot_rows(md_session):
    coin_id = make_asset(md_session)
    _, (c1, c2) = _run_conn(md_session, n_conns=2)
    side = dict(bid=(100, 1, 1), ask=(101, 1, 1))
    md_session.add_all(
        [
            _bbo(coin_id, c1, 1_000, **side),
            _bbo(coin_id, c1, 1_100, **side),
            _bbo(coin_id, c2, 2_000, **side),
            _bbo(coin_id, c2, 2_100, **side),
        ]
    )
    md_session.commit()

    df = bbo_frame(md_session, "BTC", 0, 10_000, exclude_subscribe_snapshots=True)

    assert df["server_time"].tolist() == [1_100, 2_100]
    assert df["connection_id"].tolist() == [c1, c2]
    assert len(bbo_frame(md_session, "BTC", 0, 10_000)) == 4


def test_bbo_frame_snapshot_exclusion_keeps_null_connection_rows(md_session):
    coin_id = make_asset(md_session)
    _, (c1,) = _run_conn(md_session)
    side = dict(bid=(100, 1, 1), ask=(101, 1, 1))
    md_session.add_all(
        [
            _bbo(coin_id, c1, 1_000, **side),
            _bbo(coin_id, c1, 1_100, **side),
            _bbo(coin_id, None, 1_200, **side),
            _bbo(coin_id, None, 1_300, **side),
        ]
    )
    md_session.commit()

    df = bbo_frame(md_session, "BTC", 0, 10_000, exclude_subscribe_snapshots=True)

    assert df["server_time"].tolist() == [1_100, 1_200, 1_300]
    assert df["connection_id"].isna().tolist() == [False, True, True]


def test_bbo_frame_snapshot_is_first_row_of_connection_not_of_window(md_session):
    coin_id = make_asset(md_session)
    _, (c1,) = _run_conn(md_session)
    side = dict(bid=(100, 1, 1), ask=(101, 1, 1))
    md_session.add_all([_bbo(coin_id, c1, t, **side) for t in (1_000, 2_000, 3_000)])
    md_session.commit()

    # The window starts after the snapshot row; nothing in it is a snapshot.
    df = bbo_frame(md_session, "BTC", 1_500, 10_000, exclude_subscribe_snapshots=True)

    assert df["server_time"].tolist() == [2_000, 3_000]


def test_bbo_frame_only_selects_the_native_perp(md_session):
    perp = make_asset(md_session, "BTC", "perpetual", 0)
    spot = make_asset(md_session, "BTC", "spot", 10_000)
    _, (conn,) = _run_conn(md_session)
    side = dict(bid=(100, 1, 1), ask=(101, 1, 1))
    md_session.add_all([_bbo(perp, conn, 1_000, **side), _bbo(spot, conn, 1_001, **side)])
    md_session.commit()

    df = bbo_frame(md_session, "BTC", 0, 10_000)

    assert df["server_time"].tolist() == [1_000]


def test_bbo_frame_empty_and_unknown_coin(md_session):
    make_asset(md_session)

    df = bbo_frame(md_session, "BTC", 0, 10)

    assert list(df.columns) == BBO_COLUMNS
    assert len(df) == 0
    assert df["bid_px"].dtype == float
    assert df["server_time"].dtype.kind == "i"

    with pytest.raises(ValueError, match="NOPE"):
        bbo_frame(md_session, "NOPE", 0, 10)


def test_trades_frame(md_session):
    coin_id = make_asset(md_session)
    _, (conn,) = _run_conn(md_session)
    md_session.add_all(
        [
            Trade(
                coin_id=coin_id,
                connection_id=conn,
                tid=7,
                server_time=2_000,
                local_recv_time=2_010,
                side="B",
                px=101 * PX_SCALE + PX_SCALE // 2,
                sz=SZ_SCALE // 4,
                hash="0xabc",
                buyer="0xb",
                seller="0xs",
                mid_at_recv=101 * PX_SCALE,
                best_bid_at_recv=100 * PX_SCALE,
                best_ask_at_recv=102 * PX_SCALE,
            ),
            Trade(
                coin_id=coin_id,
                connection_id=conn,
                tid=5,
                server_time=2_000,
                local_recv_time=2_011,
                side="A",
                px=100 * PX_SCALE,
                sz=SZ_SCALE,
            ),
            Trade(
                coin_id=coin_id,
                connection_id=None,
                tid=1,
                server_time=1_000,
                local_recv_time=1_001,
                side="A",
                px=100 * PX_SCALE,
                sz=SZ_SCALE,
            ),
            Trade(  # outside the window
                coin_id=coin_id,
                connection_id=conn,
                tid=9,
                server_time=3_000,
                local_recv_time=3_001,
                side="B",
                px=100 * PX_SCALE,
                sz=SZ_SCALE,
            ),
        ]
    )
    md_session.commit()

    df = trades_frame(md_session, "BTC", 1_000, 3_000)

    assert list(df.columns) == TRADES_COLUMNS
    assert df["tid"].tolist() == [1, 5, 7]  # sorted by server_time, tid
    last = df.iloc[2]
    assert (last["px"], last["sz"]) == (101.5, 0.25)
    assert last["side"] == "B"
    assert (last["hash"], last["buyer"], last["seller"]) == ("0xabc", "0xb", "0xs")
    assert (last["mid_at_recv"], last["best_bid_at_recv"], last["best_ask_at_recv"]) == (
        101.0,
        100.0,
        102.0,
    )
    assert last["connection_id"] == conn
    assert math.isnan(df.iloc[1]["mid_at_recv"])
    assert pd.isna(df.iloc[0]["connection_id"])


def test_trades_frame_empty_and_unknown_coin(md_session):
    make_asset(md_session)

    df = trades_frame(md_session, "BTC", 0, 10)

    assert list(df.columns) == TRADES_COLUMNS
    assert len(df) == 0
    assert df["px"].dtype == float

    with pytest.raises(ValueError, match="NOPE"):
        trades_frame(md_session, "NOPE", 0, 10)


def test_coverage_intervals(md_session):
    btc = make_asset(md_session, "BTC", index=0)
    eth = make_asset(md_session, "ETH", index=1)
    run_id, (c1, c2) = _run_conn(md_session, n_conns=2)
    _, (c_other,) = _run_conn(md_session)
    md_session.add_all(
        [
            ConnectionSubscription(
                connection_id=c2, coin_id=btc, channel="bbo", subscribed_at=5_000
            ),
            ConnectionSubscription(
                connection_id=c1,
                coin_id=btc,
                channel="bbo",
                subscribed_at=1_000,
                unsubscribed_at=4_000,
            ),
            ConnectionSubscription(
                connection_id=c1, coin_id=btc, channel="trades", subscribed_at=1_001
            ),
            ConnectionSubscription(
                connection_id=c1, coin_id=eth, channel="bbo", subscribed_at=1_002
            ),
            ConnectionSubscription(  # belongs to another run
                connection_id=c_other, coin_id=btc, channel="bbo", subscribed_at=1
            ),
        ]
    )
    md_session.commit()

    df = coverage(md_session, run_id)

    assert list(df.columns) == COVERAGE_COLUMNS
    assert df["coin"].tolist() == ["BTC", "BTC", "BTC", "ETH"]
    assert df["channel"].tolist() == ["bbo", "bbo", "trades", "bbo"]
    assert df["start_ms"].tolist() == [1_000, 5_000, 1_001, 1_002]
    assert df["connection_id"].tolist() == [c1, c2, c1, c1]
    assert df.iloc[0]["end_ms"] == 4_000
    assert df["end_ms"].isna().tolist() == [False, True, True, True]


def test_coverage_empty_run(md_session):
    run_id, _ = _run_conn(md_session)

    df = coverage(md_session, run_id)

    assert list(df.columns) == COVERAGE_COLUMNS
    assert len(df) == 0


def test_bbo_frame_snapshot_exclusion_with_window_far_after_connection_start(md_session):
    coin_id = make_asset(md_session)
    _, (old_conn, new_conn) = _run_conn(md_session, n_conns=2)
    md_session.get(Connection, old_conn).init_time = 1_000
    md_session.get(Connection, new_conn).init_time = 600_000
    side = dict(bid=(100, 1, 1), ask=(101, 1, 1))
    md_session.add_all(
        [
            # old_conn: snapshot and an update long before the window, more inside it.
            _bbo(coin_id, old_conn, 1_000, **side),
            _bbo(coin_id, old_conn, 100_000, **side),
            _bbo(coin_id, old_conn, 500_000, **side),
            _bbo(coin_id, old_conn, 700_000, **side),
            # new_conn: starts inside the window, so its first row IS a snapshot.
            _bbo(coin_id, new_conn, 600_100, **side),
            _bbo(coin_id, new_conn, 600_200, **side),
            # past the window end
            _bbo(coin_id, new_conn, 2_000_000, **side),
        ]
    )
    md_session.commit()

    df = bbo_frame(md_session, "BTC", 400_000, 1_000_000, exclude_subscribe_snapshots=True)

    assert df["server_time"].tolist() == [500_000, 600_200, 700_000]
    unfiltered = bbo_frame(md_session, "BTC", 400_000, 1_000_000)
    assert unfiltered["server_time"].tolist() == [500_000, 600_100, 600_200, 700_000]


def test_coverage_omits_subscriptions_without_a_coin(md_session):
    btc = make_asset(md_session)
    run_id, (conn,) = _run_conn(md_session)
    md_session.add_all(
        [
            ConnectionSubscription(
                connection_id=conn, coin_id=btc, channel="bbo", subscribed_at=1_000
            ),
            ConnectionSubscription(
                connection_id=conn, coin_id=None, channel="userEvents", subscribed_at=1_001
            ),
        ]
    )
    md_session.commit()

    df = coverage(md_session, run_id)

    assert df["coin"].tolist() == ["BTC"]
    assert df["channel"].tolist() == ["bbo"]


def test_frames_read_hip3_perps_by_prefixed_name(md_session):
    hip3 = make_asset(md_session, "xyz:NVDA", "hip3", 110_001)
    make_asset(md_session, "xyz:NVDA", "spot", 10_001)          # same name, other type: never selected
    _, (conn,) = _run_conn(md_session)
    md_session.add(_bbo(hip3, conn, 1_000, bid=(100, 1, 1), ask=(101, 1, 1)))
    md_session.commit()

    assert bbo_frame(md_session, "xyz:NVDA", 0, 10_000)["server_time"].tolist() == [1_000]
    assert len(trades_frame(md_session, "xyz:NVDA", 0, 10_000)) == 0


# -- awkward data: empty windows, gaps, duplicate block times, many connections, same-name spot asset --


def _quote(coin_id, conn_id, t, bid) -> Bbo:
    """A one-unit-deep quote with the ask one price unit above the bid."""
    return _bbo(coin_id, conn_id, t, (bid, 1, 1), (bid + 1, 1, 1))


@pytest.mark.integration
def test_window_with_no_rows_inside(md_session):
    """Rows exist only outside the window: both frames are empty, typed, and do not raise."""
    coin = make_asset(md_session)
    md_session.add(_quote(coin, None, 50, 100))
    md_session.add(Trade(coin_id=coin, tid=1, server_time=50, local_recv_time=50, side="B", px=1, sz=1))
    md_session.commit()
    for start, end in [(100, 200), (51, 51), (200, 100)]:
        b = bbo_frame(md_session, "BTC", start, end, exclude_subscribe_snapshots=True)
        t = trades_frame(md_session, "BTC", start, end)
        assert len(b) == 0 and len(t) == 0
        assert b["bid_px"].dtype == float and t["px"].dtype == float


@pytest.mark.integration
def test_gap_between_connections_and_readme_ffill_with_duplicate_times(md_session, md_session_factory):
    """Two connections with a gap: coverage shows the gap, and the README carry-forward recipe
    works although several rows share a server_time (the last stored one wins)."""
    coin = make_asset(md_session)
    tracker = CollectionTracker(md_session_factory)
    run_id = tracker.start_run(0, None, None)
    c1 = tracker.open_connection(run_id, 1_000)
    tracker.add_subscription(c1, coin, "bbo", 1_000)
    c2 = tracker.open_connection(run_id, 6_000)
    tracker.add_subscription(c2, coin, "bbo", 6_000)
    md_session.add_all([
        _quote(coin, c1, 1_000, 100), _quote(coin, c1, 2_000, 101), _quote(coin, c1, 2_000, 102),
        _quote(coin, c2, 6_000, 110), _quote(coin, c2, 6_000, 111), _quote(coin, c2, 7_000, 112),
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


@pytest.mark.integration
def test_exclude_subscribe_snapshots_across_three_connections(md_session, md_session_factory):
    """Three connections: exactly the first row of each is dropped, even when snapshots share a
    server_time with other connections' rows and the window starts mid-connection."""
    coin = make_asset(md_session)
    tracker = CollectionTracker(md_session_factory)
    run_id = tracker.start_run(0, None, None)
    c1, c2, c3 = (tracker.open_connection(run_id, t) for t in (1_000, 3_000, 5_000))
    md_session.add_all([
        _quote(coin, c1, 1_000, 1), _quote(coin, c1, 2_000, 2), _quote(coin, c1, 3_000, 3),
        _quote(coin, c2, 3_000, 4), _quote(coin, c2, 4_000, 5),
        _quote(coin, c3, 5_000, 6), _quote(coin, c3, 5_000, 7), _quote(coin, c3, 6_000, 8),
    ])
    md_session.commit()

    all_rows = bbo_frame(md_session, "BTC", 0, 10_000, exclude_subscribe_snapshots=True)
    assert all_rows["bid_px"].tolist() == [2.0, 3.0, 5.0, 7.0, 8.0]
    window = bbo_frame(md_session, "BTC", 2_500, 5_001, exclude_subscribe_snapshots=True)
    assert window["bid_px"].tolist() == [3.0, 5.0, 7.0]


@pytest.mark.integration
def test_spot_pairs_are_readable_and_perps_win_name_clashes(md_session):
    """Stablecoin/USDC spot pairs (e.g. "@230") are read like perps; if a perp and a spot asset
    ever shared a name, the perp is returned. Unknown names still raise naming the coin."""
    make_asset(md_session, "@230", "spot", 10_230)
    assert len(bbo_frame(md_session, "@230", 0, 1)) == 0
    assert len(trades_frame(md_session, "@230", 0, 1)) == 0
    spot_id = make_asset(md_session, "PURR", "spot", 10_000)
    perp_id = make_asset(md_session, "PURR", "perpetual", 7)
    assert _coin_id(md_session, "PURR") == perp_id != spot_id
    with pytest.raises(ValueError, match="NOPE"):
        bbo_frame(md_session, "NOPE", 0, 1)
