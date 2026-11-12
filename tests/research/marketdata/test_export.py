"""Run export to Parquet/CSV: values, snapshot flags, coverage, coins, refusal of active runs, zip."""
import csv
import zipfile

import pyarrow.parquet as pq
import pytest

from research.marketdata.export import export_run, selection_from_logs
from research.marketdata.schema import Asset, Bbo, Connection, ConnectionSubscription, Run, Trade

PX = 10**8
T0 = 1_794_480_000_000


def _seed(s, *, ended=True):
    w = Asset(name="W", asset_type="perpetual", asset_index=200, sz_decimals=1, first_seen_at=0)
    nvda = Asset(name="xyz:NVDA", asset_type="hip3", asset_index=110_000, sz_decimals=3, first_seen_at=0)
    other = Asset(name="BTC", asset_type="perpetual", asset_index=0, sz_decimals=5, first_seen_at=0)
    s.add_all([w, nvda, other])
    s.flush()
    run = Run(kind="collector", init_time=T0, ended_time=T0 + 600_000 if ended else None,
              end_reason="shutdown" if ended else None, notes="by_volume=2 universe=native,hip3")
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
    (logs / "collect_x.log").write_text(
        "2026 INFO x [MainThread] selected 2 perps by 24 h volume (universe=native,hip3):\n"
        "2026 INFO x [MainThread]   xyz:NVDA         hip3   $1,264,874,007\n"
        "2026 INFO x [MainThread]   W                native $86,616\n"
        f"2026 INFO x [MainThread] run {run_id} started: by_volume=2\n", encoding="utf-8")
    summary = export_run(md_session_factory, run_id, tmp_path / "out", log_dir=logs,
                         stablecoins={"": "USDC", "xyz": "USDC"}, chunk_rows=2, make_zip=True)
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
    assert coins["W"]["day_volume_usd_at_selection"] == "86616"
    assert coins["xyz:NVDA"]["type"] == "hip3"
    assert coins["xyz:NVDA"]["day_volume_usd_at_selection"] == "1264874007"
    readme = (tmp_path / "out" / "README.md").read_text(encoding="utf-8")
    assert f"run {run_id}" in readme and "4 best-bid/offer rows, 2 trades, 1 reconnect" in readme
    assert sorted(n for n in zipfile.ZipFile(summary.zip_path).namelist() if not n.endswith("/")) == sorted(
        f"out/{n}" for n in ("README.md", "bbo.parquet", "coins.csv", "coverage.csv", "trades.parquet"))


def test_chunk_size_does_not_change_the_output(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session)
    export_run(md_session_factory, run_id, tmp_path / "a", chunk_rows=1, log_dir=tmp_path)
    export_run(md_session_factory, run_id, tmp_path / "b", chunk_rows=10_000, log_dir=tmp_path)
    for name in ("bbo.parquet", "trades.parquet"):
        assert pq.read_table(tmp_path / "a" / name).equals(pq.read_table(tmp_path / "b" / name))


def test_coin_filter_and_unknown_coins(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session)
    summary = export_run(md_session_factory, run_id, tmp_path / "w", coins=["W"], log_dir=tmp_path)
    assert summary.coins == 1 and summary.bbo_rows == 3
    assert {r["coin"] for r in pq.read_table(tmp_path / "w" / "bbo.parquet").to_pylist()} == {"W"}
    with pytest.raises(ValueError, match="BTC"):
        export_run(md_session_factory, run_id, tmp_path / "x", coins=["BTC"], log_dir=tmp_path)


def test_refuses_an_active_or_missing_run(md_session, md_session_factory, tmp_path):
    run_id = _seed(md_session, ended=False)
    with pytest.raises(ValueError, match="still running"):
        export_run(md_session_factory, run_id, tmp_path / "o", log_dir=tmp_path)
    with pytest.raises(ValueError, match="does not exist"):
        export_run(md_session_factory, 999_999, tmp_path / "o", log_dir=tmp_path)


def test_selection_from_logs_takes_the_block_right_before_the_run(tmp_path):
    (tmp_path / "collect_1.log").write_text(
        "a [MainThread] selected 1 perps by 24 h volume (universe=native):\n"
        "a [MainThread]   OLD              native $5\n"
        "a [MainThread] run 3 started: x\n"
        "a [MainThread] selected 1 perps by 24 h volume (universe=native):\n"
        "a [MainThread]   NEW              native $1,000\n"
        "a [MainThread] run 4 started: y\n", encoding="utf-8")
    assert selection_from_logs(4, tmp_path) == {"NEW": 1000.0}
    assert selection_from_logs(3, tmp_path) == {"OLD": 5.0}
    assert selection_from_logs(5, tmp_path) == {}


def test_huge_sizes_beyond_2_pow_53_fixed_point_convert_exactly():
    from research.marketdata.export import _scaled
    # Seen live in run 17: a level size of 97,248,586 units = 9_724_858_600_000_000 at 1e-8 (> 2**53).
    values = [9_724_858_600_000_000, 2**63 - 1, 128_906_690_000_000, 1, None]
    out = _scaled(values, 10**8).to_pylist()
    assert out[0] == 97248586.0 and out[2] == 1289066.9 and out[3] == 1e-8 and out[4] is None
    assert out[1] == float(2**63 - 1) / 1e8


def test_a_failed_export_leaves_no_partial_files(md_session, md_session_factory, tmp_path, monkeypatch):
    import research.marketdata.export as ex
    run_id = _seed(md_session)

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(ex, "selection_from_logs", boom)            # fails after both parquet files
    with pytest.raises(RuntimeError, match="disk full"):
        export_run(md_session_factory, run_id, tmp_path / "out", log_dir=tmp_path)
    assert list((tmp_path / "out").iterdir()) == []
