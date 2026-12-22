import pytest

from research.data import candle_fetch
from research.data.candle_fetch import API_BAR_CAP, chunk_ranges, fetch_candles_chunked

H = 3_600_000


class CappedFakeClient:
    """Behaves like the real API: bars exist from `listed_ms`, and a request whose
    range holds more than 5,000 bars returns only the MOST RECENT 5,000."""
    def __init__(self, listed_ms, last_ms):
        self.listed_ms, self.last_ms, self.calls = listed_ms, last_ms, []

    def fetch_candles(self, dex, ticker, start_ms, end_ms, interval="1h"):
        self.calls.append((start_ms, end_ms))
        first = max(start_ms, self.listed_ms)
        first = ((first + H - 1) // H) * H
        opens = list(range(first, min(end_ms, self.last_ms) + 1, H))
        opens = opens[-API_BAR_CAP:]
        return [{"t": t, "T": t + H - 1, "o": "1", "h": "1", "l": "1", "c": "1", "v": "1"} for t in opens]


def test_chunk_ranges_cover_the_range_without_gaps_or_overlap(monkeypatch):
    monkeypatch.setattr(candle_fetch, "MAX_BARS_PER_REQUEST", 4)
    r = chunk_ranges(0, 10 * H, H)
    assert r == [(0, 4 * H), (4 * H, 8 * H), (8 * H, 10 * H)]


def test_chunk_ranges_empty_when_end_not_after_start():
    assert chunk_ranges(5, 5, H) == [] and chunk_ranges(9, 5, H) == []


def test_chunked_fetch_returns_all_bars_where_one_request_would_lose_the_oldest():
    client = CappedFakeClient(listed_ms=0, last_ms=9_000 * H)
    naive = client.fetch_candles("xyz", "X", 0, 9_000 * H)
    assert len(naive) == API_BAR_CAP and naive[0]["t"] > 0          # the silent truncation
    client.calls.clear()
    recs = fetch_candles_chunked(client, "xyz", "X", 0, 9_000 * H)
    times = [r["t"] for r in recs]
    assert times[0] == 0 and times[-1] == 9_000 * H
    assert len(times) == len(set(times)) == 9_001
    assert times == sorted(times)
    assert all(e - s <= 4_000 * H for s, e in client.calls)


def test_range_before_listing_yields_only_the_listed_part_and_no_error():
    client = CappedFakeClient(listed_ms=100 * H, last_ms=200 * H)
    recs = fetch_candles_chunked(client, "xyz", "X", 0, 300 * H)
    assert recs[0]["t"] == 100 * H and recs[-1]["t"] == 200 * H


def test_hitting_the_api_cap_inside_a_chunk_is_an_error():
    class Bad:
        def fetch_candles(self, *a, **k):
            return [{"t": i * H} for i in range(API_BAR_CAP)]
    with pytest.raises(RuntimeError, match="cap"):
        fetch_candles_chunked(Bad(), "xyz", "X", 0, 10 * H)


def test_unsupported_interval_is_a_hard_error():
    with pytest.raises(ValueError):
        fetch_candles_chunked(CappedFakeClient(0, H), "xyz", "X", 0, H, interval="15m")


def test_daily_interval_supported():
    day = 86_400_000

    class Recorder:
        def __init__(self):
            self.calls = []

        def fetch_candles(self, dex, ticker, start_ms, end_ms, interval="1h"):
            self.calls.append((start_ms, end_ms, interval))
            return []

    client = Recorder()
    fetch_candles_chunked(client, "", "BTC", 0, 5_000 * day, interval="1d")
    assert client.calls == [(0, 4_000 * day, "1d"), (4_000 * day, 5_000 * day, "1d")]
