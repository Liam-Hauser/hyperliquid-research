import math

import pandas as pd
import pytest

from research.marketdata.read import bbo_frame, coverage, trades_frame
from research.marketdata.schema import (
    Asset,
    Bbo,
    Connection,
    ConnectionSubscription,
    Run,
    Trade,
)
from research.marketdata.units import PX_SCALE, SZ_SCALE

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


def _asset(session, name="BTC", asset_type="perpetual", index=0) -> int:
    asset = Asset(
        name=name,
        asset_type=asset_type,
        asset_index=index,
        sz_decimals=5,
        first_seen_at=0,
    )
    session.add(asset)
    session.commit()
    return asset.id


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
    coin_id = _asset(md_session)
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
    coin_id = _asset(md_session)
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
    coin_id = _asset(md_session)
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
    coin_id = _asset(md_session)
    _, (c1,) = _run_conn(md_session)
    side = dict(bid=(100, 1, 1), ask=(101, 1, 1))
    md_session.add_all([_bbo(coin_id, c1, t, **side) for t in (1_000, 2_000, 3_000)])
    md_session.commit()

    # The window starts after the snapshot row; nothing in it is a snapshot.
    df = bbo_frame(md_session, "BTC", 1_500, 10_000, exclude_subscribe_snapshots=True)

    assert df["server_time"].tolist() == [2_000, 3_000]


def test_bbo_frame_only_selects_the_native_perp(md_session):
    perp = _asset(md_session, "BTC", "perpetual", 0)
    spot = _asset(md_session, "BTC", "spot", 10_000)
    _, (conn,) = _run_conn(md_session)
    side = dict(bid=(100, 1, 1), ask=(101, 1, 1))
    md_session.add_all([_bbo(perp, conn, 1_000, **side), _bbo(spot, conn, 1_001, **side)])
    md_session.commit()

    df = bbo_frame(md_session, "BTC", 0, 10_000)

    assert df["server_time"].tolist() == [1_000]


def test_bbo_frame_empty_and_unknown_coin(md_session):
    _asset(md_session)

    df = bbo_frame(md_session, "BTC", 0, 10)

    assert list(df.columns) == BBO_COLUMNS
    assert len(df) == 0
    assert df["bid_px"].dtype == float
    assert df["server_time"].dtype.kind == "i"

    with pytest.raises(ValueError, match="NOPE"):
        bbo_frame(md_session, "NOPE", 0, 10)


def test_trades_frame(md_session):
    coin_id = _asset(md_session)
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
    _asset(md_session)

    df = trades_frame(md_session, "BTC", 0, 10)

    assert list(df.columns) == TRADES_COLUMNS
    assert len(df) == 0
    assert df["px"].dtype == float

    with pytest.raises(ValueError, match="NOPE"):
        trades_frame(md_session, "NOPE", 0, 10)


def test_coverage_intervals(md_session):
    btc = _asset(md_session, "BTC", index=0)
    eth = _asset(md_session, "ETH", index=1)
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
    coin_id = _asset(md_session)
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
    btc = _asset(md_session)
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
    hip3 = _asset(md_session, "xyz:NVDA", "hip3", 110_001)
    _asset(md_session, "xyz:NVDA", "spot", 10_001)          # same name, other type: never selected
    _, (conn,) = _run_conn(md_session)
    md_session.add(_bbo(hip3, conn, 1_000, bid=(100, 1, 1), ask=(101, 1, 1)))
    md_session.commit()

    assert bbo_frame(md_session, "xyz:NVDA", 0, 10_000)["server_time"].tolist() == [1_000]
    assert len(trades_frame(md_session, "xyz:NVDA", 0, 10_000)) == 0
