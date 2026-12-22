import argparse
import csv
from datetime import UTC, datetime

import pytest
import requests

from research.basis import screen_cli
from research.basis.calendar import HOUR_MS, weekends
from research.basis.screen_cli import add_screen_parser, leg_coverage

H = HOUR_MS


def parse(argv):
    p = argparse.ArgumentParser()
    add_screen_parser(p.add_subparsers(dest="command", required=True))
    return p.parse_args(["screen"] + argv)


class FakeClient:
    """Two live dexes each listing SP500 (xyz) / US500 (mkts), plus a one-dex ticker."""
    def perp_dexs(self):
        return [None, {"name": "xyz"}, {"name": "mkts"}]

    def meta_and_asset_ctxs(self, dex):
        if dex == "xyz":
            return [{"universe": [{"name": "xyz:SP500", "szDecimals": 3}, {"name": "xyz:LONER", "szDecimals": 1}]},
                    [{"dayNtlVlm": "1e8", "openInterest": "1", "markPx": "7700"},
                     {"dayNtlVlm": "1e6", "openInterest": "1", "markPx": "10"}]]
        return [{"universe": [{"name": "mkts:US500", "szDecimals": 2}]},
                [{"dayNtlVlm": "1e7", "openInterest": "1", "markPx": "770"}]]


class FakeSource:
    def __init__(self, rows):
        self.rows, self.asked = rows, []

    def candles(self, market, start_ms, end_ms):
        self.asked.append(market.name)
        return self.rows[market.name]


@pytest.fixture
def run_screen(monkeypatch):
    """screen_cli.run_screen with the API client, the candle source and the wall clock replaced."""
    def run(args, client, source, at=datetime(2026, 9, 25, tzinfo=UTC)):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return at

        monkeypatch.setattr(screen_cli, "HyperliquidMarketClient", lambda **options: client)
        monkeypatch.setattr(screen_cli, "_default_source", lambda args, client: source)
        monkeypatch.setattr(screen_cli, "datetime", Clock)
        return screen_cli.run_screen(args)

    return run


def test_screen_end_to_end_with_fakes_writes_the_report_and_ranks_the_pair(tmp_path, build_rows, run_screen):
    start = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000)
    end = int(datetime(2026, 4, 1, tzinfo=UTC).timestamp() * 1000)
    wks = weekends(start, end)
    pts = {}
    for wk in wks:
        off = (wk.reopen_ms + H) - wk.anchor_ms
        pts[wk.anchor_ms + H] = pts[wk.anchor_ms + 2 * H] = 30.0
        pts[wk.anchor_ms + off] = 5.0
    a, b = build_rows(start, end, lambda t: pts.get(t, 0.5), base=7700.0, b_div=10.0)
    src = FakeSource({"xyz:SP500": a, "mkts:US500": b})

    args = parse(["--start", "2026-01-01", "--end", "2026-04-01", "--source", "api", "--min-windows", "5",
                  "--min-window-notional-usd", "1", "--out-dir", str(tmp_path)])
    now = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)
    summary = run_screen(args, client=FakeClient(), source=src, at=now)

    assert sorted(src.asked) == ["mkts:US500", "xyz:SP500"]            # LONER (one dex) was never fetched
    out = tmp_path / "20260925T120000Z"
    assert out.is_dir() and summary["out_dir"].endswith("20260925T120000Z")
    pairs = list(csv.DictReader((out / "pairs.csv").read_text().splitlines()))
    assert len(pairs) == 1
    p = pairs[0]
    assert (p["name_a"], p["name_b"]) == ("mkts:US500", "xyz:SP500")   # lexicographic canonical order
    # Equal bar counts -> the reference leg is chosen by name, so mkts:US500 is the reference (scale 1.0)
    # and xyz:SP500, quoted 10x higher, gets scale 0.1. Only the RELATIVE scale matters for the gap.
    assert (float(p["scale_a"]), float(p["scale_b"])) == (1.0, 0.1)
    assert p["rank"] == "1"
    assert abs(float(p["median_net_bps"]) - 21.0) < 0.01              # planted +30 -> +5 gap, 4 bps fees
    assert p["live_now"] == "True" and p["edge_supported"] == "True"
    for name in ("monthly.csv", "legs.csv", "surface.csv", "rejected.csv", "candles/xyz_SP500.csv", "candles/mkts_US500.csv"):
        assert (out / name).exists(), name


def test_defaults_match_the_spec():
    a = parse(["--start", "2026-01-01", "--end", "2026-02-01"])
    assert (a.universe, a.source, a.confirm_db_write, a.fee_bps, a.slippage_bps, a.entry_hour,
            a.exit_after_reopen_hours, a.min_windows, a.no_lag, a.interval) == (
        "all", "api", False, 1.0, 0.0, 1, 1, 12, False, "1h")


def test_interval_other_than_1h_is_a_hard_error():
    with pytest.raises(SystemExit):
        parse(["--start", "2026-01-01", "--end", "2026-02-01", "--interval", "15m"])


class OneDexClient:
    """Every ticker is listed on a single dex only -> no candidate pairs at all."""
    def __init__(self):
        self.calls = 0

    def perp_dexs(self):
        self.calls += 1
        return [None, {"name": "xyz"}]

    def meta_and_asset_ctxs(self, dex):
        return [{"universe": [{"name": "xyz:SP500", "szDecimals": 3}]}, [{"dayNtlVlm": "1e8", "openInterest": "1", "markPx": "7700"}]]


def test_an_empty_candidate_universe_still_writes_a_valid_empty_report(tmp_path, run_screen):
    args = parse(["--start", "2026-01-01", "--end", "2026-04-01", "--source", "api", "--out-dir", str(tmp_path)])
    src = FakeSource({})
    summary = run_screen(args, client=OneDexClient(), source=src)
    out = tmp_path / "20260925T000000Z"
    assert summary["pairs_screened"] == 0 and summary["pairs_ranked"] == 0 and src.asked == []
    assert list(csv.DictReader((out / "pairs.csv").read_text().splitlines())) == []
    assert (out / "pairs.csv").read_text().startswith("rank,edge_supported")   # header still present
    assert (out / "DISCLAIMER.txt").exists()


def test_a_missing_fills_csv_fails_before_any_network_call(tmp_path, run_screen):
    client = OneDexClient()
    args = parse(["--start", "2026-01-01", "--end", "2026-04-01", "--source", "api",
                  "--fills-csv", str(tmp_path / "nope.csv"), "--out-dir", str(tmp_path)])
    with pytest.raises(FileNotFoundError):
        run_screen(args, client=client, source=FakeSource({}))
    assert client.calls == 0


def test_source_db_requires_explicit_confirmation_and_makes_no_network_call(tmp_path, run_screen):
    client = OneDexClient()
    args = parse(["--start", "2026-01-01", "--end", "2026-04-01", "--source", "db", "--out-dir", str(tmp_path)])
    with pytest.raises(SystemExit, match="confirm-db-write"):
        run_screen(args, client=client, source=FakeSource({}))
    assert client.calls == 0


def test_leg_coverage_flags_history_cut_off_by_the_api_retention_window():
    rows = [{"server_time": 1_000 * H + i * H} for i in range(5000)]
    c = leg_coverage(rows, start_ms=0)
    assert c["retention_limited"] is True and c["n_bars"] == 5000
    assert leg_coverage(rows, start_ms=1_000 * H)["retention_limited"] is False     # starts where it was asked to
    assert leg_coverage(rows[:100], 0)["retention_limited"] is False                # a short history is a young market
    assert leg_coverage([], 0) == {"n_bars": 0, "first_bar_utc": None, "last_bar_utc": None,
                                   "retention_limited": False, "error": None}


def test_stale_thin_prints_do_not_break_scale_detection(tmp_path, build_rows, run_screen):
    import random
    start = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000)
    end = int(datetime(2026, 4, 1, tzinfo=UTC).timestamp() * 1000)
    a, b = build_rows(start, end, lambda t: 0.5, base=7700.0, b_div=10.0)
    rng = random.Random(3)
    for i, row in enumerate(b):
        if i % 3 == 0:                                   # a stale last print on the thin venue: wild price, tiny volume
            for k in ("open", "high", "low", "close"):
                row[k] *= 1 + rng.uniform(-0.05, 0.05)
            row["volume"] = 0.001
    args = parse(["--start", "2026-01-01", "--end", "2026-04-01", "--out-dir", str(tmp_path)])
    summary = run_screen(args, client=FakeClient(), source=FakeSource({"xyz:SP500": a, "mkts:US500": b}))
    assert summary["pairs_screened"] == 1 and summary["rejected_count"] == 0


def test_leg_coverage_flags_cut_off_history_even_with_few_bars_and_a_past_end():
    now = 20_000 * H
    cutoff = now - 5_000 * H                                            # the API's rolling retention edge
    rows = [{"server_time": cutoff + 12 * H + i * H} for i in range(301)]   # few bars, first one just after the cutoff
    assert leg_coverage(rows, start_ms=cutoff - 1_500 * H, now_ms=now)["retention_limited"] is True
    young = [{"server_time": now - 900 * H + i * H} for i in range(300)]    # listed recently, nowhere near the cutoff
    assert leg_coverage(young, start_ms=cutoff - 1_500 * H, now_ms=now)["retention_limited"] is False
    assert leg_coverage(rows, start_ms=cutoff + 12 * H, now_ms=now)["retention_limited"] is False   # starts where asked


class FlakySource(FakeSource):
    def candles(self, market, start_ms, end_ms):
        if market.name == "mkts:US500":
            raise requests.ConnectionError("connection reset")
        return super().candles(market, start_ms, end_ms)


def test_one_failing_market_is_recorded_and_the_run_still_writes_its_report(tmp_path, build_rows, run_screen):
    start = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000)
    end = int(datetime(2026, 4, 1, tzinfo=UTC).timestamp() * 1000)
    a, b = build_rows(start, end, lambda t: 0.5, base=7700.0, b_div=10.0)
    args = parse(["--start", "2026-01-01", "--end", "2026-04-01", "--out-dir", str(tmp_path)])
    summary = run_screen(args, client=FakeClient(), source=FlakySource({"xyz:SP500": a, "mkts:US500": b}))
    out = tmp_path / "20260925T000000Z"
    assert summary["pairs_screened"] == 0
    assert "ConnectionError" in summary["fetch_errors"]["mkts:US500"]
    legs = {row["name"]: row for row in csv.DictReader((out / "legs.csv").read_text().splitlines())}
    assert "ConnectionError" in legs["mkts:US500"]["error"] and legs["xyz:SP500"]["error"] == ""
    assert (out / "pairs.csv").exists() and (out / "summary.json").exists()


def test_only_restricts_the_run_to_the_named_underlyings_using_aliases(tmp_path, run_screen):
    src = FakeSource({"xyz:SP500": [], "mkts:US500": []})
    args = parse(["--start", "2026-01-01", "--end", "2026-04-01", "--only", "us500", "--out-dir", str(tmp_path)])
    run_screen(args, client=FakeClient(), source=src)
    assert sorted(src.asked) == ["mkts:US500", "xyz:SP500"]      # US500 and SP500 are aliases; LONER is excluded


def test_only_with_an_unknown_name_fetches_nothing(tmp_path, run_screen):
    src = FakeSource({})
    args = parse(["--start", "2026-01-01", "--end", "2026-04-01", "--only", "NOPE", "--out-dir", str(tmp_path)])
    run_screen(args, client=FakeClient(), source=src)
    assert src.asked == []
