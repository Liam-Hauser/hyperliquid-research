import json
import threading

import pytest
from _fakes import make_asset
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError

from research.marketdata import writer as writer_module
from research.marketdata.schema import Bbo, Trade
from research.marketdata.writer import BatchWriter, reload_jsonl


def _trade_row(coin_id, tid=1, /, **over):
    row = {"coin_id": coin_id, "connection_id": None, "tid": tid, "server_time": 1_000 + tid,
           "local_recv_time": 2_000 + tid, "side": "B", "px": 7_374_800_000_000, "sz": 40_000,
           "hash": "0x46", "buyer": "0xb", "seller": "0xs", "mid_at_recv": None,
           "best_bid_at_recv": None, "best_ask_at_recv": None}
    row.update(over)
    return row


def _trade_tids(factory):
    with factory() as s:
        return sorted(s.scalars(select(Trade.tid)).all())


def test_trade_dedupe(md_session, md_session_factory, patch_writer):
    coin_id = make_asset(md_session)
    patch_writer(MAX_BATCH_AGE_S=0.05)
    writer = BatchWriter(md_session_factory)
    writer.start()
    writer.submit(Trade.__table__, _trade_row(coin_id))
    writer.submit(Trade.__table__, _trade_row(coin_id))
    writer.stop(timeout_s=30)

    with md_session_factory() as fresh:
        count = fresh.scalar(select(func.count()).select_from(Trade))
    assert count == 1


def test_trade_dedupe_across_flushes(md_session, md_session_factory, patch_writer):
    coin_id = make_asset(md_session)
    patch_writer(MAX_BATCH_ROWS=1, MAX_BATCH_AGE_S=0.05)
    writer = BatchWriter(md_session_factory)
    writer.start()
    writer.submit(Trade.__table__, _trade_row(coin_id))
    writer.submit(Trade.__table__, _trade_row(coin_id))
    writer.stop(timeout_s=30)

    with md_session_factory() as fresh:
        count = fresh.scalar(select(func.count()).select_from(Trade))
    assert count == 1


def test_bbo_rows_written(md_session, md_session_factory, patch_writer):
    coin_id = make_asset(md_session)
    patch_writer(MAX_BATCH_AGE_S=0.05)
    writer = BatchWriter(md_session_factory)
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


def test_fk_violation_quarantined(md_session, md_session_factory, tmp_path, patch_writer):
    coin_id = make_asset(md_session)
    quarantine = tmp_path / "quarantine.jsonl"
    patch_writer(MAX_BATCH_AGE_S=0.05)
    writer = BatchWriter(md_session_factory, quarantine_path=quarantine)
    writer.start()
    writer.submit(Trade.__table__, _trade_row(coin_id, 1))
    writer.submit(Trade.__table__, _trade_row(coin_id + 100_000, 2))  # no such coin
    writer.submit(Trade.__table__, _trade_row(coin_id, 3))
    writer.stop(timeout_s=30)

    with md_session_factory() as fresh:
        tids = sorted(fresh.scalars(select(Trade.tid)).all())
    assert tids == [1, 3]
    lines = quarantine.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["row"]["tid"] == 2
    stats = writer.stats()
    assert stats.quarantined == 1
    assert stats.written == {"trades": 2}


def test_reload_jsonl_reinserts_and_dedupes_trades(md_session, md_session_factory, tmp_path, patch_writer):
    coin_id = make_asset(md_session)
    patch_writer(MAX_BATCH_AGE_S=0.05)
    writer = BatchWriter(md_session_factory)
    writer.start()
    writer.submit(Trade.__table__, _trade_row(coin_id, 1))  # already in the DB
    writer.stop(timeout_s=30)

    bbo_row = {
        "coin_id": coin_id, "connection_id": None, "server_time": 3_000, "local_recv_time": 3_001,
        "bid_px": 1, "bid_sz": 2, "bid_n": 3, "ask_px": None, "ask_sz": None, "ask_n": None,
    }
    path = tmp_path / "unwritten.jsonl"
    path.write_text(
        "\n".join([
            json.dumps({"table": "trades", "row": _trade_row(coin_id, 1)}),
            json.dumps({"table": "trades", "row": _trade_row(coin_id, 2)}),
            json.dumps({"table": "bbo", "row": bbo_row}),
            json.dumps({"table": "trades", "row": _trade_row(coin_id, 3), "error": "x"}),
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


def test_real_postgres_inserts_with_execute_values(md_session, md_session_factory, monkeypatch, patch_writer):
    calls = []
    real = writer_module.execute_values

    def counting(cur, sql, values, **kw):
        calls.append((sql, len(values)))
        return real(cur, sql, values, **kw)

    monkeypatch.setattr(writer_module, "execute_values", counting)
    coin_id = make_asset(md_session)
    patch_writer(MAX_BATCH_AGE_S=0.05)
    writer = BatchWriter(md_session_factory)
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


def test_wrapped_driver_errors_are_classified_like_sqlalchemys():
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


# -- poison rows, outages and spill files against the real database ------------------------


@pytest.mark.integration
@pytest.mark.slow  # ~3 s: bisection re-sends halves of the 5k batch to a hypertable
def test_fk_poison_row_in_5k_batch_only_it_quarantined(md_session, md_session_factory, tmp_path, patch_writer):
    """One FK-violating trade in the middle of a 5,000-row batch: the other 4,999 are written and
    only that row lands in the quarantine file."""
    coin_id = make_asset(md_session)
    q = tmp_path / "q.jsonl"
    patch_writer(MAX_BATCH_ROWS=5_000, MAX_BATCH_AGE_S=60)
    writer = BatchWriter(md_session_factory, quarantine_path=q)
    for tid in range(5_000):
        row = _trade_row(coin_id, tid, coin_id=coin_id + 100_000) if tid == 2_500 else _trade_row(coin_id, tid)
        writer.submit(Trade.__table__, row)
    writer.start()
    writer.stop(timeout_s=30)

    assert _trade_tids(md_session_factory) == [t for t in range(5_000) if t != 2_500]
    (line,) = q.read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["row"]["tid"] == 2_500
    assert writer.stats().quarantined == 1


@pytest.mark.parametrize("bad", [
    {"tid": 2**63},  # beyond BIGINT
    {"px": 2**63},
    {"server_time": -(2**63) - 1},
])
@pytest.mark.integration
def test_out_of_range_value_is_poison_not_transient(md_session, md_session_factory, tmp_path, bad, patch_writer):
    """A value outside the column's range raises a real DataError: quarantined, never retried."""
    coin_id = make_asset(md_session)
    q = tmp_path / "q.jsonl"
    patch_writer(MAX_BATCH_AGE_S=60, sleep=lambda _d: pytest.fail("a DataError must not be retried"))
    writer = BatchWriter(md_session_factory, quarantine_path=q)
    writer.submit(Trade.__table__, _trade_row(coin_id, 1))
    writer.submit(Trade.__table__, _trade_row(coin_id, 2, **bad))
    writer.submit(Trade.__table__, _trade_row(coin_id, 3))
    writer.start()
    writer.stop(timeout_s=30)

    assert _trade_tids(md_session_factory) == [1, 3]
    assert len(q.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.integration
def test_bbo_count_out_of_integer_range_is_poison(md_session, md_session_factory, tmp_path, patch_writer):
    """A bbo order count beyond INTEGER (bid_n = 2^31) is quarantined; the other bbo rows are written."""
    coin_id = make_asset(md_session)
    base = {"coin_id": coin_id, "connection_id": None, "local_recv_time": 1, "bid_px": 1, "bid_sz": 1,
            "bid_n": 1, "ask_px": 2, "ask_sz": 2, "ask_n": 2}
    patch_writer(MAX_BATCH_AGE_S=60)
    writer = BatchWriter(md_session_factory, quarantine_path=tmp_path / "q.jsonl")
    writer.submit(Bbo.__table__, {**base, "server_time": 1})
    writer.submit(Bbo.__table__, {**base, "server_time": 2, "bid_n": 2**31})
    writer.start()
    writer.stop(timeout_s=30)
    with md_session_factory() as s:
        assert s.scalars(select(Bbo.server_time)).all() == [1]
    assert writer.stats().quarantined == 1


class _FlakyFactory:
    """Session factory that fails to connect while ``down``."""

    def __init__(self, factory):
        self.factory = factory
        self.down = False

    def __call__(self):
        if self.down:
            raise OperationalError("connect", {}, Exception("connection refused"))
        return self.factory()


@pytest.mark.integration
def test_spill_then_reload_roundtrip_dedupes_trades(md_session, md_session_factory, tmp_path, patch_writer):
    """DB down at shutdown: stop() times out and spills (incl. a re-sent duplicate trade); the
    DB comes back, the daemon commits its in-flight batch and exits; reloading the spill file
    then leaves every trade exactly once."""
    coin_id = make_asset(md_session)
    flaky = _FlakyFactory(md_session_factory)
    flaky.down = True
    in_sleep, release = threading.Event(), threading.Event()

    def sleep(_d):
        in_sleep.set()
        release.wait(5)

    spill = tmp_path / "unwritten.jsonl"
    patch_writer(MAX_BATCH_ROWS=3, MAX_BATCH_AGE_S=0.01, RETRY_DELAYS_S=(1,), sleep=sleep)
    writer = BatchWriter(flaky, spill_path=spill)
    writer.start()
    for tid in (1, 2, 3, 3, 4, 5, 5, 6):
        writer.submit(Trade.__table__, _trade_row(coin_id, tid))
    assert in_sleep.wait(5)
    with pytest.raises(TimeoutError):
        writer.stop(timeout_s=0.1)
    assert len(spill.read_text(encoding="utf-8").splitlines()) == 8

    flaky.down = False
    release.set()
    writer._thread.join(5)
    assert not writer._thread.is_alive()
    already = len(_trade_tids(md_session_factory))

    inserted = reload_jsonl(spill, md_session_factory)

    assert _trade_tids(md_session_factory) == [1, 2, 3, 4, 5, 6]
    assert inserted == 6 - already
    assert reload_jsonl(spill, md_session_factory) == 0  # idempotent


@pytest.mark.integration
def test_reload_skips_poison_row_and_inserts_the_rest(md_session, md_session_factory, tmp_path, caplog):
    """A spill/quarantine file with one FK-violating row and 3 good rows: reload inserts the 3,
    logs the bad row at ERROR, and does not fail as a whole."""
    coin_id = make_asset(md_session)
    path = tmp_path / "quarantine.jsonl"
    rows = [_trade_row(coin_id, 1), _trade_row(coin_id + 100_000, 2), _trade_row(coin_id, 3), _trade_row(coin_id, 4)]
    path.write_text("".join(json.dumps({"table": "trades", "row": r}) + "\n" for r in rows), encoding="utf-8")

    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        assert reload_jsonl(path, md_session_factory) == 3

    assert _trade_tids(md_session_factory) == [1, 3, 4]
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("'tid': 2" in m for m in errors)
    assert any("1 bad row" in m for m in errors)


def test_a_blocked_insert_gives_up_and_is_retried(md_session, md_session_factory, patch_writer):
    """TimescaleDB's compression job can hold a lock for as long as a backup runs; a writer that waited would not cap its queue."""
    coin_id = make_asset(md_session)
    gave_up = threading.Event()
    patch_writer(MAX_BATCH_AGE_S=0.05, LOCK_TIMEOUT="100ms", RETRY_DELAYS_S=(0.05,), sleep=lambda _delay: gave_up.set())
    with md_session_factory() as blocker:
        blocker.execute(text("LOCK TABLE trades IN EXCLUSIVE MODE"))
        writer = BatchWriter(md_session_factory)
        writer.start()
        writer.submit(Trade.__table__, _trade_row(coin_id))
        assert gave_up.wait(10)
        blocker.rollback()
    writer.stop(timeout_s=30)
    assert _trade_tids(md_session_factory) == [1]
