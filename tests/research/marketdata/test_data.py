"""The research data API on the database (hl_general_test): columns, dtypes, flags, coverage, usdc_rate."""
import logging
import time
import types

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from research.marketdata import data
from research.marketdata.schema import (
    Asset,
    AssetCtx,
    Bbo,
    Connection,
    ConnectionSubscription,
    FundingRate,
    Run,
    Trade,
)
from research.marketdata.stablecoins import StableMap
from research.timeutil import parse_time

PX = 10**8
DAY = parse_time("2026-11-01")         # in the past: ranges never reach "now"
M = 60_000
H = 60 * M

BBO_DTYPES = {
    "time": "datetime64[ns, UTC]", "recv_time": "datetime64[ns, UTC]", "coin": "object", "stable": "object",
    "bid_px": "float64", "bid_sz": "float64", "bid_n": "Int64", "ask_px": "float64", "ask_sz": "float64",
    "ask_n": "Int64", "mid": "float64", "spread": "float64", "seed": "bool", "connection_id": "Int64",
}
TRADE_DTYPES = {
    "time": "datetime64[ns, UTC]", "recv_time": "datetime64[ns, UTC]", "coin": "object", "stable": "object",
    "tid": "int64", "side": "object", "px": "float64", "sz": "float64", "replay": "bool",
    "connection_id": "Int64", "hash": "object", "buyer": "object", "seller": "object",
}
CTX_DTYPES = {
    "recv_time": "datetime64[ns, UTC]", "coin": "object", "oracle_px": "float64", "mark_px": "float64",
    "mid_px": "float64", "impact_bid_px": "float64", "impact_ask_px": "float64", "premium": "float64",
    "funding": "float64", "open_interest": "float64", "seed": "bool", "connection_id": "Int64",
}
FUNDING_DTYPES = {"time": "datetime64[ns, UTC]", "coin": "object", "funding_rate": "float64", "premium": "float64"}
SPAN_DTYPES = {"coin": "object", "channel": "object", "start": "datetime64[ns, UTC]", "end": "datetime64[ns, UTC]"}


REAL_STABLE_MAP = data._stable_map


@pytest.fixture(autouse=True)
def _stables(monkeypatch):
    """BTC/ETH priced in USDC, xyz:AAA in USDH (pair "@230"); no API calls."""
    monkeypatch.setattr(data, "_stable_map", lambda: StableMap({"": "USDC", "xyz": "USDH"}, {"USDH": "@230"}))


def _dtypes(df) -> dict[str, str]:
    return {c: str(t) for c, t in df.dtypes.items()}


def _ts(ms):
    return pd.Timestamp(ms, unit="ms", tz="UTC")


def _asset(s, name, kind="perpetual", index=0) -> int:
    a = Asset(name=name, asset_type=kind, asset_index=index, sz_decimals=2, first_seen_at=0)
    s.add(a)
    s.flush()
    return a.id


def _conn(s, init, ended=None, *, run_end=None, run=None) -> int:
    if run is None:
        r = Run(kind="collector", init_time=init, ended_time=run_end if run_end is not None else ended)
        s.add(r)
        s.flush()
        run = r.id
    c = Connection(run_id=run, init_time=init, ended_time=ended)
    s.add(c)
    s.flush()
    return c.id


def _sub(s, conn, coin, at, unsub=None, channels=("bbo", "trades")):
    for ch in channels:
        s.add(ConnectionSubscription(connection_id=conn, coin_id=coin, channel=ch, subscribed_at=at,
                                     unsubscribed_at=unsub))


def _bbo(coin, conn, t, bid=100.0, ask=101.0, recv=None):
    sides = {}
    if bid is not None:
        sides.update(bid_px=round(bid * PX), bid_sz=2 * PX, bid_n=3)
    if ask is not None:
        sides.update(ask_px=round(ask * PX), ask_sz=PX // 2, ask_n=1)
    return Bbo(coin_id=coin, connection_id=conn, server_time=t, local_recv_time=recv if recv is not None else t + 5,
               **sides)


def _trade(coin, conn, tid, t, recv, px=100.0, *, book=True, side="B"):
    at_recv = dict(mid_at_recv=100 * PX, best_bid_at_recv=99 * PX, best_ask_at_recv=101 * PX) if book else {}
    return Trade(coin_id=coin, connection_id=conn, tid=tid, server_time=t, local_recv_time=recv, side=side,
                 px=round(px * PX), sz=PX // 4, hash=f"0x{tid}", buyer="0xb", seller="0xs", **at_recv)


def _ctx(coin, conn, recv, oracle=60483.6, *, mid=60484.1):
    return AssetCtx(coin_id=coin, connection_id=conn, local_recv_time=recv, oracle_px=round(oracle * PX),
                    mark_px=round(60485.5 * PX), mid_px=None if mid is None else round(mid * PX),
                    impact_bid_px=60480 * PX, impact_ask_px=60490 * PX, premium=-638_189_500, funding=12_500_000,
                    open_interest=25 * PX // 10)


def _funding(coin, t, rate=12_500_000, premium=-638_189_500):
    return FundingRate(coin_id=coin, server_time=t, funding_rate=rate, premium=premium)


def test_load_bbo_columns_and_dtypes(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    c = _conn(md_session, DAY, DAY + H)
    md_session.add_all([_bbo(btc, c, DAY + 10, 100.0, 101.0), _bbo(btc, c, DAY + 20, 100.5, None),
                        _bbo(btc, c, DAY + 20, 100.25, 100.75)])
    md_session.commit()

    df = data.load_bbo("BTC", DAY, DAY + H, source=md_session_factory)

    assert _dtypes(df) == BBO_DTYPES and list(df.columns) == list(BBO_DTYPES)    # USDC only: no usdc_rate
    assert df["time"].tolist() == [_ts(DAY + 10), _ts(DAY + 20), _ts(DAY + 20)]
    assert df["recv_time"].iloc[0] == _ts(DAY + 15)
    assert df["bid_px"].tolist() == [100.0, 100.5, 100.25]                      # ties by stored id
    assert (df["bid_sz"].iloc[0], df["bid_n"].iloc[0], df["ask_sz"].iloc[0], df["ask_n"].iloc[0]) == (2.0, 3, 0.5, 1)
    assert df["mid"].iloc[0] == 100.5 and df["spread"].iloc[0] == 1.0
    assert np.isnan(df["ask_px"].iloc[1]) and pd.isna(df["ask_n"].iloc[1])
    assert np.isnan(df["mid"].iloc[1]) and np.isnan(df["spread"].iloc[1])
    assert df["seed"].tolist() == [True, False, False]
    assert df["coin"].tolist() == ["BTC"] * 3 and df["stable"].tolist() == ["USDC"] * 3
    assert df["connection_id"].tolist() == [c] * 3


def test_seed_is_first_row_per_connection_even_outside_window(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    c1 = _conn(md_session, DAY, DAY + H)
    c2 = _conn(md_session, DAY + 2 * H, DAY + 3 * H)
    md_session.add_all([_bbo(btc, c1, DAY + t) for t in (10, 20, 30)]
                       + [_bbo(btc, c2, DAY + 2 * H + t) for t in (5, 5, 9)]
                       + [_bbo(btc, None, DAY + 40)])
    md_session.commit()

    late = data.load_bbo("BTC", DAY + 15, DAY + 4 * H, source=md_session_factory)
    assert late["seed"].tolist() == [False, False, False, True, False, False]   # c1's seed is before the window
    whole = data.load_bbo("BTC", DAY, DAY + 4 * H, source=md_session_factory)
    assert whole["seed"].tolist() == [True, False, False, False, True, False, False]
    assert pd.isna(whole["connection_id"].iloc[3])                             # a row without a connection


def test_load_asset_ctx_exact_floats_seeds_window_and_order(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    eth = _asset(md_session, "ETH", index=1)
    c1 = _conn(md_session, DAY, DAY + H)
    c2 = _conn(md_session, DAY + 2 * H, DAY + 3 * H)
    md_session.add_all([_ctx(eth, c1, DAY + 5), _ctx(btc, c1, DAY + 20, 60490.0, mid=None), _ctx(btc, c1, DAY + 10),
                        _ctx(btc, c2, DAY + 2 * H + 1), _ctx(btc, None, DAY + 30)])
    md_session.commit()

    df = data.load_asset_ctx("BTC", DAY, DAY + H, source=md_session_factory)

    assert _dtypes(df) == CTX_DTYPES and list(df.columns) == list(CTX_DTYPES)
    assert df["recv_time"].tolist() == [_ts(DAY + 10), _ts(DAY + 20), _ts(DAY + 30)]
    first = df.iloc[0]
    assert first["oracle_px"] == 60483.6 and first["premium"] == -0.0006381895 and first["funding"] == 1.25e-05
    assert (first["mark_px"], first["mid_px"], first["impact_bid_px"], first["open_interest"]) == (
        60485.5, 60484.1, 60480.0, 2.5)
    assert np.isnan(df["mid_px"].iloc[1]) and df["oracle_px"].iloc[1] == 60490.0
    assert df["seed"].tolist() == [True, False, False] and df["connection_id"].iloc[0] == c1
    assert pd.isna(df["connection_id"].iloc[2])
    both = data.load_asset_ctx(["ETH", "BTC"], DAY, DAY + 3 * H, source=md_session_factory)
    assert both["coin"].tolist() == ["BTC"] * 4 + ["ETH"] and both["seed"].tolist() == [True, False, False, True, True]
    late = data.load_asset_ctx("BTC", DAY + 15, DAY + 3 * H, source=md_session_factory)    # c1's seed is before it
    assert late["seed"].tolist() == [False, False, True]
    assert len(data.load_asset_ctx("BTC", DAY + 40, DAY + H, source=md_session_factory)) == 0
    with pytest.raises(ValueError, match="NOPE"):
        data.load_asset_ctx(["BTC", "NOPE"], DAY, DAY + H, source=md_session_factory)


def test_load_funding_exact_rates_window_and_order(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    eth = _asset(md_session, "ETH", index=1)
    md_session.add_all([_funding(eth, DAY + H), _funding(btc, DAY + 2 * H, -3_147_600), _funding(btc, DAY + H),
                        _funding(btc, DAY + 3 * H)])
    md_session.commit()

    df = data.load_funding(["ETH", "BTC"], DAY + H, DAY + 3 * H, source=md_session_factory)

    assert _dtypes(df) == FUNDING_DTYPES and list(df.columns) == list(FUNDING_DTYPES)
    assert df[["coin", "time"]].values.tolist() == [["BTC", _ts(DAY + H)], ["BTC", _ts(DAY + 2 * H)],
                                                    ["ETH", _ts(DAY + H)]]            # [start, end), coin then time
    assert df["funding_rate"].tolist() == [1.25e-05, -3.1476e-06, 1.25e-05]
    assert df["premium"].tolist() == [-0.0006381895] * 3
    empty = data.load_funding("BTC", DAY + 10 * H, DAY + 11 * H, source=md_session_factory)
    assert len(empty) == 0 and _dtypes(empty) == FUNDING_DTYPES
    with pytest.raises(ValueError, match="NOPE"):
        data.load_funding(["BTC", "NOPE"], DAY, DAY + H, source=md_session_factory)


def test_ctx_coverage_is_a_channel(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    c = _conn(md_session, DAY, DAY + H)
    _sub(md_session, c, btc, DAY + 5 * M, unsub=DAY + 30 * M, channels=("activeAssetCtx",))
    _sub(md_session, c, btc, DAY)
    md_session.commit()

    cov = data.load_coverage("BTC", DAY, DAY + H, channel="activeAssetCtx", source=md_session_factory)
    assert cov.values.tolist() == [["BTC", "activeAssetCtx", _ts(DAY + 5 * M), _ts(DAY + 30 * M)]]
    gaps = data.load_gaps("BTC", DAY, DAY + H, channel="activeAssetCtx", source=md_session_factory)
    assert gaps.values.tolist() == [["BTC", "activeAssetCtx", _ts(DAY), _ts(DAY + 5 * M)],
                                    ["BTC", "activeAssetCtx", _ts(DAY + 30 * M), _ts(DAY + H)]]
    assert set(data.load_coverage("BTC", DAY, DAY + H, source=md_session_factory)["channel"]) == {
        "bbo", "trades", "activeAssetCtx"}


def test_replay_rule(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    c1 = _conn(md_session, DAY, DAY + H)
    c2 = _conn(md_session, DAY + 2 * H, DAY + 3 * H)
    md_session.add_all([
        _trade(btc, c1, 1, DAY - 50 * M, DAY + 100, book=False),        # replayed on subscribe: one message,
        _trade(btc, c1, 2, DAY - 40 * M, DAY + 100, book=False),        # both older than the connection
        _trade(btc, c1, 3, DAY + 500, DAY + 600, book=False),           # live, before any book: not first
        _trade(btc, c1, 4, DAY + 700, DAY + 800),                        # live with a book
        _trade(btc, c2, 5, DAY + 2 * H + 10, DAY + 2 * H + 20),          # c2's first message has a book
        _trade(btc, c2, 6, DAY + 2 * H + 30, DAY + 2 * H + 40, book=False),
    ])
    md_session.commit()

    df = data.load_trades("BTC", DAY - H, DAY + 4 * H, source=md_session_factory)
    assert df["tid"].tolist() == [1, 2, 3, 4, 5, 6]
    assert df["replay"].tolist() == [True, True, False, False, False, False]
    later = data.load_trades("BTC", DAY, DAY + 4 * H, source=md_session_factory)   # window skips the replay
    assert later["tid"].tolist() == [3, 4, 5, 6] and not later["replay"].any()


def test_replay_flags_on_a_frame_is_the_same_rule():
    frame = pd.DataFrame({
        "connection_id": [1, 1, 1, 2], "coin": ["A", "A", "A", "A"], "local_recv_time": [5, 5, 9, 3],
        "mid_at_recv": [np.nan, np.nan, np.nan, 1.0], "best_bid_at_recv": [np.nan] * 3 + [1.0],
        "best_ask_at_recv": [np.nan] * 3 + [1.0]})
    assert data.replay_flags(frame).tolist() == [True, True, False, False]


def test_empty_range_returns_typed_empty_frame(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    _asset(md_session, "xyz:AAA", "hip3", 110_000)
    c = _conn(md_session, DAY, DAY + H)
    md_session.add_all([_bbo(btc, c, DAY + 10), _trade(btc, c, 1, DAY + 10, DAY + 20)])
    md_session.commit()

    for coins in ("BTC", ["BTC", "xyz:AAA"]):
        bbo = data.load_bbo(coins, DAY + H, DAY + 2 * H, source=md_session_factory)
        trades = data.load_trades(coins, DAY + H, DAY + 2 * H, source=md_session_factory)
        assert len(bbo) == 0 and len(trades) == 0
        rate = {} if coins == "BTC" else {"usdc_rate": "float64"}
        assert _dtypes(bbo) == {**BBO_DTYPES, **rate} and _dtypes(trades) == {**TRADE_DTYPES, **rate}
    assert len(data.with_mid_before(trades, bbo)) == 0


def test_unknown_coin_raises(md_session, md_session_factory):
    _asset(md_session, "BTC")
    md_session.commit()
    for load in (data.load_bbo, data.load_trades, data.load_coverage, data.load_gaps):
        with pytest.raises(ValueError, match="NOPE"):
            load(["BTC", "NOPE"], DAY, DAY + H, source=md_session_factory)
    with pytest.raises(ValueError, match="after"):
        data.load_bbo("BTC", DAY, DAY, source=md_session_factory)


def test_coverage_and_gaps_across_two_runs(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    _asset(md_session, "ETH", index=1)
    run1 = Run(kind="collector", init_time=DAY, ended_time=DAY + 10 * M)
    run2 = Run(kind="collector", init_time=DAY + 20 * M, ended_time=DAY + 30 * M)
    md_session.add_all([run1, run2])
    md_session.flush()
    c1a = _conn(md_session, DAY, DAY + 5 * M, run=run1.id)
    c1b = _conn(md_session, DAY + 5 * M, DAY + 10 * M, run=run1.id)          # touching: merged with c1a
    c2 = _conn(md_session, DAY + 20 * M, DAY + 30 * M, run=run2.id)
    _sub(md_session, c1a, btc, DAY)
    _sub(md_session, c1b, btc, DAY + 5 * M)
    _sub(md_session, c2, btc, DAY + 20 * M, channels=("bbo",))               # no trades in run 2
    md_session.commit()
    lo, hi = DAY + 2 * M, DAY + 25 * M

    cov = data.load_coverage(["ETH", "BTC"], lo, hi, source=md_session_factory)
    assert _dtypes(cov) == SPAN_DTYPES
    assert cov.values.tolist() == [
        ["BTC", "bbo", _ts(lo), _ts(DAY + 10 * M)], ["BTC", "bbo", _ts(DAY + 20 * M), _ts(hi)],
        ["BTC", "trades", _ts(lo), _ts(DAY + 10 * M)]]
    gaps = data.load_gaps(["ETH", "BTC"], lo, hi, source=md_session_factory)
    assert _dtypes(gaps) == SPAN_DTYPES
    assert gaps.values.tolist() == [
        ["BTC", "bbo", _ts(DAY + 10 * M), _ts(DAY + 20 * M)], ["BTC", "trades", _ts(DAY + 10 * M), _ts(hi)],
        ["BTC", "activeAssetCtx", _ts(lo), _ts(hi)], ["ETH", "bbo", _ts(lo), _ts(hi)],
        ["ETH", "trades", _ts(lo), _ts(hi)], ["ETH", "activeAssetCtx", _ts(lo), _ts(hi)]]    # never covered
    only_bbo = data.load_gaps("BTC", lo, hi, channel="bbo", source=md_session_factory)
    assert only_bbo.values.tolist() == [["BTC", "bbo", _ts(DAY + 10 * M), _ts(DAY + 20 * M)]]
    none = data.load_coverage("ETH", lo, hi, source=md_session_factory)
    assert len(none) == 0 and _dtypes(none) == SPAN_DTYPES
    with pytest.raises(ValueError, match="l2Book"):
        data.load_gaps("BTC", lo, hi, channel="l2Book", source=md_session_factory)


def test_open_subscription_covered_until_now(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    now = int(time.time() * 1000)
    c = _conn(md_session, now - 10 * M)                                        # live: never closed, recent row
    _sub(md_session, c, btc, now - 10 * M)
    md_session.add(_bbo(btc, c, now - 2_000))
    md_session.commit()

    before = int(time.time() * 1000)
    cov = data.load_coverage("BTC", now - H, now + H, source=md_session_factory)
    after = int(time.time() * 1000)
    assert cov["start"].tolist() == [_ts(now - 10 * M)] * 2
    assert all(_ts(before) <= end <= _ts(after) for end in cov["end"])
    gaps = data.load_gaps("BTC", now - H, now + H, channel="trades", source=md_session_factory)
    assert gaps[["start", "end"]].values.tolist() == [[_ts(now - H), _ts(now - 10 * M)]]
    live = data.load_bbo("BTC", now - H, now + H, source=md_session_factory)          # live data is readable
    assert live["seed"].tolist() == [True]                                        # an open connection's seed


def _usdc_world(md_session):
    """BTC (USDC), xyz:AAA (USDH) and the USDH/USDC pair "@230" with a gap in its coverage; two connections."""
    btc = _asset(md_session, "BTC")
    aaa = _asset(md_session, "xyz:AAA", "hip3", 110_000)
    pair = _asset(md_session, "@230", "spot", 10_230)
    run = Run(kind="collector", init_time=DAY, ended_time=DAY + 30 * M)
    md_session.add(run)
    md_session.flush()
    c1 = _conn(md_session, DAY, DAY + 10 * M, run=run.id)
    c2 = _conn(md_session, DAY + 20 * M, DAY + 30 * M, run=run.id)
    for c, at in ((c1, DAY), (c2, DAY + 20 * M)):
        _sub(md_session, c, btc, at)
        _sub(md_session, c, aaa, at)
    _sub(md_session, c1, pair, DAY, unsub=DAY + 8 * M, channels=("bbo",))    # pair gap: 8-10 min, then 10-20
    _sub(md_session, c2, pair, DAY + 20 * M, channels=("bbo",))
    md_session.add_all([
        _bbo(pair, c1, DAY + 1 * M, 1.0, 1.002), _bbo(pair, c1, DAY + 5 * M, 0.998, 1.0),
        _bbo(pair, c2, DAY + 21 * M, 1.002, 1.002),
        *(_bbo(aaa, c, DAY + int(t * M)) for c, t in ((c1, 0.5), (c1, 2), (c1, 5), (c1, 7), (c1, 9), (c2, 20.5), (c2, 22))),
        _bbo(btc, c1, DAY + 3 * M),
        _trade(aaa, c1, 1, DAY + 2 * M, DAY + 2 * M + 10), _trade(aaa, c1, 2, DAY + 9 * M, DAY + 9 * M + 10),
        _trade(aaa, c1, 0, DAY - 30 * M, DAY + 100, book=False),                 # replayed on subscribe
        _trade(btc, c1, 5, DAY - M, DAY + 50, book=False), _trade(btc, c1, 6, DAY + 4 * M, DAY + 4 * M + 10),
    ])
    md_session.commit()


def test_usdc_rate(md_session, md_session_factory):
    _usdc_world(md_session)

    bbo = data.load_bbo(["xyz:AAA", "BTC"], DAY, DAY + 30 * M, source=md_session_factory)
    assert list(bbo.columns) == [*BBO_DTYPES, "usdc_rate"] and bbo["usdc_rate"].dtype == "float64"
    btc_rows, aaa_rows = bbo[bbo["coin"] == "BTC"], bbo[bbo["coin"] == "xyz:AAA"]
    assert btc_rows["usdc_rate"].tolist() == [1.0] and set(aaa_rows["stable"]) == {"USDH"}
    # before the pair's first row, at/after it, exact time, carried, in the pair's gap, after the gap but before
    # the pair's next row (never the pre-gap mid), after it
    expected = [np.nan, 1.001, 0.999, 0.999, np.nan, np.nan, 1.002]
    np.testing.assert_allclose(aaa_rows["usdc_rate"].to_numpy(), expected)
    trades = data.load_trades("xyz:AAA", DAY, DAY + 30 * M, source=md_session_factory)
    np.testing.assert_allclose(trades["usdc_rate"].to_numpy(), [1.001, np.nan])
    late = data.load_bbo("xyz:AAA", DAY + 6 * M, DAY + 30 * M, source=md_session_factory)  # pair row before start
    np.testing.assert_allclose(late["usdc_rate"].to_numpy(), [0.999, np.nan, np.nan, 1.002])
    pairs = data.load_bbo("@230", DAY, DAY + 30 * M, source=md_session_factory)
    assert set(pairs["stable"]) == {"USDC"} and "usdc_rate" not in pairs


def test_usdc_rate_counts_a_starting_quote_older_than_its_subscription(md_session, md_session_factory, tmp_path):
    """The exchange stamps the starting book with its last block, up to a second before we subscribed."""
    from research.marketdata.export import export_range
    aaa, pair = _asset(md_session, "xyz:AAA", "hip3", 110_000), _asset(md_session, "@230", "spot", 10_230)
    c = _conn(md_session, DAY, DAY + 10 * M)
    _sub(md_session, c, aaa, DAY + 100)
    _sub(md_session, c, pair, DAY + 100, unsub=DAY + 6 * M, channels=("bbo",))
    md_session.add_all([_bbo(pair, c, DAY - 700, 1.0, 1.002, recv=DAY + 150), _bbo(aaa, c, DAY - 600, recv=DAY + 160),
                        _bbo(aaa, c, DAY + 50, recv=DAY + 200), _bbo(aaa, c, DAY + 5 * M),
                        _bbo(aaa, c, DAY + 6 * M)])              # the pair's coverage has just ended
    md_session.commit()
    for start, rates in ((DAY - H, [1.001] * 3 + [np.nan]), (DAY, [1.001] * 2 + [np.nan])):      # from DAY the quote is the row before
        folder = tmp_path / str(start)
        export_range(md_session_factory, start, DAY + 10 * M, folder, stablecoins=FOLDER_STABLES)
        for source in (md_session_factory, folder):
            df = data.load_bbo("xyz:AAA", start, DAY + 10 * M, source=source)
            np.testing.assert_allclose(df["usdc_rate"].to_numpy(), rates, err_msg=str(source))


def _pair_and_coin(md_session, quote, coin_at: int, *, covered_until: int) -> None:
    """A USDH coin and its pair, collected from DAY to ``covered_until``; ``quote``: the pair row's (time, receive time)."""
    aaa, pair = _asset(md_session, "xyz:AAA", "hip3", 110_000), _asset(md_session, "@230", "spot", 10_230)
    c = _conn(md_session, DAY, covered_until)
    _sub(md_session, c, aaa, DAY)
    _sub(md_session, c, pair, DAY, channels=("bbo",))
    md_session.add_all([_bbo(pair, c, quote[0], 1.0, 1.002, recv=quote[1]), _bbo(aaa, c, coin_at)])
    md_session.commit()


@pytest.mark.parametrize("quote, coin_at, covered_until", [
    ((DAY + M, DAY + M - 30), DAY + 2 * M, DAY + 10 * M),                 # our clock runs behind the exchange's
    ((DAY + 89_950, DAY + 90_100), DAY + 90_020, DAY + 90_100),           # received as the last row of a crashed run
])
def test_usdc_rate_does_not_depend_on_the_window_or_the_source(md_session, md_session_factory, tmp_path, quote, coin_at,
                                                               covered_until):
    from research.marketdata.export import export_range
    _pair_and_coin(md_session, quote, coin_at, covered_until=covered_until)
    for start in (DAY, DAY + 90_000):
        folder = tmp_path / str(start)
        export_range(md_session_factory, start, DAY + 10 * M, folder, stablecoins=FOLDER_STABLES)
        for source in (md_session_factory, folder):
            df = data.load_bbo("xyz:AAA", start, DAY + 10 * M, source=source)
            np.testing.assert_allclose(df["usdc_rate"].to_numpy(), [1.001], err_msg=f"{start} {source}")


def test_a_range_export_has_the_starting_book_of_a_connection_that_opens_just_after_it(md_session, md_session_factory,
                                                                                       tmp_path):
    from research.marketdata.export import export_range
    btc = _asset(md_session, "BTC")
    c1, c2 = _conn(md_session, DAY, DAY + 9 * M), _conn(md_session, DAY + 10 * M + 10, DAY + 20 * M)
    for c, at in ((c1, DAY), (c2, DAY + 10 * M + 10)):
        _sub(md_session, c, btc, at)
    md_session.add_all([_bbo(btc, c1, DAY + 5), _bbo(btc, c1, DAY + 6), _bbo(btc, c2, DAY + 10 * M - 500, recv=DAY + 10 * M + 60)])
    md_session.commit()
    export_range(md_session_factory, DAY, DAY + 10 * M, tmp_path / "o", stablecoins=FOLDER_STABLES)
    frames = [data.load_bbo("BTC", DAY, DAY + 10 * M, source=s) for s in (md_session_factory, tmp_path / "o")]
    pd.testing.assert_frame_equal(*frames)
    assert frames[0]["seed"].tolist() == [True, False, True]


def test_reads_work_offline_and_never_guess_an_unknown_stablecoin(md_session, md_session_factory, monkeypatch,
                                                                    caplog):
    import research.data.hl_market_client as hl_client
    _usdc_world(md_session)
    data._loaded_stable_map.cache_clear()
    monkeypatch.setattr(data, "_stablecoin_lookup_failed_s", None)
    monkeypatch.setattr(data, "_stable_map", REAL_STABLE_MAP)
    outage = types.SimpleNamespace(spot_meta=lambda: (_ for _ in ()).throw(ConnectionError("no network")))
    monkeypatch.setattr(hl_client, "default_client", lambda: outage)

    with caplog.at_level(logging.WARNING, logger="research.marketdata.data"):
        bbo = data.load_bbo(["BTC", "@230", "xyz:AAA"], DAY, DAY + 30 * M, source=md_session_factory)
    assert [r.levelno for r in caplog.records] == [logging.WARNING] and "no network" in caplog.text
    assert bbo.groupby("coin")["stable"].first().to_dict() == {"@230": "?", "BTC": "USDC", "xyz:AAA": "?"}
    rate = bbo.groupby("coin")["usdc_rate"]
    assert rate.apply(lambda s: s.eq(1.0).all()).to_dict() == {"@230": False, "BTC": True, "xyz:AAA": False}
    assert bbo.loc[bbo["coin"] == "xyz:AAA", "usdc_rate"].isna().all()           # never 1.0 for an unknown
    assert data.load_trades("BTC", DAY, DAY + 30 * M, source=md_session_factory)["tid"].tolist() == [6]

    assert len(caplog.records) == 1                 # the second read did not wait for the API again

    healthy = types.SimpleNamespace(
        spot_meta=lambda: {"tokens": [{"index": 0, "name": "USDC"}], "universe": []},
        perp_dexs=lambda: [{"name": "xyz"}], meta=lambda dex: {})
    asked = []
    monkeypatch.setattr(hl_client, "default_client", lambda: asked.append(1) or healthy)
    data.load_bbo("BTC", DAY, DAY + 30 * M, source=md_session_factory)
    assert asked == []
    monkeypatch.setattr(data, "_STABLECOIN_RETRY_S", 0)                       # later, it asks again
    assert set(data.load_bbo("xyz:AAA", DAY, DAY + 30 * M, source=md_session_factory)["stable"]) == {"USDC"}
    monkeypatch.setattr(data, "_STABLECOIN_RETRY_S", 1e9)                     # a failure in another thread, meanwhile
    assert set(data.load_bbo("xyz:AAA", DAY, DAY + 30 * M, source=md_session_factory)["stable"]) == {"USDC"}
    assert asked == [1] and len(caplog.records) == 1                          # looked up once, and used
    assert data._loaded_stable_map() is data._loaded_stable_map()
    data._loaded_stable_map.cache_clear()


def test_with_mid_before_never_uses_equal_time_or_other_connection(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    eth = _asset(md_session, "ETH", index=1)
    c1 = _conn(md_session, DAY, DAY + H)
    c2 = _conn(md_session, DAY + H, DAY + 2 * H)
    md_session.add_all([
        _bbo(btc, c1, DAY + 100, 9.0, 11.0), _bbo(btc, c1, DAY + 200, 19.0, 21.0), _bbo(eth, c1, DAY + 150, 49.0, 51.0),
        _trade(btc, c1, 1, DAY + 50, DAY + 60, px=10.0),       # no earlier bbo
        _trade(btc, c1, 2, DAY + 200, DAY + 210, px=12.0),     # same time as a bbo row: uses the one before
        _trade(btc, c1, 3, DAY + 300, DAY + 310, px=19.0),
        _trade(btc, c2, 4, DAY + H + 10, DAY + H + 20, px=19.0),   # new connection, no bbo on it yet
        _trade(btc, None, 5, DAY + H + 30, DAY + H + 40, px=19.0),
        _trade(eth, c1, 6, DAY + 160, DAY + 170, px=52.0),
    ])
    md_session.commit()
    bbo = data.load_bbo(["BTC", "ETH"], DAY, DAY + 2 * H, source=md_session_factory)
    trades = data.load_trades(["BTC", "ETH"], DAY, DAY + 2 * H, source=md_session_factory)

    out = data.with_mid_before(trades, bbo)

    assert "mid_before" not in trades and out["tid"].tolist() == trades["tid"].tolist() == [1, 2, 3, 4, 5, 6]
    np.testing.assert_allclose(out["mid_before"].to_numpy(), [np.nan, 10.0, 20.0, np.nan, np.nan, 50.0])
    np.testing.assert_allclose(out["dist"].to_numpy(), [np.nan, 2.0, -1.0, np.nan, np.nan, 2.0])
    assert out["mid_before"].dtype == "float64" and out["dist"].dtype == "float64"


def test_multi_coin_and_time_inputs(md_session, md_session_factory):
    btc = _asset(md_session, "BTC")
    eth = _asset(md_session, "ETH", index=1)
    c = _conn(md_session, DAY - H, DAY + H)
    md_session.add_all([_bbo(eth, c, DAY + 5), _bbo(btc, c, DAY + 7), _bbo(btc, c, DAY - 1),
                        _trade(eth, c, 2, DAY + 5, DAY + 6), _trade(btc, c, 9, DAY + 8, DAY + 9),
                        _trade(btc, c, 3, DAY + 8, DAY + 9)])
    md_session.commit()

    by_str = data.load_bbo(["ETH", "BTC"], "2026-11-01", "2026-11-01T01:00", source=md_session_factory)
    by_ms = data.load_bbo(["ETH", "BTC"], DAY, DAY + H, source=md_session_factory)
    pd.testing.assert_frame_equal(by_str, by_ms)
    assert by_ms["coin"].tolist() == ["BTC", "ETH"]
    trades = data.load_trades(["ETH", "BTC"], "2026-11-01", DAY + H, source=md_session_factory)
    assert trades[["coin", "tid"]].values.tolist() == [["BTC", 3], ["BTC", 9], ["ETH", 2]]


def test_a_perp_wins_over_a_same_named_spot_asset(md_session, md_session_factory):
    spot = _asset(md_session, "PURR", "spot", 10_000)
    perp = _asset(md_session, "PURR", "perpetual", 7)
    c = _conn(md_session, DAY, DAY + H)
    md_session.add_all([_bbo(spot, c, DAY + 1, 1.0, 2.0), _bbo(perp, c, DAY + 2, 5.0, 6.0)])
    md_session.commit()
    assert data.load_bbo("PURR", DAY, DAY + H, source=md_session_factory)["bid_px"].tolist() == [5.0]


def test_a_spot_pair_quoted_in_another_stablecoin_is_converted_like_a_perp(md_session, md_session_factory, tmp_path, monkeypatch):
    """HYPE/USDH at 40, USDH/USDC at (1.0 + 1.004) / 2 = 1.002; from the database and from an export folder."""
    from research.marketdata.export import export_range
    stables = StableMap({"": "USDC"}, {"USDH": "@230"}, {"@230": "USDC", "@232": "USDH", "@107": "USDC"})
    monkeypatch.setattr(data, "_stable_map", lambda: stables)
    hype, pair, plain = (_asset(md_session, name, "spot", 10_000 + int(name[1:])) for name in ("@232", "@230", "@107"))
    conn = _conn(md_session, DAY, DAY + H)
    for coin in (hype, pair, plain):
        _sub(md_session, conn, coin, DAY)
    md_session.add_all([_bbo(pair, conn, DAY + 1_000, 1.0, 1.004), _bbo(hype, conn, DAY + 2_000, 40.0, 40.0),
                        _bbo(plain, conn, DAY + 2_000, 41.0, 41.0)])
    md_session.commit()
    export_range(md_session_factory, DAY, DAY + H, tmp_path / "out", stablecoins=stables)
    for source in (md_session_factory, tmp_path / "out"):
        got = data.load_bbo(["@232", "@107"], DAY, DAY + H, source=source).set_index("coin")
        assert got["stable"].to_dict() == {"@107": "USDC", "@232": "USDH"}
        assert got["usdc_rate"].to_dict() == pytest.approx({"@107": 1.0, "@232": 1.002})


# -- export folders as a source ----------------------------------------------------------------------------

LO, HI = DAY - H, DAY + 30 * M
FOLDER_STABLES = StableMap({"": "USDC", "xyz": "USDH"}, {"USDH": "@230"})


def _export_world(md_session, md_session_factory, out):
    from research.marketdata.export import export_range
    _usdc_world(md_session)
    export_range(md_session_factory, LO, HI, out, stablecoins=FOLDER_STABLES)


def _assert_same_everywhere(md_session_factory, folder, windows=((LO, HI), (DAY + 6 * M, HI))):
    for lo, hi in windows:
        for coins in (["xyz:AAA", "BTC"], "BTC", ["@230"], "xyz:AAA"):
            for load in (data.load_bbo, data.load_trades, data.load_coverage, data.load_gaps):
                pd.testing.assert_frame_equal(load(coins, lo, hi, source=md_session_factory),
                                              load(coins, lo, hi, source=folder), obj=f"{load.__name__}{coins}")
    lo, hi = windows[0]
    pd.testing.assert_frame_equal(data.load_gaps("BTC", lo, hi, channel="bbo", source=md_session_factory),
                                  data.load_gaps("BTC", lo, hi, channel="bbo", source=folder))


def test_folder_and_database_give_identical_frames(md_session, md_session_factory, tmp_path):
    _export_world(md_session, md_session_factory, tmp_path / "out")
    folder = tmp_path / "out"

    trades = data.load_trades(["xyz:AAA", "BTC"], LO, HI, source=folder)
    assert trades.set_index(["coin", "tid"])["replay"].to_dict() == {
        ("BTC", 5): True, ("BTC", 6): False, ("xyz:AAA", 0): True, ("xyz:AAA", 1): False, ("xyz:AAA", 2): False}
    bbo = data.load_bbo(["xyz:AAA", "BTC"], LO, HI, source=folder)
    assert "usdc_rate" in bbo and bbo["seed"].sum() == 3 and set(bbo["stable"]) == {"USDC", "USDH"}
    np.testing.assert_allclose(bbo[bbo["coin"] == "xyz:AAA"]["usdc_rate"].to_numpy(),
                               [np.nan, 1.001, 0.999, 0.999, np.nan, np.nan, 1.002])
    _assert_same_everywhere(md_session_factory, folder)


def test_folder_and_database_give_identical_ctx_funding_and_ctx_coverage(md_session, md_session_factory, tmp_path):
    _usdc_world(md_session)
    btc = md_session.scalar(select(Asset.id).where(Asset.name == "BTC"))
    c1, c2 = md_session.scalars(select(Connection.id).order_by(Connection.init_time)).all()
    _sub(md_session, c1, btc, DAY, channels=("activeAssetCtx",))
    _sub(md_session, c2, btc, DAY + 20 * M, channels=("activeAssetCtx",))
    md_session.add_all([_ctx(btc, c1, DAY + 3 * M), _ctx(btc, c1, DAY + 4 * M, 60500.5), _ctx(btc, c2, DAY + 21 * M),
                        _funding(btc, DAY - 10 * M), _funding(btc, DAY + 15 * M, -3_147_600),    # one in a gap
                        _funding(btc, DAY + 45 * M)])                                            # after the range
    md_session.commit()
    from research.marketdata.export import export_range
    folder = tmp_path / "out"
    export_range(md_session_factory, LO, HI, folder, stablecoins=FOLDER_STABLES)

    for lo, hi in ((LO, HI), (DAY + 6 * M, HI), (DAY + 3 * M, DAY + 21 * M)):
        for coins in (["xyz:AAA", "BTC"], "BTC", ["@230"]):
            for load in (data.load_asset_ctx, data.load_funding, data.load_coverage, data.load_gaps):
                pd.testing.assert_frame_equal(load(coins, lo, hi, source=md_session_factory),
                                              load(coins, lo, hi, source=folder), obj=f"{load.__name__}{coins}")
    ctx = data.load_asset_ctx("BTC", LO, HI, source=folder)
    assert ctx["seed"].tolist() == [True, False, True] and ctx["oracle_px"].tolist() == [60483.6, 60500.5, 60483.6]
    assert data.load_funding("BTC", LO, HI, source=folder)["funding_rate"].tolist() == [1.25e-05, -3.1476e-06]
    cov = data.load_coverage("BTC", LO, HI, channel="activeAssetCtx", source=folder)
    assert cov["start"].tolist() == [_ts(DAY), _ts(DAY + 20 * M)]


def test_an_export_folder_from_before_ctx_and_funding_says_so(md_session, md_session_factory, tmp_path):
    _export_world(md_session, md_session_factory, tmp_path / "out")
    for name in ("asset_ctx.parquet", "funding.parquet"):
        (tmp_path / "out" / name).unlink()
    for load in (data.load_asset_ctx, data.load_funding):
        with pytest.raises(ValueError, match="re-export"):
            load("BTC", LO, HI, source=tmp_path / "out")
    assert len(data.load_bbo("BTC", LO, HI, source=tmp_path / "out")) == 1


def test_a_range_export_keeps_the_pairs_quote_in_force_at_its_start(md_session, md_session_factory, tmp_path):
    from research.marketdata.export import export_range
    _usdc_world(md_session)
    after_first_pair_row, after_pair_gap = DAY + 6 * M, DAY + 9 * M
    covered_again_without_a_quote = DAY + 20 * M + 30_000
    for start, expected in ((after_first_pair_row, [0.999, np.nan, np.nan, 1.002]),
                            (covered_again_without_a_quote, [np.nan, 1.002]),
                            (after_pair_gap, [np.nan, np.nan, 1.002])):   # no quote in force across a gap
        folder = tmp_path / f"from_{start}"
        export_range(md_session_factory, start, HI, folder, stablecoins=FOLDER_STABLES)
        for source in (folder, md_session_factory):
            rows = data.load_bbo("xyz:AAA", start, HI, source=source)
            np.testing.assert_allclose(rows["usdc_rate"].to_numpy(), expected, err_msg=str(source))
        _assert_same_everywhere(md_session_factory, folder, windows=((start, HI),))
    conn = md_session.scalar(select(Bbo.connection_id).where(Bbo.server_time == DAY + 5 * M)
                             .join(Asset, Asset.id == Bbo.coin_id).where(Asset.name == "@230"))
    # Only stablecoin pairs price anything, and one whose coverage ends at the start prices nothing after it.
    other = _asset(md_session, "@7", "spot", 10_007)
    _sub(md_session, conn, other, DAY, channels=("bbo",))
    md_session.add(_bbo(other, conn, DAY + 5 * M))
    md_session.commit()
    export_range(md_session_factory, DAY + 8 * M, HI, tmp_path / f"from_{DAY + 8 * M}",
                 stablecoins=FOLDER_STABLES)

    def pair_row_times(start):
        rows = pd.read_parquet(tmp_path / f"from_{start}" / "bbo.parquet", filters=[("coin", "==", "@230")])
        return rows["server_time"].tolist()
    assert pair_row_times(after_first_pair_row) == [DAY + 5 * M, DAY + 21 * M]    # the row before the range, then its own
    coverage = pd.read_csv(tmp_path / f"from_{after_first_pair_row}" / "coverage.csv").query("coin == '@230'")
    assert coverage["start_ms"].tolist()[:2] == [DAY + 5 * M, after_first_pair_row]
    assert coverage["end_ms"].tolist()[0] == after_first_pair_row            # up to the range, not into it
    assert pair_row_times(DAY + 8 * M) == [DAY + 21 * M]
    assert "@7" not in set(pd.read_parquet(tmp_path / f"from_{DAY + 8 * M}" / "bbo.parquet")["coin"])
    assert pair_row_times(covered_again_without_a_quote) == [DAY + 21 * M]
    assert pair_row_times(after_pair_gap) == [DAY + 21 * M]                       # a gap since: nothing in force


def test_old_export_folder_without_replay_loads_the_same(md_session, md_session_factory, tmp_path):
    # The fixture is a full export (the window holds every connection's whole data); a windowed export that
    # cut off a connection's first message can differ from the database for old folders (data.py docstring).
    import pyarrow.parquet as pq
    _export_world(md_session, md_session_factory, tmp_path / "out")
    path = tmp_path / "out" / "trades.parquet"
    table = pq.read_table(path)
    assert "replay" in table.column_names
    pq.write_table(table.drop_columns(["replay"]), path)

    _assert_same_everywhere(md_session_factory, tmp_path / "out")


def test_folder_rejects_unknown_coins_and_non_folders(md_session, md_session_factory, tmp_path):
    _export_world(md_session, md_session_factory, tmp_path / "out")
    for load in (data.load_bbo, data.load_trades, data.load_coverage, data.load_gaps):
        with pytest.raises(ValueError, match="NOPE"):
            load(["BTC", "NOPE"], LO, HI, source=tmp_path / "out")
    with pytest.raises(ValueError, match="not an export folder"):
        data.load_bbo("BTC", LO, HI, source=tmp_path / "missing")
