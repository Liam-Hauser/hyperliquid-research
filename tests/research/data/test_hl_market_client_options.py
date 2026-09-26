import pytest
import requests
import requests_mock

from research.data.hl_market_client import HyperliquidMarketClient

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
