import json

from sqlalchemy import func, select

from research.marketdata.schema import Asset, Bbo, Trade
from research.marketdata.writer import BatchWriter


def _make_asset(session) -> int:
    asset = Asset(
        name="BTC",
        asset_type="perpetual",
        asset_index=0,
        sz_decimals=5,
        first_seen_at=0,
    )
    session.add(asset)
    session.commit()
    return asset.id


def _trade_row(coin_id, tid=1):
    return {
        "coin_id": coin_id,
        "connection_id": None,
        "tid": tid,
        "server_time": 1_000,
        "local_recv_time": 1_001,
        "side": "B",
        "px": 7_374_800_000_000,
        "sz": 40_000,
        "hash": "0x46",
        "buyer": "0xaca2",
        "seller": "0xedbb",
        "mid_at_recv": None,
        "best_bid_at_recv": None,
        "best_ask_at_recv": None,
    }


def test_trade_dedupe(md_session, md_session_factory):
    coin_id = _make_asset(md_session)
    writer = BatchWriter(md_session_factory, max_batch_age_s=0.05)
    writer.start()
    writer.submit(Trade.__table__, _trade_row(coin_id))
    writer.submit(Trade.__table__, _trade_row(coin_id))
    writer.stop(timeout_s=30)

    with md_session_factory() as fresh:
        count = fresh.scalar(select(func.count()).select_from(Trade))
    assert count == 1


def test_trade_dedupe_across_flushes(md_session, md_session_factory):
    coin_id = _make_asset(md_session)
    writer = BatchWriter(md_session_factory, max_batch_rows=1, max_batch_age_s=0.05)
    writer.start()
    writer.submit(Trade.__table__, _trade_row(coin_id))
    writer.submit(Trade.__table__, _trade_row(coin_id))
    writer.stop(timeout_s=30)

    with md_session_factory() as fresh:
        count = fresh.scalar(select(func.count()).select_from(Trade))
    assert count == 1


def test_bbo_rows_written(md_session, md_session_factory):
    coin_id = _make_asset(md_session)
    writer = BatchWriter(md_session_factory, max_batch_age_s=0.05)
    writer.start()
    for i in range(3):
        writer.submit(
            Bbo.__table__,
            {
                "coin_id": coin_id,
                "connection_id": None,
                "server_time": 2_000 + i,
                "local_recv_time": 2_001 + i,
                "bid_px": 7_374_800_000_000,
                "bid_sz": 1_185_114_000,
                "bid_n": 39,
                "ask_px": None,
                "ask_sz": None,
                "ask_n": None,
            },
        )
    writer.stop(timeout_s=30)

    with md_session_factory() as fresh:
        rows = fresh.execute(select(Bbo).order_by(Bbo.server_time)).scalars().all()
        assert [r.server_time for r in rows] == [2_000, 2_001, 2_002]
        assert rows[0].coin_id == coin_id
        assert rows[0].bid_px == 7_374_800_000_000
        assert rows[0].ask_px is None


def test_fk_violation_quarantined(md_session, md_session_factory, tmp_path):
    coin_id = _make_asset(md_session)
    quarantine = tmp_path / "quarantine.jsonl"
    writer = BatchWriter(
        md_session_factory, max_batch_age_s=0.05, quarantine_path=quarantine
    )
    writer.start()
    writer.submit(Trade.__table__, _trade_row(coin_id, tid=1))
    writer.submit(Trade.__table__, _trade_row(coin_id + 100_000, tid=2))  # no such coin
    writer.submit(Trade.__table__, _trade_row(coin_id, tid=3))
    writer.stop(timeout_s=30)

    with md_session_factory() as fresh:
        tids = sorted(fresh.scalars(select(Trade.tid)).all())
    assert tids == [1, 3]
    lines = quarantine.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["row"]["tid"] == 2
    stats = writer.stats()
    assert stats["quarantined"] == 1
    assert stats["written"] == {"trades": 2}


def test_reload_jsonl_reinserts_and_dedupes_trades(md_session, md_session_factory, tmp_path):
    from research.marketdata.writer import reload_jsonl

    coin_id = _make_asset(md_session)
    writer = BatchWriter(md_session_factory, max_batch_age_s=0.05)
    writer.start()
    writer.submit(Trade.__table__, _trade_row(coin_id, tid=1))  # already in the DB
    writer.stop(timeout_s=30)

    bbo_row = {
        "coin_id": coin_id, "connection_id": None, "server_time": 3_000, "local_recv_time": 3_001,
        "bid_px": 1, "bid_sz": 2, "bid_n": 3, "ask_px": None, "ask_sz": None, "ask_n": None,
    }
    path = tmp_path / "unwritten.jsonl"
    path.write_text(
        "\n".join([
            json.dumps({"table": "trades", "row": _trade_row(coin_id, tid=1)}),
            json.dumps({"table": "trades", "row": _trade_row(coin_id, tid=2)}),
            json.dumps({"table": "bbo", "row": bbo_row}),
            json.dumps({"table": "trades", "row": _trade_row(coin_id, tid=3), "error": "x"}),
            "",
        ]),
        encoding="utf-8",
    )

    assert reload_jsonl(path, md_session_factory) == 3  # tid 1 was already there
    with md_session_factory() as fresh:
        assert sorted(fresh.scalars(select(Trade.tid)).all()) == [1, 2, 3]
        assert fresh.scalar(select(func.count()).select_from(Bbo)) == 1

    trades_only = tmp_path / "trades_only.jsonl"
    trades_only.write_text(path.read_text(encoding="utf-8").replace(
        json.dumps({"table": "bbo", "row": bbo_row}) + "\n", ""), encoding="utf-8")
    assert reload_jsonl(trades_only, md_session_factory) == 0  # deduped by PK


def test_real_postgres_uses_the_fast_execute_values_path(md_session, md_session_factory, monkeypatch):
    import psycopg2.extras

    calls = []
    real = psycopg2.extras.execute_values

    def counting(cur, sql, values, **kw):
        calls.append((sql, len(values)))
        return real(cur, sql, values, **kw)

    monkeypatch.setattr(psycopg2.extras, "execute_values", counting)
    coin_id = _make_asset(md_session)
    writer = BatchWriter(md_session_factory, max_batch_age_s=0.05)
    writer.start()
    for tid in range(1, 51):
        writer.submit(Trade.__table__, _trade_row(coin_id, tid))
    writer.submit(Trade.__table__, _trade_row(coin_id, 7))          # duplicate: ON CONFLICT DO NOTHING
    writer.stop(timeout_s=30)
    assert calls and all("ON CONFLICT DO NOTHING" in sql for sql, _ in calls)
    with md_session_factory() as fresh:
        assert fresh.scalar(select(func.count()).select_from(Trade)) == 50
        row = fresh.scalar(select(Trade).where(Trade.tid == 3))
        assert (row.side, row.px, row.hash, row.mid_at_recv) == ("B", 7_374_800_000_000, "0x46", None)


def test_fast_path_connection_errors_stay_transient():
    import psycopg2
    from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

    from research.marketdata.writer import _is_transient
    lost = DBAPIError.instance("INSERT", None, psycopg2.OperationalError("server closed"), psycopg2.Error)
    dup = DBAPIError.instance("INSERT", None, psycopg2.IntegrityError("fk"), psycopg2.Error)
    assert isinstance(lost, OperationalError) and _is_transient(lost)
    assert isinstance(dup, IntegrityError) and not _is_transient(dup)


def test_disconnects_reported_as_plain_database_errors_are_retried():
    import psycopg2
    from sqlalchemy import create_engine
    from sqlalchemy.exc import DBAPIError

    from research.marketdata.writer import _is_transient
    dialect = create_engine("postgresql+psycopg2://u:p@localhost/x").dialect   # no connection made
    eof = psycopg2.DatabaseError("SSL SYSCALL error: EOF detected")
    assert dialect.is_disconnect(eof, None, None)
    wrapped = DBAPIError.instance("INSERT", None, eof, psycopg2.Error, connection_invalidated=True)
    assert _is_transient(wrapped)
