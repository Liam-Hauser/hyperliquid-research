from research.data.funding_fetch import API_PAGE_CAP, fetch_funding_paged

H = 3_600_000


class PagedFakeClient:
    """Behaves like the real API: one record per hour, and a request returns only the
    OLDEST 500 records in its range."""
    def __init__(self, last_ms):
        self.last_ms, self.calls = last_ms, []

    def fetch_funding_history(self, dex, ticker, start_ms, end_ms):
        self.calls.append((start_ms, end_ms))
        first = ((start_ms + H - 1) // H) * H
        times = list(range(first, min(end_ms, self.last_ms) + 1, H))[:API_PAGE_CAP]
        return [{"coin": f"{dex}:{ticker}", "fundingRate": "0.0001", "premium": "0", "time": t} for t in times]


def test_paged_fetch_returns_every_record_where_one_request_stops_at_the_cap():
    client = PagedFakeClient(last_ms=1_200 * H)
    naive = client.fetch_funding_history("xyz", "X", 0, 1_200 * H)
    assert len(naive) == API_PAGE_CAP and naive[-1]["time"] < 1_200 * H   # the silent truncation
    recs = fetch_funding_paged(client, "xyz", "X", 0, 1_200 * H)
    times = [r["time"] for r in recs]
    assert times == list(range(0, 1_201 * H, H))


def test_paged_fetch_stops_on_a_short_page():
    client = PagedFakeClient(last_ms=10 * H)
    assert len(fetch_funding_paged(client, "xyz", "X", 0, 10 * H)) == 11
    assert len(client.calls) == 1
