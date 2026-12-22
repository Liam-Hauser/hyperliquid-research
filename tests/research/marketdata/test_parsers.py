import json
import logging

import pytest
from _fakes import (
    PX,
    TIMEOUT,
    ScriptSocket,
    asset_ctx_msg,
    bbo_msg,
    make_collector,
    real_ws_factory,
    run_with_safety,
    trade,
    trade_msg,
)

from research.marketdata.parsers import (
    AssetCtxRecord,
    BboRecord,
    HyperliquidWsError,
    TradeRecord,
    parse_message,
)
from research.marketdata.schema import Bbo, Trade
from research.marketdata.units import PX_SCALE, SZ_SCALE, Grid, to_fixed

NO_GRIDS: dict[str, Grid] = {}

BBO_MSG = {
    "channel": "bbo",
    "data": {
        "coin": "BTC",
        "time": 1794404762945,
        "bbo": [
            {"px": "73748.0", "sz": "11.85114", "n": 39},
            {"px": "73749.0", "sz": "1.68329", "n": 9},
        ],
    },
}

TRADE_HASH = "0x4661fc34164581dd47db0448903ad50201f30019b148a0afea2aa786d5495bc7"
TRADE_BUYER = "0xaca2d79168f9e9072c089e5f7d6eb0daefc13915"
TRADE_SELLER = "0xedbb1abc196330fef074b3ba04da93dfc35e922f"

TRADE_MSG = {
    "channel": "trades",
    "data": [
        {
            "coin": "BTC",
            "side": "A",
            "px": "73748.0",
            "sz": "0.0004",
            "time": 1794404763007,
            "hash": TRADE_HASH,
            "tid": 1110184806898327,
            "users": [TRADE_BUYER, TRADE_SELLER],
        }
    ],
}


def test_bbo():
    (record,) = parse_message(BBO_MSG, NO_GRIDS)
    assert record == BboRecord(
        coin="BTC",
        server_time=1794404762945,
        bid_px=7_374_800_000_000,
        bid_sz=1_185_114_000,
        bid_n=39,
        ask_px=7_374_900_000_000,
        ask_sz=168_329_000,
        ask_n=9,
    )


def test_bbo_empty_side():
    msg = {
        "channel": "bbo",
        "data": {
            "coin": "ETH",
            "time": 1794404762945,
            "bbo": [None, {"px": "2000.5", "sz": "3.0", "n": 2}],
        },
    }
    (record,) = parse_message(msg, NO_GRIDS)
    assert record.bid_px is None
    assert record.bid_sz is None
    assert record.bid_n is None
    assert record.ask_px == 200_050_000_000
    assert record.ask_sz == 300_000_000
    assert record.ask_n == 2


def test_trades_multiple():
    second = {
        **TRADE_MSG["data"][0],
        "side": "B",
        "px": "73749.0",
        "sz": "1.5",
        "time": 1794404763008,
        "hash": "0x" + "ab" * 32,
        "tid": 1110184806898328,
        "users": [TRADE_SELLER, TRADE_BUYER],
    }
    msg = {"channel": "trades", "data": [TRADE_MSG["data"][0], second]}

    first_rec, second_rec = parse_message(msg, NO_GRIDS)
    assert first_rec == TradeRecord(
        coin="BTC",
        tid=1110184806898327,
        server_time=1794404763007,
        side="A",
        px=7_374_800_000_000,
        sz=40_000,
        hash=TRADE_HASH,
        buyer=TRADE_BUYER,
        seller=TRADE_SELLER,
    )
    assert isinstance(first_rec.tid, int)
    assert second_rec.tid == 1110184806898328
    assert second_rec.side == "B"
    assert second_rec.px == 7_374_900_000_000
    assert second_rec.buyer == TRADE_SELLER
    assert second_rec.seller == TRADE_BUYER


def test_ignores_control():
    assert parse_message({"channel": "subscriptionResponse", "data": {"method": "subscribe"}}, NO_GRIDS) == []
    assert parse_message({"channel": "pong"}, NO_GRIDS) == []


def test_error_channel_raises():
    with pytest.raises(HyperliquidWsError, match="Invalid subscription"):
        parse_message({"channel": "error", "data": "Invalid subscription"}, NO_GRIDS)


from research.marketdata.parsers import parse_book_top  # noqa: E402


def _l2(bids, asks, coin="para:CRWD", time=1_700):
    return {"channel": "l2Book", "data": {"coin": coin, "time": time, "levels": [bids, asks]}}


def test_book_top_takes_first_level_of_each_side():
    msg = _l2([{"px": "224.2", "sz": "1.5", "n": 2}, {"px": "224.0", "sz": "9", "n": 1}],
              [{"px": "231.03", "sz": "0.25", "n": 1}])
    rec = parse_book_top(msg, NO_GRIDS)
    assert rec == BboRecord("para:CRWD", 1_700, 22_420_000_000, 150_000_000, 2,
                            23_103_000_000, 25_000_000, 1)


def test_book_top_empty_side_is_none():
    rec = parse_book_top(_l2([], [{"px": "1", "sz": "1", "n": 1}]), NO_GRIDS)
    assert (rec.bid_px, rec.bid_sz, rec.bid_n) == (None, None, None)
    assert rec.ask_px == 100_000_000


def test_parse_message_ignores_l2book():
    assert parse_message(_l2([], []), NO_GRIDS) == []


def test_bbo_with_exchange_float_noise_in_a_size_is_recovered_and_warned_once(caplog):
    import logging

    from research.marketdata import parsers
    parsers._warned.clear()
    msg = {"channel": "bbo", "data": {"coin": "W", "time": 5, "bbo": [
        {"px": "0.0207", "sz": "1289066.8999999999", "n": 12}, {"px": "0.0208", "sz": "50.0", "n": 1}]}}
    with caplog.at_level(logging.WARNING):
        (rec,) = parse_message(msg, NO_GRIDS)
        parse_message(msg, NO_GRIDS)
    assert rec.bid_sz == 128_906_690_000_000
    warnings = [r.getMessage() for r in caplog.records if "float noise" in r.getMessage()]
    assert len(warnings) == 1 and "W" in warnings[0] and "1289066.8999999999" in warnings[0]


def test_off_grid_size_is_stored_unchanged_and_warned_once_per_coin_and_field(caplog):
    from research.marketdata import parsers
    parsers._warned.clear()
    grids = {"W": Grid(1, False)}
    msg = {"channel": "bbo", "data": {"coin": "W", "time": 5, "bbo": [
        {"px": "0.0207", "sz": "12.34", "n": 1}, {"px": "0.0208", "sz": "5.55", "n": 1}]}}
    with caplog.at_level(logging.WARNING):
        (rec,) = parse_message(msg, grids)
        parse_message(msg, grids)
    assert (rec.bid_sz, rec.ask_sz) == (to_fixed("12.34", SZ_SCALE), to_fixed("5.55", SZ_SCALE))
    warnings = [r.getMessage() for r in caplog.records if "off W's grid" in r.getMessage()]
    assert len(warnings) == 1 and "12.34" in warnings[0]


def test_trade_values_are_checked_against_the_coins_grid(caplog):
    from research.marketdata import parsers
    parsers._warned.clear()
    grids = {"BTC": Grid(5, False)}
    with caplog.at_level(logging.WARNING):
        (rec,) = parse_message(trade_msg("BTC", 1, px="73748.5", sz="0.30000000000000004"), grids)
    assert (rec.px, rec.sz) == (to_fixed("73748.5", PX_SCALE), to_fixed("0.3", SZ_SCALE))
    assert any("off BTC's grid" in r.getMessage() for r in caplog.records)      # 6 significant figures
    assert any("float noise" in r.getMessage() for r in caplog.records)


# -- malformed / unusual wire messages (parsers, then collector + real ws client) -----------------

GOOD_LEVEL = {"px": "100.0", "sz": "1.5", "n": 3}


def _bbo_with(bbo):
    return {"channel": "bbo", "data": {"coin": "BTC", "time": 1, "bbo": bbo}}


def _bbo_px(px):
    return _bbo_with([{"px": px, "sz": "1.5", "n": 3}, GOOD_LEVEL])


def _trade_px(px):
    return {"channel": "trades", "data": [trade("BTC", 1, 1, px=px)]}


# Every one of these must raise (so the collector drops the whole message) -- never return a record.
BAD_MESSAGES = {
    "missing data": {"channel": "bbo"},
    "trades data is a dict": {"channel": "trades", "data": {"coin": "BTC"}},
    "trades data is a str": {"channel": "trades", "data": "BTC"},
    "trades data is null": {"channel": "trades", "data": None},
    "bbo list of length 1": _bbo_with([GOOD_LEVEL]),
    "bbo list of length 3": _bbo_with([GOOD_LEVEL, GOOD_LEVEL, GOOD_LEVEL]),
    "bbo is null": _bbo_with(None),
    "level missing px": _bbo_with([{"sz": "1", "n": 1}, GOOD_LEVEL]),
    "level missing sz": _bbo_with([{"px": "1", "n": 1}, GOOD_LEVEL]),
    "level missing n": _bbo_with([{"px": "1", "sz": "1"}, GOOD_LEVEL]),
    "bbo missing coin": {"channel": "bbo", "data": {"time": 1, "bbo": [GOOD_LEVEL, GOOD_LEVEL]}},
    "bbo missing time": {"channel": "bbo", "data": {"coin": "BTC", "bbo": [GOOD_LEVEL, GOOD_LEVEL]}},
    "px with 9 decimals": _bbo_px("0.000000001"),
    "px NaN": _bbo_px("NaN"),
    "px sNaN": _bbo_px("sNaN"),
    "px Infinity": _bbo_px("Infinity"),
    "px -Infinity": _bbo_px("-Infinity"),
    "px empty": _bbo_px(""),
    "px garbage": _bbo_px("abc"),
    "px negative": _bbo_px("-1.0"),
    "level n negative": _bbo_with([{"px": "1", "sz": "1", "n": -1}, GOOD_LEVEL]),
    "trade px negative": _trade_px("-100.5"),
    "trade sz negative": {"channel": "trades", "data": [trade("BTC", 1, 1, sz="-0.25")]},
    "trade px NaN": _trade_px("NaN"),
    "trade tid not a number": {"channel": "trades", "data": [{**trade("BTC", 1, 1), "tid": "abc"}]},
    "trade tid fractional": {"channel": "trades", "data": [{**trade("BTC", 1, 1), "tid": 1.5}]},
    "trade time is a bool": {"channel": "trades", "data": [{**trade("BTC", 1, 1), "time": True}]},
    "trade missing tid": {"channel": "trades", "data": [{k: v for k, v in trade("BTC", 1, 1).items() if k != "tid"}]},
    "second trade in message is bad": {
        "channel": "trades", "data": [trade("BTC", 1, 1), {**trade("BTC", 1, 2), "px": "NaN"}]},
}


@pytest.mark.parametrize("name", list(BAD_MESSAGES))
def test_bad_message_raises_instead_of_returning_garbage(name):
    """A malformed bbo/trades message raises in the parser (never a partial or garbage record)."""
    with pytest.raises(Exception):  # noqa: B017 - any exception: the ws client logs and drops it
        parse_message(BAD_MESSAGES[name], NO_GRIDS)


@pytest.mark.parametrize(
    "value, expected",
    [("1e-5", 1_000), ("0.00000001", 1), ("1E+2", 100 * PX), ("73748.0", 73_748 * PX),
     ("0", 0), ("100.000000000000000000000", 100 * PX)],
)
def test_unusual_but_exact_numbers_are_accepted(value, expected):
    """Exponent notation, the smallest 10^-8 unit and long runs of trailing zeros are exact, so accepted."""
    assert to_fixed(value) == expected


def test_missing_channel_and_unknown_channel_yield_nothing():
    """A message without 'channel' or with an unknown one is ignored (no records, no exception)."""
    assert parse_message({"data": {"coin": "BTC"}}, NO_GRIDS) == []
    assert parse_message({"channel": "l2Book", "data": {}}, NO_GRIDS) == []
    assert parse_message({}, NO_GRIDS) == []


def test_empty_trades_list_yields_nothing():
    """An empty trades payload is valid and produces no records."""
    assert parse_message({"channel": "trades", "data": []}, NO_GRIDS) == []


def test_huge_tid_and_time_stay_exact_ints():
    """tid/time beyond 2^63 stay exact Python ints (the database then rejects them as poison, see
    test_writer_db); an integral float such as 5.0 is accepted as 5."""
    big = {"channel": "trades", "data": [trade("BTC", 2**64, 2**64)]}
    (rec,) = parse_message(big, NO_GRIDS)
    assert (rec.tid, rec.server_time) == (2**64, 2**64)
    (rec,) = parse_message({"channel": "trades", "data": [{**trade("BTC", 7.0, 1), "tid": 5.0}]}, NO_GRIDS)
    assert (rec.tid, rec.server_time) == (5, 7) and isinstance(rec.tid, int) and isinstance(rec.server_time, int)


@pytest.mark.parametrize("field", ["tid", "time"])
@pytest.mark.parametrize("value", [1.5, True, False, "123", "abc", None, float("nan"), float("inf")])
def test_non_integer_tid_or_time_is_rejected(field, value):
    """A tid/time that is fractional, a bool, a string, null or non-finite raises (the collector
    drops and logs the message) instead of being truncated or coerced."""
    with pytest.raises((ValueError, TypeError)):
        parse_message({"channel": "trades", "data": [{**trade("BTC", 1, 1), field: value}]}, NO_GRIDS)


@pytest.mark.parametrize("value", [1.5, True, "123"])
def test_non_integer_bbo_time_is_rejected(value):
    """A bbo time that is fractional, a bool or a string raises."""
    msg = bbo_msg("BTC", 1)
    msg["data"]["time"] = value
    with pytest.raises((ValueError, TypeError)):
        parse_message(msg, NO_GRIDS)


@pytest.mark.parametrize("value", [3.7, "3", True, False, None, float("nan"), -1])
def test_non_integer_or_negative_bbo_n_is_rejected(value):
    """A bbo level's order count n that is fractional, a string, a bool, null, NaN or negative raises."""
    msg = bbo_msg("BTC", 1)
    msg["data"]["bbo"][1]["n"] = value
    with pytest.raises((ValueError, TypeError)):
        parse_message(msg, NO_GRIDS)


def test_integral_float_bbo_n_is_accepted():
    """n = 3.0 is exact and accepted as int 3."""
    msg = bbo_msg("BTC", 1)
    msg["data"]["bbo"][0]["n"] = 3.0
    (rec,) = parse_message(msg, NO_GRIDS)
    assert rec.bid_n == 3 and isinstance(rec.bid_n, int)


@pytest.mark.parametrize("coin", ["xyz:BIRD", "kPEPE", "ÉTH"])
def test_unusual_coin_names_pass_through_unchanged(coin):
    """HIP-3 style, lowercase-prefixed and unicode coin names are kept byte-for-byte."""
    (b,) = parse_message(bbo_msg(coin, 1), NO_GRIDS)
    (t,) = parse_message(trade_msg(coin, 1), NO_GRIDS)
    assert b.coin == coin and t.coin == coin


# -- through the collector and the real ws client -------------------------------------------


def _run_script(monkeypatch, raw_packets, coins=("BTC",)):
    """Feed raw packets through the real HyperliquidWsClient into a collector with fakes."""
    holder = {}

    def stop_step():
        holder["collector"].stop()
        return TIMEOUT

    sock = ScriptSocket([*raw_packets, stop_step])
    collector, _, tracker, writer, _ = make_collector(ws_factory=real_ws_factory(monkeypatch, [sock]), coins=coins, duration_s=30)
    holder["collector"] = collector
    run_with_safety(collector)
    return tracker, writer


def test_bad_packets_are_dropped_and_good_ones_around_them_stored(caplog, monkeypatch):
    """Every malformed packet (non-JSON, array, string, bad fields) is logged and dropped; the
    ws thread survives and the good bbo/trade packets around them are stored."""
    bad_raw = ["not json", "[1, 2]", '"a string"', "null", "", b'{"channel": "bbo"}']
    bad_raw = [r for r in bad_raw if r != ""]  # "" is a close frame, tested in the ws scenarios
    bad_raw += [json.dumps(m) for m in BAD_MESSAGES.values()]
    good_bbo = json.dumps(bbo_msg("BTC", 1_000))
    first_trades = json.dumps(trade_msg("BTC", 1_000, tid=1))
    live_trade = json.dumps(trade_msg("BTC", 1_100, tid=2))
    packets = [good_bbo, first_trades]
    for raw in bad_raw:
        packets += [raw]
    packets += [live_trade, good_bbo]
    with caplog.at_level(logging.ERROR):
        tracker, writer = _run_script(monkeypatch, packets)

    assert len(writer.of(Bbo.__table__)) == 2
    trades = writer.of(Trade.__table__)
    assert [t["tid"] for t in trades] == [1, 2]
    assert trades[1]["best_bid_at_recv"] == 100 * PX  # state intact after the garbage
    for _table, row in writer.rows:
        assert row["connection_id"] == 101
        for key in ("bid_px", "ask_px", "px", "sz"):
            if row.get(key) is not None:
                assert row[key] > 0
    assert [c[2] for c in tracker.named("close_connection")] == ["shutdown"]  # never a crash disconnect
    assert tracker.named("end_run")[0][3] == "shutdown"


def test_bytes_packet_is_processed(monkeypatch):
    """A binary frame (bytes) carrying a valid message is decoded and stored like text."""
    _tracker, writer = _run_script(monkeypatch, [json.dumps(bbo_msg("BTC", 1)).encode()])
    assert len(writer.of(Bbo.__table__)) == 1


def test_hip3_and_unicode_coins_stored_when_requested(monkeypatch):
    """Requested coins with ':' / lowercase prefix / unicode names are routed to their coin ids."""
    coins = ("xyz:BIRD", "kPEPE", "ÉTH")
    _tracker, writer = _run_script(monkeypatch, [json.dumps(bbo_msg(c, 1)) for c in coins], coins=coins)
    assert [r["coin_id"] for r in writer.of(Bbo.__table__)] == [44, 33, 55]



def test_px_with_a_float_noise_tail_is_its_grid_value_not_a_rounding():
    """A tail far below float precision (1 part in 1e30) is float noise: it snaps to exactly 1.0.
    A ninth real decimal ("px with 9 decimals") is still rejected (see BAD_MESSAGES)."""
    (rec,) = parse_message(_bbo_px("1.000000000000000000000000000001"), NO_GRIDS)
    assert rec.bid_px == 100_000_000


def test_parse_asset_ctx():
    assert parse_message(asset_ctx_msg(), NO_GRIDS) == [AssetCtxRecord(
        "BTC", 6_048_360_000_000, 6_044_600_000_000, 6_044_450_000_000, 6_044_400_000_000, 6_044_500_000_000,
        -638_189_500, 3_147_600, 3_619_867_150_000)]


def test_ctx_values_are_exactly_the_value_columns_of_the_asset_ctx_table():
    from research.marketdata.parsers import CTX_VALUES
    from research.marketdata.schema import AssetCtx
    keys = {"id", "local_recv_time", "coin_id", "connection_id"}
    assert set(CTX_VALUES) == {c.name for c in AssetCtx.__table__.columns} - keys


def test_parse_asset_ctx_nullable_fields():
    msg = asset_ctx_msg(premium=None, impactPxs=None)
    del msg["data"]["ctx"]["midPx"]
    [rec] = parse_message(msg, NO_GRIDS)
    assert (rec.premium, rec.mid_px, rec.impact_bid_px, rec.impact_ask_px) == (None, None, None, None)
    assert rec.oracle_px == 6_048_360_000_000 and rec.funding == 3_147_600


def test_parse_asset_ctx_rejects_float_noise_beyond_scale():
    with pytest.raises(ValueError):
        parse_message(asset_ctx_msg(oraclePx="1.000000001"), NO_GRIDS)


@pytest.mark.parametrize("field", ["oraclePx", "markPx", "openInterest"])
def test_parse_asset_ctx_rejects_negative(field):
    with pytest.raises(ValueError):
        parse_message(asset_ctx_msg(**{field: "-1.0"}), NO_GRIDS)


@pytest.mark.parametrize("field", ["oraclePx", "markPx", "openInterest", "funding"])
def test_parse_asset_ctx_rejects_null_where_the_column_takes_none(field):
    with pytest.raises(ValueError, match="is null"):
        parse_message(asset_ctx_msg(**{field: None}), NO_GRIDS)


def test_parse_asset_ctx_open_interest_float_noise():
    [rec] = parse_message(asset_ctx_msg(openInterest="4393528.5400000019"), NO_GRIDS)
    assert rec.open_interest == 439_352_854_000_000


def test_parse_asset_ctx_open_interest_follows_the_size_grid_not_the_price_grid(caplog):
    """3619.86715 has 5 decimals: valid for szDecimals 5, but off the 5-significant-figure price grid."""
    from research.marketdata import parsers
    grids = {"BTC": Grid(5, False)}
    parsers._warned.clear()
    with caplog.at_level(logging.WARNING, logger="research.marketdata.parsers"):
        [rec] = parse_message(asset_ctx_msg(openInterest="3619.86715"), grids)
    assert rec.open_interest == 361_986_715_000
    assert not caplog.records


def test_parse_asset_ctx_open_interest_float_noise_with_a_grid(caplog):
    from research.marketdata import parsers
    parsers._warned.clear()
    with caplog.at_level(logging.WARNING, logger="research.marketdata.parsers"):
        [rec] = parse_message(asset_ctx_msg(openInterest="3619.8671500000002"), {"BTC": Grid(5, False)})
    assert rec.open_interest == 361_986_715_000
    assert any("float noise" in r.getMessage() for r in caplog.records)


def test_parse_asset_ctx_snaps_float_noise_in_prices_and_rates():
    [rec] = parse_message(asset_ctx_msg(oraclePx="60483.600000000006", markPx="60445.99999999999",
                                        funding="0.0000031476000000000001", premium="-0.000638189499999999"), NO_GRIDS)
    assert (rec.oracle_px, rec.mark_px, rec.funding, rec.premium) == (6_048_360_000_000, 6_044_600_000_000,
                                                                      3_147_600, -638_189_500)


@pytest.mark.parametrize("field, value", [("openInterest", "1.000000015"), ("oraclePx", "1.000000015"),
                                          ("funding", "0.0000031476005")])
def test_parse_asset_ctx_rejects_values_beyond_float_noise(field, value):
    with pytest.raises(ValueError):
        parse_message(asset_ctx_msg(**{field: value}), NO_GRIDS)
