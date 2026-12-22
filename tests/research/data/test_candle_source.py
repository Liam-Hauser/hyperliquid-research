import pytest

from research.data import candle_source
from research.data.candle_source import ApiCandleSource, DbCandleSource
from research.data.universe import MarketInfo

H = 3_600_000
MARKET = MarketInfo("xyz", "SP500", "xyz:SP500", False, True, 1e6, 1e6, 1.0, 2)


class RecordingClient:
    def __init__(self):
        self.calls = 0

    def fetch_candles(self, dex, ticker, start_ms, end_ms, interval="1h"):
        self.calls += 1
        return [{"t": 0, "T": H - 1, "o": "1", "h": "3", "l": "0.5", "c": "2", "v": "10"},
                {"t": H, "T": 2 * H - 1, "o": "2", "h": "3", "l": "1", "c": "2.5", "v": "11"}]


def test_api_source_normalises_api_records_and_caches_per_market_and_range():
    client = RecordingClient()
    src = ApiCandleSource(client)
    rows = src.candles(MARKET, 0, 2 * H)
    assert rows[0] == {"server_time": 0, "open": 1.0, "high": 3.0, "low": 0.5, "close": 2.0, "volume": 10.0}
    assert src.candles(MARKET, 0, 2 * H) is rows and client.calls == 1


def patch_repository(monkeypatch, backfill, resolve, series):
    monkeypatch.setattr(candle_source, "backfill_candles", backfill)
    monkeypatch.setattr(candle_source, "resolve_asset_id", resolve)
    monkeypatch.setattr(candle_source, "candle_series", series)


def test_db_source_backfills_commits_then_reads_back_through_the_repository(monkeypatch):
    log = []

    class Session:
        def commit(self):
            log.append("commit")

    patch_repository(
        monkeypatch,
        backfill=lambda s, c, dex, ticker, a, b, iv: log.append(("backfill", dex, ticker, a, b, iv)),
        resolve=lambda s, dex, ticker: 42,
        series=lambda s, coin_id, a, b, iv: log.append(("series", coin_id, a, b, iv)) or [{"server_time": 0}],
    )
    src = DbCandleSource(Session(), client="CLIENT")
    assert src.candles(MARKET, 5, 9) == [{"server_time": 0}]
    assert log == [("backfill", "xyz", "SP500", 5, 9, "1h"), "commit", ("series", 42, 5, 9, "1h")]


class ThreeBarClient:
    def fetch_candles(self, dex, ticker, start_ms, end_ms, interval="1h"):
        return [{"t": t, "T": t + H - 1, "o": "1", "h": "1", "l": "1", "c": "1", "v": "1"} for t in (0, H, 2 * H)]


def test_api_source_returns_the_half_open_range_start_inclusive_end_exclusive():
    rows = ApiCandleSource(ThreeBarClient()).candles(MARKET, H, 2 * H)
    assert [r["server_time"] for r in rows] == [H]       # the API's inclusive endTime bar (2H) is trimmed to match the DB query


def test_db_source_without_an_asset_row_fails_as_one_bad_market(monkeypatch):
    class Session:
        def commit(self):
            pass

    patch_repository(monkeypatch, backfill=lambda *a: None, resolve=lambda *a: None, series=lambda *a: [])
    src = DbCandleSource(Session(), client=None)
    with pytest.raises(RuntimeError, match="xyz:SP500"):       # the screen skips a market on RuntimeError
        src.candles(MARKET, 5, 9)
