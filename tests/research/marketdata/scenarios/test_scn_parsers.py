"""Scenario tests: malformed / unusual wire messages (parsers + collector + real ws client)."""

import json
import logging

import pytest

from _scn_fakes import (
    PX,
    TIMEOUT,
    ScriptSocket,
    bbo_msg,
    make_collector,
    real_ws_factory,
    run_with_safety,
    trade,
    trade_msg,
)
from research.marketdata.parsers import parse_message
from research.marketdata.schema import Bbo, Trade
from research.marketdata.units import to_fixed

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
    "px with >8 decimals and a long tail": _bbo_px("1.000000000000000000000000000001"),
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
    "trade missing tid": {"channel": "trades", "data": [{k: v for k, v in trade("BTC", 1, 1).items() if k != "tid"}]},
    "second trade in message is bad": {
        "channel": "trades", "data": [trade("BTC", 1, 1), {**trade("BTC", 1, 2), "px": "NaN"}]},
}


@pytest.mark.parametrize("name", list(BAD_MESSAGES))
def test_bad_message_raises_instead_of_returning_garbage(name):
    """A malformed bbo/trades message raises in the parser (never a partial or garbage record)."""
    with pytest.raises(Exception):  # noqa: B017 - any exception: the ws client logs and drops it
        parse_message(BAD_MESSAGES[name])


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
    assert parse_message({"data": {"coin": "BTC"}}) == []
    assert parse_message({"channel": "l2Book", "data": {}}) == []
    assert parse_message({}) == []


def test_empty_trades_list_yields_nothing():
    """An empty trades payload is valid and produces no records."""
    assert parse_message({"channel": "trades", "data": []}) == []


def test_tid_as_numeric_string_and_huge_values():
    """A tid sent as a numeric string is parsed to int; tid/time beyond 2^63 stay exact Python ints
    (the database then rejects them as poison, see test_scn_writer_db)."""
    msg = {"channel": "trades", "data": [{**trade("BTC", 2**70, 1), "tid": "1110184806898327"}]}
    (rec,) = parse_message(msg)
    assert rec.tid == 1110184806898327 and isinstance(rec.tid, int)
    big = {"channel": "trades", "data": [trade("BTC", 2**64, 2**64)]}
    (rec,) = parse_message(big)
    assert (rec.tid, rec.server_time) == (2**64, 2**64)


@pytest.mark.xfail(strict=True, reason="open question: should a non-integral tid/time (1.5) be "
                   "rejected? int() currently truncates it silently")
def test_fractional_tid_is_rejected():
    """A tid/time sent as a JSON float with a fraction should not be silently truncated."""
    with pytest.raises((ValueError, TypeError)):
        parse_message({"channel": "trades", "data": [{**trade("BTC", 1, 1), "tid": 1.5}]})


@pytest.mark.parametrize("coin", ["xyz:BIRD", "kPEPE", "ÉTH"])
def test_unusual_coin_names_pass_through_unchanged(coin):
    """HIP-3 style, lowercase-prefixed and unicode coin names are kept byte-for-byte."""
    (b,) = parse_message(bbo_msg(coin, 1))
    (t,) = parse_message(trade_msg(coin, 1))
    assert b.coin == coin and t.coin == coin


# -- through the collector and the real ws client -------------------------------------------


def _run_script(raw_packets, coins=("BTC",)):
    """Feed raw packets through the real HyperliquidWsClient into a collector with fakes."""
    holder = {}

    def stop_step():
        holder["collector"].stop()
        return TIMEOUT

    sock = ScriptSocket([*raw_packets, stop_step])
    collector, tracker, writer = make_collector(real_ws_factory([sock]), coins=coins)
    holder["collector"] = collector
    run_with_safety(collector)
    return tracker, writer


def test_bad_packets_are_dropped_and_good_ones_around_them_stored(caplog):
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
        tracker, writer = _run_script(packets)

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


def test_bytes_packet_is_processed():
    """A binary frame (bytes) carrying a valid message is decoded and stored like text."""
    _tracker, writer = _run_script([json.dumps(bbo_msg("BTC", 1)).encode()])
    assert len(writer.of(Bbo.__table__)) == 1


def test_hip3_and_unicode_coins_stored_when_requested():
    """Requested coins with ':' / lowercase prefix / unicode names are routed to their coin ids."""
    coins = ("xyz:BIRD", "kPEPE", "ÉTH")
    _tracker, writer = _run_script([json.dumps(bbo_msg(c, 1)) for c in coins], coins=coins)
    assert [r["coin_id"] for r in writer.of(Bbo.__table__)] == [44, 33, 55]
