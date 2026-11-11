"""Scenario tests: BatchWriter / reload_jsonl against the real hl_general_test database."""

import json
import threading

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from research.marketdata.schema import Asset, Bbo, Trade
from research.marketdata.writer import BatchWriter, reload_jsonl

pytestmark = pytest.mark.integration


def _asset(session) -> int:
    asset = Asset(name="BTC", asset_type="perpetual", asset_index=0, sz_decimals=5, first_seen_at=0)
    session.add(asset)
    session.commit()
    return asset.id


def _trade(coin_id, tid, /, **over):
    row = {"coin_id": coin_id, "connection_id": None, "tid": tid, "server_time": 1_000 + tid,
           "local_recv_time": 2_000 + tid, "side": "B", "px": 7_374_800_000_000, "sz": 40_000,
           "hash": "0x46", "buyer": "0xb", "seller": "0xs", "mid_at_recv": None,
           "best_bid_at_recv": None, "best_ask_at_recv": None}
    row.update(over)
    return row


def _trade_tids(factory):
    with factory() as s:
        return sorted(s.scalars(select(Trade.tid)).all())


@pytest.mark.slow  # ~3 s: bisection re-sends halves of the 5k batch to a hypertable
def test_fk_poison_row_in_5k_batch_only_it_quarantined(md_session, md_session_factory, tmp_path):
    """One FK-violating trade in the middle of a 5,000-row batch: the other 4,999 are written and
    only that row lands in the quarantine file."""
    coin_id = _asset(md_session)
    q = tmp_path / "q.jsonl"
    writer = BatchWriter(md_session_factory, max_batch_rows=5_000, max_batch_age_s=60, quarantine_path=q)
    for tid in range(5_000):
        row = _trade(coin_id, tid, coin_id=coin_id + 100_000) if tid == 2_500 else _trade(coin_id, tid)
        writer.submit(Trade.__table__, row)
    writer.start()
    writer.stop(timeout_s=30)

    assert _trade_tids(md_session_factory) == [t for t in range(5_000) if t != 2_500]
    (line,) = q.read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["row"]["tid"] == 2_500
    assert writer.stats()["quarantined"] == 1


@pytest.mark.parametrize("bad", [
    {"tid": 2**63},  # beyond BIGINT
    {"px": 2**63},
    {"server_time": -(2**63) - 1},
])
def test_out_of_range_value_is_poison_not_transient(md_session, md_session_factory, tmp_path, bad):
    """A value outside the column's range raises a real DataError: quarantined, never retried."""
    coin_id = _asset(md_session)
    q = tmp_path / "q.jsonl"
    writer = BatchWriter(md_session_factory, max_batch_age_s=60, quarantine_path=q,
                         sleep=lambda _d: pytest.fail("a DataError must not be retried"))
    writer.submit(Trade.__table__, _trade(coin_id, 1))
    writer.submit(Trade.__table__, _trade(coin_id, 2, **bad))
    writer.submit(Trade.__table__, _trade(coin_id, 3))
    writer.start()
    writer.stop(timeout_s=30)

    assert _trade_tids(md_session_factory) == [1, 3]
    assert len(q.read_text(encoding="utf-8").splitlines()) == 1


def test_bbo_count_out_of_integer_range_is_poison(md_session, md_session_factory, tmp_path):
    """A bbo order count beyond INTEGER (bid_n = 2^31) is quarantined; the other bbo rows are written."""
    coin_id = _asset(md_session)
    base = {"coin_id": coin_id, "connection_id": None, "local_recv_time": 1, "bid_px": 1, "bid_sz": 1,
            "bid_n": 1, "ask_px": 2, "ask_sz": 2, "ask_n": 2}
    writer = BatchWriter(md_session_factory, max_batch_age_s=60, quarantine_path=tmp_path / "q.jsonl")
    writer.submit(Bbo.__table__, {**base, "server_time": 1})
    writer.submit(Bbo.__table__, {**base, "server_time": 2, "bid_n": 2**31})
    writer.start()
    writer.stop(timeout_s=30)
    with md_session_factory() as s:
        assert s.scalars(select(Bbo.server_time)).all() == [1]
    assert writer.stats()["quarantined"] == 1


class _FlakyFactory:
    """Session factory that fails to connect while ``down``."""

    def __init__(self, factory):
        self.factory = factory
        self.down = False

    def __call__(self):
        if self.down:
            raise OperationalError("connect", {}, Exception("connection refused"))
        return self.factory()


def test_spill_then_reload_roundtrip_dedupes_trades(md_session, md_session_factory, tmp_path):
    """DB down at shutdown: stop() times out and spills (incl. a re-sent duplicate trade); the
    DB comes back, the daemon commits its in-flight batch and exits; reloading the spill file
    then leaves every trade exactly once."""
    coin_id = _asset(md_session)
    flaky = _FlakyFactory(md_session_factory)
    flaky.down = True
    in_sleep, release = threading.Event(), threading.Event()

    def sleep(_d):
        in_sleep.set()
        release.wait(5)

    spill = tmp_path / "unwritten.jsonl"
    writer = BatchWriter(flaky, max_batch_rows=3, max_batch_age_s=0.01, retry_delays_s=(1,),
                         sleep=sleep, spill_path=spill)
    writer.start()
    for tid in (1, 2, 3, 3, 4, 5, 5, 6):
        writer.submit(Trade.__table__, _trade(coin_id, tid))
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


def test_reload_skips_poison_row_and_inserts_the_rest(md_session, md_session_factory, tmp_path, caplog):
    """A spill/quarantine file with one FK-violating row and 3 good rows: reload inserts the 3,
    logs the bad row at ERROR, and does not fail as a whole."""
    coin_id = _asset(md_session)
    path = tmp_path / "quarantine.jsonl"
    rows = [_trade(coin_id, 1), _trade(coin_id + 100_000, 2), _trade(coin_id, 3), _trade(coin_id, 4)]
    path.write_text("".join(json.dumps({"table": "trades", "row": r}) + "\n" for r in rows), encoding="utf-8")

    with caplog.at_level("ERROR", logger="research.marketdata.writer"):
        assert reload_jsonl(path, md_session_factory) == 3

    assert _trade_tids(md_session_factory) == [1, 3, 4]
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("'tid': 2" in m for m in errors)
    assert any("1 bad row" in m for m in errors)
