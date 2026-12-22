"""Run export to Parquet/CSV: values, snapshot flags, coverage, coins, snapshots of a run still collecting, zip."""
import csv
import time
import zipfile
from datetime import UTC
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sqlalchemy import select, text

from research.marketdata import export
from research.marketdata.export import export_range, export_run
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
from research.marketdata.selection import SelectionRow, write_selection
from research.marketdata.stablecoins import StableMap

PX = 10**8
T0 = 1_794_480_000_000


def patched(export_fn, *args, now_ms=None, chunk_rows=None, log_dir=None, **options):
    """``export_fn`` with export.py's clock, chunk size or log folder replaced."""
    names = {"now_ms": now_ms and (lambda: now_ms), "CHUNK_ROWS": chunk_rows, "LOG_DIR": log_dir}
    with patch.multiple(export, **{name: value for name, value in names.items() if value is not None}):
        return export_fn(*args, **options)


def _seed(s, *, ended=True):
    w = Asset(name="W", asset_type="perpetual", asset_index=200, sz_decimals=1, first_seen_at=0)
    nvda = Asset(name="xyz:NVDA", asset_type="hip3", asset_index=110_000, sz_decimals=3, first_seen_at=0)
    other = Asset(name="BTC", asset_type="perpetual", asset_index=0, sz_decimals=5, first_seen_at=0)
    s.add_all([w, nvda, other])
    s.flush()
    run = Run(kind="collector", init_time=T0, ended_time=T0 + 600_000 if ended else None,
              end_reason="shutdown" if ended else None, notes="by_volume=2 universe=native,hip3 volumes=selection_x.csv coins=W")
    old = Run(kind="collector", init_time=T0 - 10**6, ended_time=T0 - 1)
    s.add_all([run, old])
    s.flush()
    c1 = Connection(run_id=run.id, init_time=T0, ended_time=T0 + 200_000)
    c2 = Connection(run_id=run.id, init_time=T0 + 260_000, ended_time=T0 + 600_000)
    c_old = Connection(run_id=old.id, init_time=T0 - 10**6, ended_time=T0 - 1)
    s.add_all([c1, c2, c_old])
    s.flush()
    for conn, start in ((c1, T0), (c2, T0 + 260_000)):
        for coin in (w, nvda):
            for ch in ("bbo", "trades"):
                s.add(ConnectionSubscription(connection_id=conn.id, coin_id=coin.id, channel=ch,
                                             subscribed_at=start))
    s.add_all([
        Bbo(coin_id=w.id, connection_id=c1.id, server_time=T0 + 10, local_recv_time=T0 + 11,
            bid_px=207 * PX // 10_000, bid_sz=128_906_690_000_000, bid_n=12, ask_px=208 * PX // 10_000,
            ask_sz=5 * PX, ask_n=1),
        Bbo(coin_id=w.id, connection_id=c1.id, server_time=T0 + 20, local_recv_time=T0 + 21,
            bid_px=None, bid_sz=None, bid_n=None, ask_px=208 * PX // 10_000, ask_sz=5 * PX, ask_n=1),
        Bbo(coin_id=w.id, connection_id=c2.id, server_time=T0 + 270_000, local_recv_time=T0 + 270_001,
            bid_px=206 * PX // 10_000, bid_sz=PX, bid_n=1, ask_px=207 * PX // 10_000, ask_sz=PX, ask_n=1),
        Bbo(coin_id=nvda.id, connection_id=c1.id, server_time=T0 + 15, local_recv_time=T0 + 16,
            bid_px=160 * PX, bid_sz=PX, bid_n=1, ask_px=161 * PX, ask_sz=PX, ask_n=1),
        Bbo(coin_id=other.id, connection_id=c_old.id, server_time=T0 - 50, local_recv_time=T0 - 50,
            bid_px=PX, bid_sz=PX, bid_n=1, ask_px=PX, ask_sz=PX, ask_n=1),       # other run: excluded
        Trade(coin_id=w.id, connection_id=c_old.id, tid=1, server_time=T0 - 60, local_recv_time=T0 - 59,
              side="B", px=PX, sz=PX),                                            # other run: excluded
        Trade(coin_id=w.id, connection_id=c1.id, tid=7, server_time=T0 + 30, local_recv_time=T0 + 31,
              side="A", px=207 * PX // 10_000, sz=15 * PX // 10, hash="0xh", buyer="0xb", seller="0xs",
              mid_at_recv=2075 * PX // 100_000, best_bid_at_recv=207 * PX // 10_000,
              best_ask_at_recv=208 * PX // 10_000),
        Trade(coin_id=w.id, connection_id=c1.id, tid=6, server_time=T0 - 5, local_recv_time=T0 + 1,
              side="B", px=207 * PX // 10_000, sz=PX),                              # replay: no *_at_recv
    ])
    s.commit()
    return run.id


def test_export_writes_exact_values_flags_coverage_and_coins(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session)
    logs = tmp_path / "logs"
    logs.mkdir()
    write_selection(logs / "selection_x.csv", [SelectionRow("xyz:NVDA", "hip3", 1_264_874_007.0, "t"),
                                               SelectionRow("W", "native", 86_616.0, "t")])
    summary = patched(export_run, md_session_factory, run_id, tmp_path / "out", log_dir=logs,
                         stablecoins=StableMap({"": "USDC"}, {}), chunk_rows=2, make_zip=True)
    assert (summary.coins, summary.bbo_rows, summary.trade_rows) == (2, 4, 2)

    bbo = pq.read_table(tmp_path / "out" / "bbo.parquet").to_pylist()
    assert [(r["coin"], r["server_time"]) for r in bbo] == [
        ("W", T0 + 10), ("W", T0 + 20), ("W", T0 + 270_000), ("xyz:NVDA", T0 + 15)]
    assert bbo[0]["bid_sz"] == 1289066.9 and bbo[0]["bid_px"] == 0.0207 and bbo[0]["bid_n"] == 12
    assert bbo[1]["bid_px"] is None and bbo[1]["bid_n"] is None                # empty side stays empty
    assert [r["is_snapshot"] for r in bbo] == [True, False, True, True]        # first per (connection, coin)

    trades = pq.read_table(tmp_path / "out" / "trades.parquet").to_pylist()
    assert [r["tid"] for r in trades] == [6, 7]
    assert trades[1]["sz"] == 1.5 and trades[1]["mid_at_recv"] == 0.02075 and trades[1]["side"] == "A"
    assert trades[0]["best_bid_at_recv"] is None

    with open(tmp_path / "out" / "coverage.csv", encoding="utf-8") as f:
        cov = list(csv.DictReader(f))
    assert len(cov) == 8 and {r["coin"] for r in cov} == {"W", "xyz:NVDA"}
    assert {(int(r["start_ms"]), int(r["end_ms"])) for r in cov} == {(T0, T0 + 200_000),
                                                                      (T0 + 260_000, T0 + 600_000)}
    with open(tmp_path / "out" / "coins.csv", encoding="utf-8") as f:
        coins = {r["coin"]: r for r in csv.DictReader(f)}
    assert coins["W"]["bbo_rows"] == "3" and coins["W"]["trade_rows"] == "2" and coins["W"]["gaps"] == "1"
    assert coins["W"]["covered_minutes"] == "9.0" and coins["W"]["stablecoin"] == "USDC"
    assert coins["W"]["day_volume_usd_at_selection"] == "86616" and coins["W"]["type"] == "native"
    assert coins["xyz:NVDA"]["type"] == "hip3" and coins["xyz:NVDA"]["stablecoin"] == ""   # dex not in the map
    assert coins["xyz:NVDA"]["day_volume_usd_at_selection"] == "1264874007"
    readme = (tmp_path / "out" / "README.md").read_text(encoding="utf-8")
    assert summary.run_ids == [run_id]
    assert f"run {run_id}" in readme
    assert "4 best-bid/offer rows, 2 trades, 0 asset-context rows, 0 funding rates, 1 reconnect" in " ".join(
        readme.split())
    assert sorted(n for n in zipfile.ZipFile(summary.zip_path).namelist() if not n.endswith("/")) == sorted(
        f"out/{n}" for n in ("README.md", "asset_ctx.parquet", "bbo.parquet", "coins.csv", "coverage.csv",
                             "funding.parquet", "trades.parquet"))


def _add_ctx_and_funding(s, run_id):
    """On top of ``_seed``: W's ctx on both connections (the first row of each is its starting state) and funding
    settled before the run, inside it (twice, one in the gap between connections) and exactly at its end."""
    w = s.scalar(select(Asset.id).where(Asset.name == "W"))
    c1, c2 = s.scalars(select(Connection.id).where(Connection.run_id == run_id).order_by(Connection.init_time)).all()

    def ctx(conn, recv, oracle, mid=None):
        return AssetCtx(coin_id=w, connection_id=conn, local_recv_time=recv, oracle_px=round(oracle * PX),
                        mark_px=round(60485.5 * PX), mid_px=mid, impact_bid_px=None, impact_ask_px=None,
                        premium=-638_189_500, funding=12_500_000, open_interest=25 * PX // 10)

    s.add_all([ctx(c1, T0 + 100, 60483.6, 60484 * PX), ctx(c1, T0 + 200, 60490.0), ctx(c2, T0 + 270_500, 60500.5),
               FundingRate(coin_id=w, server_time=T0 - 1, funding_rate=1, premium=1),
               FundingRate(coin_id=w, server_time=T0 + 230_000, funding_rate=12_500_000, premium=-638_189_500),
               FundingRate(coin_id=w, server_time=T0 + 599_999, funding_rate=-3_147_600, premium=2),
               FundingRate(coin_id=w, server_time=T0 + 600_000, funding_rate=3, premium=3)])
    s.commit()


def test_export_writes_asset_ctx_and_funding(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session)
    _add_ctx_and_funding(md_session, run_id)
    summary = patched(export_run, md_session_factory, run_id, tmp_path / "out", chunk_rows=2, make_zip=True)
    assert (summary.ctx_rows, summary.funding_rows) == (3, 2)

    ctx = pq.read_table(tmp_path / "out" / "asset_ctx.parquet")
    assert ctx.column_names == ["coin", "local_recv_time", "connection_id", "oracle_px", "mark_px", "mid_px",
                                "impact_bid_px", "impact_ask_px", "premium", "funding", "open_interest",
                                "is_snapshot"]
    rows = ctx.to_pylist()
    assert [(r["coin"], r["local_recv_time"], r["is_snapshot"]) for r in rows] == [
        ("W", T0 + 100, True), ("W", T0 + 200, False), ("W", T0 + 270_500, True)]
    assert rows[0]["oracle_px"] == 60483.6 and rows[0]["premium"] == -0.0006381895 and rows[0]["funding"] == 1.25e-05
    assert rows[0]["mid_px"] == 60484.0 and rows[1]["mid_px"] is None and rows[0]["open_interest"] == 2.5

    funding = pq.read_table(tmp_path / "out" / "funding.parquet")
    assert funding.column_names == ["coin", "server_time", "funding_rate", "premium"]      # no flag column
    assert [(r["server_time"], r["funding_rate"]) for r in funding.to_pylist()] == [
        (T0 + 230_000, 1.25e-05), (T0 + 599_999, -3.1476e-06)]           # the run's span, [init, end)

    with open(tmp_path / "out" / "coins.csv", encoding="utf-8") as f:
        coins = {r["coin"]: r for r in csv.DictReader(f)}
    assert (coins["W"]["ctx_rows"], coins["W"]["funding_rows"], coins["xyz:NVDA"]["ctx_rows"]) == ("3", "2", "0")
    assert coins["W"]["bbo_rows"] == "3"
    readme = (tmp_path / "out" / "README.md").read_text(encoding="utf-8")
    assert "`asset_ctx.parquet`" in readme and "`funding.parquet`" in readme and "3 asset-context rows" in readme
    assert "has no exchange time" in readme
    zipped = {n.split("/")[-1] for n in zipfile.ZipFile(summary.zip_path).namelist()}
    assert {"asset_ctx.parquet", "funding.parquet"} <= zipped


def test_export_without_ctx_or_funding_still_writes_both_files(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session)
    summary = export_run(md_session_factory, run_id, tmp_path / "out")
    assert (summary.ctx_rows, summary.funding_rows) == (0, 0)
    assert pq.read_table(tmp_path / "out" / "asset_ctx.parquet").num_rows == 0
    assert pq.read_table(tmp_path / "out" / "funding.parquet").num_rows == 0


def test_a_snapshot_cuts_ctx_on_receive_time_and_a_range_filters_it_and_funding(md_session, md_session_factory,
                                                                               tmp_path):
    run_id = _seed(md_session, ended=False)
    _add_ctx_and_funding(md_session, run_id)
    cutoff = T0 + 600_000 - 60_000
    w = md_session.scalar(select(Asset.id).where(Asset.name == "W"))
    c2 = md_session.scalar(select(Connection.id).where(Connection.run_id == run_id, Connection.init_time > T0))
    md_session.add(AssetCtx(coin_id=w, connection_id=c2, local_recv_time=cutoff, oracle_px=PX, mark_px=PX,
                            funding=0, open_interest=0))                                    # at the cutoff: excluded
    md_session.commit()
    snap = patched(export_run, md_session_factory, run_id, tmp_path / "s", now_ms=T0 + 660_000)
    assert snap.cutoff_ms == cutoff and snap.ctx_rows == 3 and snap.funding_rows == 1

    part = patched(export_range, md_session_factory, T0 + 150, T0 + 270_501, tmp_path / "p",
                        now_ms=T0 + 660_000)
    assert [r["local_recv_time"] for r in pq.read_table(tmp_path / "p" / "asset_ctx.parquet").to_pylist()] == [
        T0 + 200, T0 + 270_500]
    assert part.funding_rows == 1 and part.ctx_rows == 2


def test_export_writes_replay_column(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session)
    patched(export_run, md_session_factory, run_id, tmp_path / "out", chunk_rows=1)
    table = pq.read_table(tmp_path / "out" / "trades.parquet")
    assert table.schema.field("replay").type == pa.bool_() and table.column_names[-1] == "replay"
    assert [(r["tid"], r["replay"]) for r in table.to_pylist()] == [(6, True), (7, False)]
    assert "`replay`" in (tmp_path / "out" / "README.md").read_text(encoding="utf-8")


def test_chunk_size_does_not_change_the_output(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session)
    patched(export_run, md_session_factory, run_id, tmp_path / "a", chunk_rows=1)
    patched(export_run, md_session_factory, run_id, tmp_path / "b", chunk_rows=10_000)
    for name in ("bbo.parquet", "trades.parquet"):
        assert pq.read_table(tmp_path / "a" / name).equals(pq.read_table(tmp_path / "b" / name))


def test_coin_filter_and_unknown_coins(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session)
    summary = export_run(md_session_factory, run_id, tmp_path / "w", coins=["W"])
    assert summary.coins == 1 and summary.bbo_rows == 3
    assert {r["coin"] for r in pq.read_table(tmp_path / "w" / "bbo.parquet").to_pylist()} == {"W"}
    with pytest.raises(ValueError, match="BTC"):
        export_run(md_session_factory, run_id, tmp_path / "x", coins=["BTC"])


def test_a_run_still_collecting_exports_a_snapshot_up_to_its_cutoff(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session, ended=False)                     # its last stored row (T0 + 600 s) is 1 min old
    w_id = md_session.scalar(select(Asset.id).where(Asset.name == "W"))
    c2 = md_session.scalar(select(Connection.id).where(Connection.run_id == run_id, Connection.init_time > T0))
    md_session.add(Bbo(coin_id=w_id, connection_id=c2, server_time=T0 + 590_000, local_recv_time=T0 + 590_001,
                       bid_px=PX, bid_sz=PX, bid_n=1, ask_px=PX, ask_sz=PX, ask_n=1))   # after the cutoff
    md_session.commit()
    summary = patched(export_run, md_session_factory, run_id, tmp_path / "o", now_ms=T0 + 660_000)
    cutoff = T0 + 600_000 - 60_000
    assert summary.cutoff_ms == cutoff and (summary.bbo_rows, summary.trade_rows) == (4, 2)
    assert max(r["server_time"] for r in pq.read_table(tmp_path / "o" / "bbo.parquet").to_pylist()) < cutoff
    with open(tmp_path / "o" / "coverage.csv", encoding="utf-8") as f:
        assert {int(r["end_ms"]) for r in csv.DictReader(f)} == {T0 + 200_000, cutoff}
    readme = (tmp_path / "o" / "README.md").read_text(encoding="utf-8")
    assert f"snapshot: run {run_id} was still collecting" in readme
    assert "UTC (0.15 h)" in readme                    # 540 s: the run ends at the cutoff, not at 600 s

    # A range that ends before the cutoff is complete already: not a snapshot.
    early = patched(export_range, md_session_factory, T0, T0 + 100_000, tmp_path / "e", now_ms=T0 + 660_000)
    assert early.cutoff_ms is None and early.run_ids == [run_id]
    assert "This export is a snapshot" not in (tmp_path / "e" / "README.md").read_text(encoding="utf-8")


def test_a_run_too_young_to_have_complete_rows_is_refused(md_session, md_session_factory, tmp_path):
    _seed(md_session)
    young = Run(kind="collector", init_time=T0 + 700_000)
    md_session.add(young)
    md_session.flush()
    conn = Connection(run_id=young.id, init_time=T0 + 700_000)
    md_session.add(conn)
    md_session.flush()
    w_id = md_session.scalar(select(Asset.id).where(Asset.name == "W"))
    md_session.add_all([
        ConnectionSubscription(connection_id=conn.id, coin_id=w_id, channel="bbo", subscribed_at=T0 + 700_000),
        Bbo(coin_id=w_id, connection_id=conn.id, server_time=T0 + 710_000, local_recv_time=T0 + 710_001,
            bid_px=PX, bid_sz=PX, bid_n=1, ask_px=PX, ask_sz=PX, ask_n=1)])
    md_session.commit()
    with pytest.raises(ValueError, match=f"run {young.id} is still collecting .* before the run starts"):
        patched(export_run, md_session_factory, young.id, tmp_path / "o", now_ms=T0 + 720_000)
    assert not (tmp_path / "o").exists()


def test_refuses_a_missing_run(md_session, md_session_factory, tmp_path):
    _seed(md_session)
    with pytest.raises(ValueError, match="does not exist"):
        export_run(md_session_factory, 999_999, tmp_path / "o")


def test_a_failed_export_leaves_no_partial_files(md_session, md_session_factory, tmp_path, monkeypatch):
    import research.marketdata.export as ex
    run_id = _seed(md_session)

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(ex, "_selection_volumes", boom)            # fails after both parquet files
    with pytest.raises(RuntimeError, match="disk full"):
        export_run(md_session_factory, run_id, tmp_path / "out")
    assert list((tmp_path / "out").iterdir()) == []


# -- time ranges across runs -------------------------------------------------------------------------

START = T0 + 100_000
END = T0 + 1_300_000
RUN_C_AT = T0 + 5_000_000


def _utc_text(ms):
    from research.marketdata.export import _utc
    return _utc(ms)


def _seed_campaign(s):
    """Run A [T0, T0+600k], a gap, run B [T0+1000k, T0+1600k], and run C far outside the range.
    Returns (run A id, run B id, run C id). The range under test is [START, END)."""
    w = Asset(name="W", asset_type="perpetual", asset_index=200, sz_decimals=1, first_seen_at=0)
    nvda = Asset(name="xyz:NVDA", asset_type="hip3", asset_index=110_000, sz_decimals=3, first_seen_at=0)
    btc = Asset(name="BTC", asset_type="perpetual", asset_index=0, sz_decimals=5, first_seen_at=0)
    s.add_all([w, nvda, btc])
    s.flush()
    ra = Run(kind="collector", init_time=T0, ended_time=T0 + 600_000, end_reason="shutdown", notes="A")
    rb = Run(kind="collector", init_time=T0 + 1_000_000, ended_time=T0 + 1_600_000, end_reason="shutdown",
             notes="B")
    rc = Run(kind="collector", init_time=RUN_C_AT, ended_time=RUN_C_AT + 100_000, end_reason="shutdown")
    s.add_all([ra, rb, rc])
    s.flush()
    ca = Connection(run_id=ra.id, init_time=T0, ended_time=T0 + 600_000)
    cb = Connection(run_id=rb.id, init_time=T0 + 1_000_000, ended_time=T0 + 1_600_000)
    cc = Connection(run_id=rc.id, init_time=RUN_C_AT, ended_time=RUN_C_AT + 100_000)
    s.add_all([ca, cb, cc])
    s.flush()
    for conn, coins in ((ca, (w, nvda)), (cb, (w,)), (cc, (w, btc))):
        for coin in coins:
            for ch in ("bbo", "trades"):
                s.add(ConnectionSubscription(connection_id=conn.id, coin_id=coin.id, channel=ch,
                                             subscribed_at=conn.init_time))

    def bbo(coin, conn, t):
        return Bbo(coin_id=coin.id, connection_id=conn.id, server_time=t, local_recv_time=t + 1,
                   bid_px=PX, bid_sz=PX, bid_n=1, ask_px=2 * PX, ask_sz=PX, ask_n=1)

    def trade(coin, conn, tid, t):
        return Trade(coin_id=coin.id, connection_id=conn.id, tid=tid, server_time=t, local_recv_time=t + 1,
                     side="B", px=PX, sz=PX)

    s.add_all([
        bbo(w, ca, T0 + 50),                      # before START: excluded (it is A's real snapshot row)
        bbo(w, ca, START),                        # inclusive start
        bbo(w, ca, T0 + 300_000),
        bbo(nvda, ca, T0 + 400_000),
        bbo(w, cb, T0 + 1_000_010),               # first row of B's connection: a snapshot
        bbo(w, cb, END - 1),
        bbo(w, cb, END),                          # exclusive end: excluded
        bbo(w, cc, RUN_C_AT + 5), bbo(btc, cc, RUN_C_AT + 6),
        trade(w, ca, 1, T0 + 250_000),
        trade(w, ca, 4, START - 1),               # excluded
        trade(w, ca, 5, START),
        trade(w, cb, 2, T0 + 1_100_000),
        trade(w, cb, 3, END),                     # excluded
        trade(w, cc, 9, RUN_C_AT + 7),
    ])
    s.commit()
    return ra.id, rb.id, rc.id


def test_range_takes_rows_from_both_runs_clipped_to_the_range(md_session, md_session_factory, tmp_path):
    ra, rb, rc = _seed_campaign(md_session)
    summary = patched(export_range, md_session_factory, START, END, tmp_path / "r", chunk_rows=2,
                           stablecoins=StableMap({"": "USDC", "xyz": "USDC"}, {}))
    assert summary.run_ids == [ra, rb] and (summary.coins, summary.bbo_rows, summary.trade_rows) == (2, 5, 3)

    bbo = pq.read_table(tmp_path / "r" / "bbo.parquet").to_pylist()
    assert [(r["coin"], r["server_time"], r["is_snapshot"]) for r in bbo] == [
        ("W", START, False), ("W", T0 + 300_000, False), ("W", T0 + 1_000_010, True), ("W", END - 1, False),
        ("xyz:NVDA", T0 + 400_000, True)]       # A's snapshot row is before START: flags stay true to the data
    trades = pq.read_table(tmp_path / "r" / "trades.parquet").to_pylist()
    assert sorted(r["tid"] for r in trades) == [1, 2, 5]

    with open(tmp_path / "r" / "coverage.csv", encoding="utf-8") as f:
        cov = list(csv.DictReader(f))
    assert {(r["coin"], int(r["start_ms"]), int(r["end_ms"])) for r in cov} == {
        ("W", START, T0 + 600_000), ("W", T0 + 1_000_000, END), ("xyz:NVDA", START, T0 + 600_000)}
    with open(tmp_path / "r" / "coins.csv", encoding="utf-8") as f:
        coins = {r["coin"]: r for r in csv.DictReader(f)}
    assert set(coins) == {"W", "xyz:NVDA"}                      # BTC only lives in the run outside
    # W: one hole between the runs. NVDA (only in run A) stops at T0+600k, well before END: a trailing gap.
    assert coins["W"]["gaps"] == "1" and coins["xyz:NVDA"]["gaps"] == "1"
    assert coins["W"]["covered_minutes"] == str(round((500_000 + 300_000) / 60_000, 1))
    assert coins["W"]["bbo_rows"] == "4" and coins["W"]["trade_rows"] == "3"
    readme = (tmp_path / "r" / "README.md").read_text(encoding="utf-8")
    assert _utc_text(START) in readme and _utc_text(END) in readme
    assert f"runs {ra}, {rb}" in readme and f"run {rc}" not in readme
    assert "gap" in readme and "5 best-bid/offer rows, 3 trades, 0 asset-context rows" in " ".join(readme.split())


def test_range_inside_one_run_selects_only_that_run(md_session, md_session_factory, tmp_path):
    ra, rb, _ = _seed_campaign(md_session)
    a = export_range(md_session_factory, START, T0 + 500_000, tmp_path / "a")
    assert a.run_ids == [ra] and a.bbo_rows == 3


def test_range_coin_filter(md_session, md_session_factory, tmp_path):
    _seed_campaign(md_session)
    s = export_range(md_session_factory, START, END, tmp_path / "w", coins=["W"])
    assert s.coins == 1 and s.bbo_rows == 4
    with pytest.raises(ValueError, match="BTC"):
        export_range(md_session_factory, START, END, tmp_path / "x", coins=["BTC"])


def _volumes_in(out):
    with open(out / "coins.csv", encoding="utf-8") as f:
        return {r["coin"]: r["day_volume_usd_at_selection"] for r in csv.DictReader(f)}


def test_range_volumes_from_the_given_file_else_the_earliest_runs_own_copy(md_session, md_session_factory, tmp_path, caplog):
    ra, rb, _ = _seed_campaign(md_session)
    logs = tmp_path / "logs"
    logs.mkdir()
    write_selection(logs / "selection_1.csv", [SelectionRow("xyz:NVDA", "hip3", 1_000.0, "t"), SelectionRow("W", "native", 200.0, "t")])
    write_selection(logs / "selection_2.csv", [SelectionRow("W", "native", 999.0, "t")])
    write_selection(logs / "selection.csv", [SelectionRow("W", "native", 777.0, "t")])     # a later campaign reused the name

    def volumes(name, **options):
        patched(export_range, md_session_factory, START, END, tmp_path / name, log_dir=logs, **options)
        return _volumes_in(tmp_path / name)

    unknown = {"W": "", "xyz:NVDA": ""}
    md_session.get(Run, ra).notes = "selection_file=selection.csv coins=xyz:NVDA,W"
    md_session.get(Run, rb).notes = "by_volume=1 volumes=selection_2.csv coins=W"
    md_session.commit()
    assert volumes("no_copy") == unknown
    md_session.get(Run, ra).notes = "selection_file=selection.csv volumes=selection_1.csv coins=xyz:NVDA,W"
    md_session.commit()
    assert volumes("copy") == {"W": "200", "xyz:NVDA": "1000"}
    given = tmp_path / "given.csv"
    write_selection(given, [SelectionRow("W", "native", 5_000_000.0, "t"), SelectionRow("xyz:NVDA", "hip3", None, "t")])
    assert volumes("given", selection_file=given) == {"W": "5000000", "xyz:NVDA": ""}
    (logs / "selection_1.csv").write_text("not a selection", encoding="utf-8")
    assert volumes("unreadable") == unknown and "selection_1.csv" in caplog.text
    (logs / "selection_1.csv").unlink()                 # exported on a machine without the collector's logs
    assert volumes("gone") == unknown


def test_range_refusals(md_session, md_session_factory, tmp_path):
    ra, rb, _ = _seed_campaign(md_session)
    with pytest.raises(ValueError, match="after the start"):
        export_range(md_session_factory, END, START, tmp_path / "o")
    with pytest.raises(ValueError, match="after the start"):
        export_range(md_session_factory, START, START, tmp_path / "o")
    with pytest.raises(ValueError, match="no collected data"):             # between runs B and C
        export_range(md_session_factory, T0 + 2_000_000, T0 + 3_000_000, tmp_path / "o")
    assert not (tmp_path / "o").exists()                                  # nothing written on refusal

    latest = RUN_C_AT + 1_000_000                                   # after every other run
    active = Run(kind="collector", init_time=latest, ended_time=None)
    md_session.add(active)
    md_session.commit()
    # An active run with no connection in the range is not part of it: no snapshot, not listed as a source.
    past = patched(export_range, md_session_factory, START, latest + 500_000, tmp_path / "past",
                        now_ms=latest + 60_000)
    assert active.id not in past.run_ids and past.cutoff_ms is None


# -- the `export` command ------------------------------------------------------------------------------

def _iso(ms):
    from datetime import datetime
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S")


@pytest.fixture
def cli(md_session_factory, monkeypatch, tmp_path):
    """Run `export` against the test database (no network: the stablecoin lookup is stubbed)."""
    from unittest.mock import patch

    from research.cli import main
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MARKET_DATA_DATABASE_URL", "postgresql://u:p@localhost:5432/not_used")

    def run(*args):
        with patch("research.db.create_engine"), \
                patch("research.db.sessionmaker", return_value=md_session_factory), \
                patch("research.marketdata.export.default_client"), \
                patch("research.marketdata.export.load_stablecoins", return_value=StableMap({"": "USDC"}, {})):
            main(["export", *args])
    return run


def test_cli_range_export_with_default_folder_and_selection_file(md_session, cli, tmp_path, capsys):
    from research.marketdata.selection import SelectionRow, write_selection
    ra, rb, _ = _seed_campaign(md_session)
    sel = tmp_path / "sel.csv"
    write_selection(sel, [SelectionRow("W", "native", 42.0, "2026-11-12T10:00:00Z")])
    cli("--start", _iso(START), "--end", _iso(END) + "Z", "--selection-file", str(sel))
    folder = tmp_path / "export" / f"{_iso(START).replace('-', '').replace(':', '')[:13]}_" \
                                    f"{_iso(END).replace('-', '').replace(':', '')[:13]}"
    assert folder.is_dir() and (folder / "bbo.parquet").exists()
    with open(folder / "coins.csv", encoding="utf-8") as f:
        assert {r["coin"]: r["day_volume_usd_at_selection"] for r in csv.DictReader(f)}["W"] == "42"
    assert f"runs {ra}, {rb}: 2 coins" in capsys.readouterr().out


def test_export_run_uses_selection_file(md_session, cli, tmp_path):
    from research.marketdata.selection import SelectionRow, write_selection
    run_id = _seed(md_session)
    sel = tmp_path / "sel.csv"
    write_selection(sel, [SelectionRow("W", "native", 42.0, "2026-11-12T10:00:00Z")])
    cli("--run", str(run_id), "--out", str(tmp_path / "o"), "--selection-file", str(sel))
    with open(tmp_path / "o" / "coins.csv", encoding="utf-8") as f:
        assert {r["coin"]: r["day_volume_usd_at_selection"] for r in csv.DictReader(f)}["W"] == "42"


def test_cli_run_export_is_unchanged(md_session, cli, tmp_path, capsys):
    run_id = _seed(md_session)
    cli("--run", str(run_id), "--out", str(tmp_path / "o"))
    assert f"run {run_id}: 2 coins, 4 bbo rows, 2 trades" in capsys.readouterr().out
    assert (tmp_path / "o" / "README.md").exists()


@pytest.mark.parametrize("args, message", [
    (["--run", "1", "--start", "2026-11-12T10:00", "--end", "2026-11-12T11:00"], "not both"),
    (["--start", "2026-11-12T10:00"], "both --start and --end"),
    (["--end", "2026-11-12T10:00"], "both --start and --end"),
    ([], "--run N"),
    (["--start", "2026-11-12T11:00", "--end", "2026-11-12T10:00"], "must be after"),
])
def test_cli_export_argument_errors(cli, args, message):
    with pytest.raises(SystemExit, match=message):
        cli(*args)


def test_cli_exports_a_snapshot_of_an_active_run_in_range(md_session, cli, tmp_path, capsys):
    _seed_campaign(md_session)
    now = int(time.time() * 1000)
    active = Run(kind="collector", init_time=now - 600_000, ended_time=None)
    md_session.add(active)
    md_session.flush()
    conn = Connection(run_id=active.id, init_time=now - 600_000)
    md_session.add(conn)
    md_session.flush()
    w_id = md_session.scalar(select(Asset.id).where(Asset.name == "W"))
    md_session.add(ConnectionSubscription(connection_id=conn.id, coin_id=w_id, channel="bbo",
                                          subscribed_at=now - 600_000))
    md_session.add(Bbo(coin_id=w_id,
                       connection_id=conn.id, server_time=now - 60_000, local_recv_time=now - 59_000,
                       bid_px=PX, bid_sz=PX, bid_n=1, ask_px=PX, ask_sz=PX, ask_n=1))
    md_session.commit()
    cli("--start", _iso(START), "--end", _iso(now + 3_600_000), "--out", str(tmp_path / "o"))
    assert f"run {active.id} is still collecting: a snapshot" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="before the range starts"):          # the cutoff is ~2 min ago
        cli("--start", _iso(now - 60_000), "--end", _iso(now + 3_600_000), "--out", str(tmp_path / "p"))


# -- runs a crash left open ----------------------------------------------------------------------------

def _seed_with_crashed_middle_run(s):
    """Runs 1 (ok), 2 (crashed: run, connection and subscriptions never closed; last row at +1_200_050), 3 (ok)."""
    w = Asset(name="W", asset_type="perpetual", asset_index=200, sz_decimals=1, first_seen_at=0)
    s.add(w)
    s.flush()
    r1 = Run(kind="collector", init_time=T0, ended_time=T0 + 600_000, end_reason="shutdown")
    r2 = Run(kind="collector", init_time=T0 + 1_000_000, notes="crashed")
    r3 = Run(kind="collector", init_time=T0 + 2_000_000, ended_time=T0 + 2_600_000, end_reason="shutdown")
    s.add_all([r1, r2, r3])
    s.flush()
    c1 = Connection(run_id=r1.id, init_time=T0, ended_time=T0 + 600_000)
    c2 = Connection(run_id=r2.id, init_time=T0 + 1_000_000)
    c3 = Connection(run_id=r3.id, init_time=T0 + 2_000_000, ended_time=T0 + 2_600_000)
    s.add_all([c1, c2, c3])
    s.flush()
    for conn in (c1, c2, c3):
        s.add(ConnectionSubscription(connection_id=conn.id, coin_id=w.id, channel="bbo",
                                     subscribed_at=conn.init_time))
    for conn, t in ((c1, T0 + 10), (c2, T0 + 1_100_000), (c3, T0 + 2_100_000)):
        s.add(Bbo(coin_id=w.id, connection_id=conn.id, server_time=t, local_recv_time=t + 1,
                  bid_px=PX, bid_sz=PX, bid_n=1, ask_px=PX, ask_sz=PX, ask_n=1))
    s.add(Trade(coin_id=w.id, connection_id=c2.id, tid=1, server_time=T0 + 1_200_000,
                local_recv_time=T0 + 1_200_050, side="B", px=PX, sz=PX))
    s.commit()
    return r1.id, r2.id, r3.id


def test_range_across_a_crashed_run_ends_it_at_its_last_row_and_reports_the_gaps(md_session,
                                                                               md_session_factory, tmp_path):
    r1, r2, r3 = _seed_with_crashed_middle_run(md_session)
    summary = export_range(md_session_factory, T0, T0 + 3_000_000, tmp_path / "x")
    assert summary.run_ids == [r1, r2, r3] and summary.unclosed_run_ids == [r2]
    with open(tmp_path / "x" / "coverage.csv", encoding="utf-8") as f:
        cov = sorted((int(r["start_ms"]), int(r["end_ms"])) for r in csv.DictReader(f))
    assert cov == [(T0, T0 + 600_000), (T0 + 1_000_000, T0 + 1_200_050), (T0 + 2_000_000, T0 + 2_600_000)]
    with open(tmp_path / "x" / "coins.csv", encoding="utf-8") as f:
        (coin,) = list(csv.DictReader(f))
    # between run 1 and run 2's start, run 2's last row and run 3's start, plus the uncovered tail of the range
    assert coin["gaps"] == "3"
    readme = (tmp_path / "x" / "README.md").read_text(encoding="utf-8")
    assert f"Run {r2} was not closed" in readme and "derived from its last stored row" in readme
    assert "starting-book" in readme
    assert summary.bbo_rows == 3 and summary.trade_rows == 1


def test_run_export_of_a_crashed_run_and_the_cli_note(md_session, cli, tmp_path, capsys):
    _, r2, _ = _seed_with_crashed_middle_run(md_session)
    cli("--run", str(r2), "--out", str(tmp_path / "o"))
    assert f"run {r2} was not closed; end derived from its last stored row" in capsys.readouterr().out
    with open(tmp_path / "o" / "coverage.csv", encoding="utf-8") as f:
        (row,) = list(csv.DictReader(f))
    assert int(row["end_ms"]) == T0 + 1_200_050


def test_a_latest_run_is_a_snapshot_only_while_its_last_row_is_recent(md_session, md_session_factory, tmp_path):
    _, r2, r3 = _seed_with_crashed_middle_run(md_session)
    md_session.execute(Run.__table__.update().where(Run.id == r3).values(ended_time=None))
    md_session.commit()
    last_row = T0 + 2_600_000                  # the run's last connection ended here
    live = patched(export_range, md_session_factory, T0, T0 + 3_000_000, tmp_path / "a",
                        now_ms=last_row + 60_000)               # last row 1 min ago: really running
    assert live.cutoff_ms == last_row - 60_000 and live.unclosed_run_ids == [r2]
    ok = patched(export_range, md_session_factory, T0, T0 + 3_000_000, tmp_path / "b",
                      now_ms=last_row + 10 * 60_000)            # 10 min ago: crashed, export it
    assert ok.unclosed_run_ids == [r2, r3] and ok.cutoff_ms is None


def test_a_timeout_finding_an_unclosed_runs_last_row_is_a_clear_error(md_session, md_session_factory, tmp_path,
                                                                     monkeypatch):
    from sqlalchemy.exc import OperationalError

    import research.marketdata.coverage as cov
    _, r2, _ = _seed_with_crashed_middle_run(md_session)

    def timeout(*a, **k):
        raise OperationalError("SELECT", {}, Exception("canceling statement due to statement timeout"))
    monkeypatch.setattr(cov, "last_activity", timeout)
    with pytest.raises(ValueError, match=f"unclosed run.*{r2}.*start `collect` once"):
        export_run(md_session_factory, r2, tmp_path / "o")


def test_a_crashed_runs_coin_that_stored_nothing_exports_with_zero_gaps(md_session, md_session_factory, tmp_path):
    w = Asset(name="W", asset_type="perpetual", asset_index=200, sz_decimals=1, first_seen_at=0)
    run = Run(kind="collector", init_time=T0)                       # crashed: never closed
    md_session.add_all([w, run])
    md_session.flush()
    conn = Connection(run_id=run.id, init_time=T0)                  # never closed, nothing stored
    md_session.add(conn)
    md_session.flush()
    md_session.add(ConnectionSubscription(connection_id=conn.id, coin_id=w.id, channel="bbo", subscribed_at=T0))
    md_session.commit()
    patched(export_run, md_session_factory, run.id, tmp_path / "o", now_ms=T0 + 3_600_000)
    with open(tmp_path / "o" / "coins.csv", encoding="utf-8") as f:
        (coin,) = list(csv.DictReader(f))
    assert coin["coin"] == "W" and coin["gaps"] == "0" and coin["covered_minutes"] == "0.0"


def test_an_export_reads_one_moment_whatever_a_stalled_collector_writes_meanwhile(md_session, md_session_factory,
                                                                                  tmp_path):
    """A live run whose newest row is old counts as crashed, so no cutoff protects the export."""
    run_id = _seed(md_session, ended=False)
    w, conn = md_session.execute(select(Bbo.coin_id, Bbo.connection_id).order_by(Bbo.server_time.desc())).first()
    wrote = []

    def collector_catches_up(message):
        if message.startswith("bbo") and not wrote:              # bbo.parquet is read, trades.parquet is not yet
            wrote.append(message)
            with md_session_factory() as s:
                s.add(Trade(coin_id=w, connection_id=conn, tid=99, server_time=T0 + 590_000,
                            local_recv_time=T0 + 590_001, side="A", px=PX, sz=PX))
                s.commit()

    now = T0 + 600_000 + 10 * 60_000
    kwargs = dict(now_ms=now)
    during = patched(export_run, md_session_factory, run_id, tmp_path / "a", progress=collector_catches_up, **kwargs)
    assert wrote and during.cutoff_ms is None and during.unclosed_run_ids == [run_id]
    assert during.trade_rows == 2
    assert "had stored nothing for 5 minutes" in (tmp_path / "a" / "README.md").read_text(encoding="utf-8")
    assert patched(export_run, md_session_factory, run_id, tmp_path / "b", **kwargs).trade_rows == 3


def test_a_range_has_the_trades_in_it_that_a_later_connection_replayed(md_session, md_session_factory, tmp_path):
    _seed_campaign(md_session)
    w = md_session.scalar(select(Asset.id).where(Asset.name == "W"))
    later = md_session.scalar(select(Connection.id).where(Connection.init_time == RUN_C_AT))
    md_session.add(Trade(coin_id=w, connection_id=later, tid=77, server_time=END - 10, local_recv_time=RUN_C_AT + 1,
                         side="B", px=PX, sz=PX))
    md_session.commit()
    summary = export_range(md_session_factory, START, END, tmp_path / "o")
    rows = {r["tid"]: r["replay"] for r in pq.read_table(tmp_path / "o" / "trades.parquet").to_pylist()}
    assert set(rows) == {1, 2, 5, 77} and rows[77] is True and len(summary.run_ids) == 2


@pytest.mark.parametrize("then_another", [False, True])
def test_an_export_fails_when_timescaledb_compresses_late_rows_meanwhile(md_engine, md_session, md_session_factory, tmp_path,
                                                                         then_another):
    """The daily job rewrites a compressed day that got late rows. Done between snapshot and read, the export misses them."""
    run_id = _seed(md_session)
    md_session.commit()
    [w] = md_session.scalars(select(Asset.id).where(Asset.name == "W"))
    [conn] = md_session.scalars(select(Connection.id).where(Connection.run_id == run_id, Connection.init_time == T0))
    md_session.commit()

    def on_chunks(function: str) -> None:
        with md_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as other:
            other.execute(text(f"SELECT {function}(c, true) FROM show_chunks('trades') c"))

    def add_late_trade(tid: int) -> None:
        md_session.add(Trade(coin_id=w, connection_id=conn, tid=tid, server_time=T0 + 40, local_recv_time=T0 + 40, side="B",
                             px=PX, sz=PX))
        md_session.commit()

    try:
        on_chunks("compress_chunk")
        add_late_trade(1000)

        def recompress(line: str) -> None:
            if line.startswith("bbo"):
                on_chunks("compress_chunk")
            elif then_another and line.startswith("trades"):        # its day is partly compressed again at the end
                add_late_trade(1001)

        with pytest.raises(ValueError, match="run the same export again"):
            export_run(md_session_factory, run_id, tmp_path / "o", progress=recompress)
        assert not (tmp_path / "o" / "coins.csv").exists()                  # so nothing loads it as an export
        export_run(md_session_factory, run_id, tmp_path / "o")
        assert 1000 in set(pq.read_table(tmp_path / "o" / "trades.parquet")["tid"].to_pylist())
    finally:
        on_chunks("decompress_chunk")
