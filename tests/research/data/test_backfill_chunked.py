"""DB-free: no engine, no connection, no database of any kind."""
from unittest.mock import MagicMock

from sqlalchemy.dialects import postgresql

from research.data import backfill


class FakeSession:
    """Just enough Session for ensure_asset / backfill: nothing is ever executed against a database."""
    def __init__(self, existing_id=None, rowcount=0):
        self.added, self.executed, self._existing, self._rowcount = [], [], existing_id, rowcount

    def execute(self, stmt):
        self.executed.append(stmt)
        result = MagicMock()
        result.scalar_one_or_none.return_value = self._existing
        result.rowcount = self._rowcount
        return result

    def add(self, obj):
        self.added.append(obj)


def test_backfill_candles_uses_chunked_fetch_and_upserts_the_open_time(monkeypatch):
    monkeypatch.setattr(backfill, "ensure_asset", lambda session, client, dex, ticker: 7)
    seen = {}

    def fake_chunked(client, dex, ticker, start_ms, end_ms, interval):
        seen["args"] = (dex, ticker, start_ms, end_ms, interval)
        return [{"t": 3_600_000, "o": "1", "h": "2", "l": "0.5", "c": "1.5", "v": "9"}]

    monkeypatch.setattr(backfill, "fetch_candles_chunked", fake_chunked)
    s = FakeSession(rowcount=1)
    assert backfill.backfill_candles(s, MagicMock(), "xyz", "SP500", 0, 10**9, "1h") == 1
    assert seen["args"] == ("xyz", "SP500", 0, 10**9, "1h")
    sql = str(s.executed[-1].compile(dialect=postgresql.dialect()))
    assert "INSERT INTO candles" in sql and "ON CONFLICT" in sql


def test_backfill_candles_with_no_records_writes_nothing(monkeypatch):
    monkeypatch.setattr(backfill, "ensure_asset", lambda *a, **k: 7)
    monkeypatch.setattr(backfill, "fetch_candles_chunked", lambda *a, **k: [])
    s = FakeSession()
    assert backfill.backfill_candles(s, MagicMock(), "xyz", "SP500", 0, 10) == 0
    assert s.executed == []
