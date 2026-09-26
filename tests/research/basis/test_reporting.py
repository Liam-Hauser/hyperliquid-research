import csv
import json

from research.basis.equivalence import Group, GroupLeg, Rejection
from research.basis.reporting import DISCLAIMER, write_screen_report
from research.basis.screener import ScreenConfig, rank_results, screen_pair


def test_report_files_disclaimer_placement_and_parseable_csvs(tmp_path, build_rows):
    from research.basis.calendar import weekends
    start, end = 1_767_225_600_000, 1_775_000_000_000
    wks = weekends(start, end)
    a, b = build_rows(start, end, lambda t: 0.5)
    cfg = ScreenConfig(start_ms=start, end_ms=end, bootstrap_b=50, min_windows=2, min_window_notional_usd=1.0)
    res = screen_pair("a:X", "b:X", 1.0, 1.0, a, b, cfg, wks)
    ranked = rank_results([res])
    out = str(tmp_path / "run")
    summary = write_screen_report(out, [res], ranked, [Group("X", (GroupLeg("a:X", 1.0), GroupLeg("b:X", 1.0)))],
                                  [Rejection("c:X", "X", "ratio_off")], cfg, "2026-09-25T00:00:00+00:00",
                                  calibration_rows=[{"name_a": "a:X", "name_b": "b:X", "anchor_utc": "t",
                                                     "screener_net_bps": 1.0, "owner_net_bps": 2.0, "owner_n_fills": 3}])
    for name in ("pairs.csv", "windows.csv", "gap_paths.csv", "surface.csv", "rejected.csv", "calibration.csv",
                 "summary.json", "DISCLAIMER.txt"):
        assert (tmp_path / "run" / name).exists(), name
    assert json.loads((tmp_path / "run" / "summary.json").read_text())["disclaimer"] == DISCLAIMER
    assert (tmp_path / "run" / "DISCLAIMER.txt").read_text().strip() == DISCLAIMER
    for csv_name in ("pairs.csv", "windows.csv", "gap_paths.csv", "surface.csv", "rejected.csv"):
        text = (tmp_path / "run" / csv_name).read_text()
        assert DISCLAIMER not in text and not text.lstrip().startswith("#")   # no comment rows
        rows = list(csv.DictReader(text.splitlines()))
        assert rows, csv_name
    pairs = list(csv.DictReader((tmp_path / "run" / "pairs.csv").read_text().splitlines()))
    assert pairs[0]["name_a"] == "a:X" and pairs[0]["rank"] == "1"
    assert summary["pairs_screened"] == 1 and summary["pairs_ranked"] == 1


def test_report_writes_monthly_legs_and_the_candle_snapshots(tmp_path, build_rows):
    from research.basis.calendar import weekends
    start, end = 1_767_225_600_000, 1_775_000_000_000
    a, b = build_rows(start, end, lambda t: 0.5)
    cfg = ScreenConfig(start_ms=start, end_ms=end, bootstrap_b=50, min_windows=2, min_window_notional_usd=1.0)
    res = screen_pair("a:X", "b:X", 1.0, 1.0, a, b, cfg, weekends(start, end))
    res.live_now = True
    cov = {"a:X": {"n_bars": len(a), "first_bar_utc": "2026-01-01 00:00", "last_bar_utc": "2026-03-31 00:00",
                   "retention_limited": True}}
    summary = write_screen_report(str(tmp_path / "r"), [res], rank_results([res]), [], [], cfg, "t",
                                  coverage=cov, candles={"a:X": a[:3]})
    out = tmp_path / "r"
    monthly = list(csv.DictReader((out / "monthly.csv").read_text().splitlines()))
    assert {m["month"] for m in monthly} == {"2026-01", "2026-02", "2026-03"}
    pairs = list(csv.DictReader((out / "pairs.csv").read_text().splitlines()))
    assert pairs[0]["live_now"] == "True" and float(pairs[0]["net_at_slip_1"]) == float(pairs[0]["net_at_slip_0"]) - 4.0
    assert "n_paired" in pairs[0] and "edge_supported" in pairs[0]
    legs = list(csv.DictReader((out / "legs.csv").read_text().splitlines()))
    assert legs[0]["name"] == "a:X" and legs[0]["retention_limited"] == "True"
    snap = list(csv.DictReader((out / "candles" / "a_X.csv").read_text().splitlines()))
    assert len(snap) == 3 and snap[0]["server_time"] == str(a[0]["server_time"])
    windows = list(csv.DictReader((out / "windows.csv").read_text().splitlines()))
    assert {"scale_a", "scale_b", "touches_holiday"} <= set(windows[0])
    assert summary["legs_with_retention_limited_history"] == ["a:X"]
