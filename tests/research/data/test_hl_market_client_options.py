import pytest
import requests
import requests_mock

from research.data.hl_market_client import HyperliquidMarketClient, default_client

URL = "https://api.hyperliquid.xyz/info"


class FakeTime:
    """Deterministic clock + sleep: sleeping advances the clock."""
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def test_defaults_are_unchanged_no_retry_on_429():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(URL, status_code=429)
        with pytest.raises(requests.HTTPError):
            client.perp_dexs()
        assert m.call_count == 1


def test_retries_429_with_exponential_backoff_then_succeeds():
    t = FakeTime()
    client = HyperliquidMarketClient(max_retries=3, sleep=t.sleep, clock=t.clock)
    with requests_mock.Mocker() as m:
        m.post(URL, [{"status_code": 429}, {"status_code": 429}, {"json": [None, {"name": "xyz"}]}])
        assert client.perp_dexs() == [None, {"name": "xyz"}]
        assert m.call_count == 3
    assert t.sleeps == [1, 2]      # 2**0, 2**1


def test_gives_up_after_max_retries_and_raises():
    t = FakeTime()
    client = HyperliquidMarketClient(max_retries=2, sleep=t.sleep, clock=t.clock)
    with requests_mock.Mocker() as m:
        m.post(URL, status_code=429)
        with pytest.raises(requests.HTTPError):
            client.perp_dexs()
        assert m.call_count == 3


def test_non_429_errors_are_not_retried():
    client = HyperliquidMarketClient(max_retries=5, sleep=lambda s: None)
    with requests_mock.Mocker() as m:
        m.post(URL, status_code=500)
        with pytest.raises(requests.HTTPError):
            client.perp_dexs()
        assert m.call_count == 1


def test_pacing_enforces_minimum_spacing_between_requests():
    t = FakeTime()
    client = HyperliquidMarketClient(min_interval_s=0.5, sleep=t.sleep, clock=t.clock)
    with requests_mock.Mocker() as m:
        m.post(URL, json=[])
        client.perp_dexs()               # first call: no wait
        client.perp_dexs()               # immediately after: must wait the full 0.5 s
        t.now += 0.2
        client.perp_dexs()               # 0.2 s after the previous one: waits the remaining 0.3 s
    assert t.sleeps == [pytest.approx(0.5), pytest.approx(0.3)]


def test_cache_avoids_repeat_network_calls_for_identical_payloads_only():
    client = HyperliquidMarketClient(cache=True)
    with requests_mock.Mocker() as m:
        m.post(URL, json=[])
        client.perp_dexs()
        client.perp_dexs()
        assert m.call_count == 1
        client.meta_and_asset_ctxs("xyz")
        client.meta_and_asset_ctxs("flx")     # different payload -> real call
        client.meta_and_asset_ctxs("xyz")     # cached
        assert m.call_count == 3


def test_cache_is_off_by_default():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(URL, json=[])
        client.perp_dexs()
        client.perp_dexs()
        assert m.call_count == 2


def test_meta_and_asset_ctxs_posts_the_right_payload():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(URL, json=[{"universe": []}, []])
        client.meta_and_asset_ctxs("xyz")
    assert m.request_history[0].json() == {"type": "metaAndAssetCtxs", "dex": "xyz"}


def test_connection_errors_and_timeouts_are_retried_with_backoff():
    t = FakeTime()
    client = HyperliquidMarketClient(max_retries=3, sleep=t.sleep, clock=t.clock)
    with requests_mock.Mocker() as m:
        m.post(URL, [{"exc": requests.exceptions.ConnectTimeout}, {"exc": requests.exceptions.ConnectionError},
                     {"json": []}])
        assert client.perp_dexs() == []
        assert m.call_count == 3
    assert t.sleeps == [1, 2]


def test_a_connection_error_on_the_last_attempt_is_raised():
    t = FakeTime()
    client = HyperliquidMarketClient(max_retries=1, sleep=t.sleep, clock=t.clock)
    with requests_mock.Mocker() as m:
        m.post(URL, exc=requests.exceptions.ConnectionError)
        with pytest.raises(requests.ConnectionError):
            client.perp_dexs()
        assert m.call_count == 2


def test_connection_errors_are_not_retried_by_default():
    client = HyperliquidMarketClient()
    with requests_mock.Mocker() as m:
        m.post(URL, exc=requests.exceptions.ConnectionError)
        with pytest.raises(requests.ConnectionError):
            client.perp_dexs()
        assert m.call_count == 1


def test_weight_budget_delays_a_request_until_the_minute_window_has_room():
    t = FakeTime()
    client = HyperliquidMarketClient(max_weight_per_min=100, sleep=t.sleep, clock=t.clock)
    with requests_mock.Mocker() as m:
        m.post(URL, json=[])
        for _ in range(5):                    # 5 x weight 20 = 100: exactly fits the budget, no waiting
            client.perp_dexs()
            t.now += 1
        assert t.sleeps == []
        client.perp_dexs()                    # the 6th must wait for the first request to leave the 60 s window
    assert len(t.sleeps) == 1 and 54 < t.sleeps[0] < 56      # first request at t=100, now t=105 -> ~55 s


def test_a_candle_request_is_charged_for_the_bars_it_returns():
    # Hyperliquid's rule: 20 per request plus 1 per 60 bars returned; 4,000 bars weigh 20 + ~67 = ~87
    t = FakeTime()
    client = HyperliquidMarketClient(max_weight_per_min=100, sleep=t.sleep, clock=t.clock)
    with requests_mock.Mocker() as m:
        m.post(URL, json=[{"t": k} for k in range(4_000)])
        client.fetch_candles("xyz", "SP500", 0, 4_000 * 3_600_000)
        m.post(URL, json=[])
        client.perp_dexs()                                             # 87 + 20 > 100: must wait
    assert len(t.sleeps) == 1 and t.sleeps[0] > 55


def test_a_wide_candle_request_returning_few_bars_is_charged_little():
    # a range of 4,000 hours (or 4,000 days at 1d) before the market listed returns nothing: 20 each, not ~87
    t = FakeTime()
    client = HyperliquidMarketClient(max_weight_per_min=100, sleep=t.sleep, clock=t.clock)
    with requests_mock.Mocker() as m:
        m.post(URL, json=[{"t": 0}, {"t": 1}])
        client.fetch_candles("xyz", "SP500", 0, 4_000 * 3_600_000)
        client.fetch_candles("xyz", "SP500", 0, 4_000 * 86_400_000, interval="1d")
        m.post(URL, json=[])
        client.fetch_candles("xyz", "SP500", 0, 4_000 * 3_600_000)
        client.perp_dexs()                                             # 4 x 20 + 4/60 <= 100: no wait
        assert t.sleeps == []
        client.perp_dexs()                                             # > 100: waits for the window
    assert len(t.sleeps) == 1 and t.sleeps[0] > 55


def test_no_weight_budget_means_no_weight_pacing():
    t = FakeTime()
    client = HyperliquidMarketClient(sleep=t.sleep, clock=t.clock)
    with requests_mock.Mocker() as m:
        m.post(URL, json=[])
        for _ in range(50):
            client.perp_dexs()
    assert t.sleeps == []


def test_request_timeout_is_configurable_and_defaults_to_30_seconds():
    with requests_mock.Mocker() as m:
        m.post(URL, json=[])
        HyperliquidMarketClient().perp_dexs()
        HyperliquidMarketClient(timeout_s=90).perp_dexs()
    assert [r.timeout for r in m.request_history] == [30, 90]


def test_default_client_is_paced_and_retries():
    client = default_client()
    assert (client.min_interval_s, client.max_retries) == (0.2, 2)
    assert default_client(max_retries=5).max_retries == 5
