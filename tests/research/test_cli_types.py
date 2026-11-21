"""Argparse type factories shared by the collect, export and viewer commands."""
import argparse
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from research.cli_types import csv_list, number, utc_time

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("value, expected", [
    (" BTC , ETH ", ["BTC", "ETH"]),
    ("BTC,,ETH,", ["BTC", "ETH"]),
    ("ETH,BTC,ETH, BTC,SOL", ["ETH", "BTC", "SOL"]),      # duplicates dropped, order kept
    ("xyz:BIRD,kPEPE", ["xyz:BIRD", "kPEPE"]),            # case kept
])
def test_csv_list_strips_dedupes_and_keeps_order(value, expected):
    assert csv_list(what="coins")(value) == expected


@pytest.mark.parametrize("value", ["", " ", ",", " , "])
def test_csv_list_rejects_an_empty_list(value):
    with pytest.raises(argparse.ArgumentTypeError, match="coins"):
        csv_list(what="coins")(value)


def test_csv_list_checks_membership_and_names_every_bad_item():
    parse = csv_list(("bbo", "trades"), "channels")
    assert parse("trades,bbo") == ["trades", "bbo"]
    with pytest.raises(argparse.ArgumentTypeError) as exc:
        parse("bbo,l2Book,BBO")
    assert "l2Book" in str(exc.value) and "BBO" in str(exc.value) and "bbo, trades" in str(exc.value)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "abc", "", "-1", "0", "1e-400", "744.0001"])
def test_number_with_open_lower_and_upper_bound_rejects_bad_values(value):
    with pytest.raises(argparse.ArgumentTypeError):
        number(float, lo=0, hi=744, lo_open=True)(value)


def test_number_accepts_values_inside_the_bounds_and_returns_the_cast_type():
    hours = number(float, lo=0, hi=744, lo_open=True)
    assert hours("744") == 744.0 and hours("0.01") == 0.01
    assert number(float, lo=0)("0") == 0.0                  # closed lower bound
    size = number(int, lo=2)
    assert size("3") == 3 and isinstance(size("3"), int)


@pytest.mark.parametrize("value", ["1.5", "x", "1"])
def test_integer_number_rejects_non_integers_and_values_below_the_bound(value):
    with pytest.raises(argparse.ArgumentTypeError):
        number(int, lo=2)(value)


def test_port_style_range():
    port = number(int, lo=1, hi=65535)
    assert port("65535") == 65535
    for bad in ("0", "65536"):
        with pytest.raises(argparse.ArgumentTypeError):
            port(bad)


def test_utc_time_parses_naive_z_lowercase_z_and_offsets():
    noon = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    for text in ("2026-11-26T12:00", "2026-11-26 12:00Z", "2026-11-26 12:00z", "2026-11-26T13:00+01:00"):
        assert utc_time(text) == noon
    with pytest.raises(argparse.ArgumentTypeError):
        utc_time("next friday")


def test_export_and_viewers_do_not_import_the_collect_command():
    code = ("import sys; import research.marketdata.export, research.marketdata.viewer_cli; "
            "assert 'research.marketdata.collect_cli' not in sys.modules")
    subprocess.run([sys.executable, "-c", code], check=True, cwd=REPO_ROOT, timeout=120)
