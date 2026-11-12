import pytest

from research.marketdata.parsers import (
    DATA_CHANNELS,
    BboRecord,
    HyperliquidWsError,
    TradeRecord,
    parse_message,
)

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
    (record,) = parse_message(BBO_MSG)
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
    (record,) = parse_message(msg)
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

    first_rec, second_rec = parse_message(msg)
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
    assert parse_message({"channel": "subscriptionResponse", "data": {"method": "subscribe"}}) == []
    assert parse_message({"channel": "pong"}) == []


def test_error_channel_raises():
    with pytest.raises(HyperliquidWsError, match="Invalid subscription"):
        parse_message({"channel": "error", "data": "Invalid subscription"})


def test_data_channels():
    assert DATA_CHANNELS == ("bbo", "trades")


from research.marketdata.parsers import parse_book_top  # noqa: E402


def _l2(bids, asks, coin="para:CRWD", time=1_700):
    return {"channel": "l2Book", "data": {"coin": coin, "time": time, "levels": [bids, asks]}}


def test_book_top_takes_first_level_of_each_side():
    msg = _l2([{"px": "224.2", "sz": "1.5", "n": 2}, {"px": "224.0", "sz": "9", "n": 1}],
              [{"px": "231.03", "sz": "0.25", "n": 1}])
    rec = parse_book_top(msg)
    assert rec == BboRecord("para:CRWD", 1_700, 22_420_000_000, 150_000_000, 2,
                            23_103_000_000, 25_000_000, 1)


def test_book_top_empty_side_is_none():
    rec = parse_book_top(_l2([], [{"px": "1", "sz": "1", "n": 1}]))
    assert (rec.bid_px, rec.bid_sz, rec.bid_n) == (None, None, None)
    assert rec.ask_px == 100_000_000


def test_book_top_ignores_other_channels_and_parse_message_ignores_l2book():
    assert parse_book_top({"channel": "bbo", "data": {}}) is None
    assert parse_message(_l2([], [])) == []


def test_bbo_with_exchange_float_noise_in_a_size_is_recovered_and_warned_once(caplog):
    import logging

    from research.marketdata import parsers
    parsers._noise_warned.clear()
    msg = {"channel": "bbo", "data": {"coin": "W", "time": 5, "bbo": [
        {"px": "0.0207", "sz": "1289066.8999999999", "n": 12}, {"px": "0.0208", "sz": "50.0", "n": 1}]}}
    with caplog.at_level(logging.WARNING):
        (rec,) = parse_message(msg)
        parse_message(msg)
    assert rec.bid_sz == 128_906_690_000_000
    warnings = [r.getMessage() for r in caplog.records if "float noise" in r.getMessage()]
    assert len(warnings) == 1 and "W" in warnings[0] and "1289066.8999999999" in warnings[0]
