from types import SimpleNamespace

import pandas as pd
import pytest

from research.data import aave_rates


def pool(symbol, pool_id, tvl, project="aave-v3", chain="Ethereum"):
    return {"project": project, "chain": chain, "symbol": symbol, "pool": pool_id, "tvlUsd": tvl}


def chart(*rows):
    return [{"timestamp": time, "apyBaseBorrow": apy} for time, apy in rows]


def test_simple_rate_undoes_daily_compounding():
    apy = 100 * ((1 + 0.05 / 365) ** 365 - 1)
    assert aave_rates.simple_rate(pd.Series([apy, 0.0])).tolist() == pytest.approx([0.05, 0.0])


def test_find_pools_takes_the_largest_ethereum_v3_pool_and_names_a_missing_coin():
    pools = [pool("USDC", "small", 1), pool("USDC", "big", 9), pool("USDC", "base", 99, chain="Base"),
             pool("USDC", "v2", 99, project="aave-v2"), pool("USDT", "t", None), pool("DAI", "d", 1)]
    assert aave_rates.find_pools(pools) == {"USDC": "big", "USDT": "t", "DAI": "d"}
    with pytest.raises(ValueError, match="DAI"):
        aave_rates.find_pools(pools[:-1])


def test_rate_table_averages_the_listed_coins_and_is_known_only_after_the_day():
    table = aave_rates.rate_table({
        "USDC": chart(("2025-01-01T01:00:00Z", 1.0), ("2025-01-01T23:01:00Z", 0.0), ("2025-01-02T23:01:00Z", 0.0)),
        "USDT": chart(("2025-01-02T23:01:00Z", 5.0)), "DAI": chart(("2025-01-01T23:01:00Z", None))})
    assert [str(time) for time in table.index] == ["2025-01-02 00:00:00+00:00", "2025-01-03 00:00:00+00:00"]
    five = aave_rates.simple_rate(pd.Series([5.0])).item()
    assert table["r_annual"].tolist() == pytest.approx([0.0, five / 2])     # day 1: USDC's last snapshot only


def test_rate_table_refuses_a_long_gap():
    with pytest.raises(ValueError, match="2025-01-11"):
        aave_rates.rate_table({"USDC": chart(("2025-01-01T23:01:00Z", 1.0), ("2025-01-10T23:01:00Z", 1.0))})


def test_fetch_borrow_rates_reads_every_coin_chart(monkeypatch):
    urls = []

    def get(url, timeout):
        urls.append(url)
        data = ([pool(coin, coin.lower(), 1) for coin in aave_rates.COINS] if url == aave_rates.POOLS_URL
                else chart(("2025-01-01T23:01:00Z", 4.0)))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": data})

    monkeypatch.setattr(aave_rates.requests, "Session", lambda: SimpleNamespace(get=get))
    table = aave_rates.fetch_borrow_rates()
    assert urls == [aave_rates.POOLS_URL, *(aave_rates.CHART_URL.format(pool=c) for c in ("usdc", "usdt", "dai"))]
    assert list(table.columns) == ["USDC", "USDT", "DAI", "r_annual"] and len(table) == 1
