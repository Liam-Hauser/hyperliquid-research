import pytest

from research.basis.calendar import HOUR_MS, Weekend
from research.basis.calibration import fills_weekend_bps, load_fills_csv

H = HOUR_MS


def fill(t, coin, direction, px, sz, pnl=0.0, fee=0.0):
    return {"time": t, "coin": coin, "dir": direction, "px": px, "sz": sz, "closedPnl": pnl, "fee": fee}


def test_fills_weekend_bps_is_net_over_one_leg_opened_notional():
    wk = Weekend(anchor_ms=1_000 * H, reopen_ms=1_049 * H, cash_open_ms=1_064 * H)
    fills = [
        fill(wk.anchor_ms + 2 * H, "km:US500", "Open Short", 100.0, 10.0, fee=0.1),   # opened 1,000
        fill(wk.anchor_ms + 3 * H, "cash:USA500", "Open Long", 100.0, 10.0, fee=0.1),  # opened 1,000
        fill(wk.reopen_ms, "km:US500", "Close Short", 99.0, 10.0, pnl=10.0, fee=0.1),  # gross +10
        fill(wk.reopen_ms, "cash:USA500", "Close Long", 100.5, 10.0, pnl=5.0, fee=0.1),  # gross +5
        fill(wk.anchor_ms + 3 * H, "xyz:OTHER", "Open Long", 1.0, 1.0),               # other coin: ignored
        fill(wk.anchor_ms - 30 * H, "km:US500", "Open Long", 100.0, 10.0),            # Thursday: before the window, ignored
    ]
    out = fills_weekend_bps(fills, {"km:US500", "cash:USA500"}, [wk])
    # net = (10 + 5) - 0.4 fees = 14.6 ; one-leg opened = 2,000 / 2 = 1,000 -> 146 bps
    assert out[wk.anchor_ms]["net_bps"] == pytest.approx(146.0)
    assert out[wk.anchor_ms]["n_fills"] == 4


def test_fills_weekend_bps_skips_weekends_without_opens():
    wk = Weekend(1_000 * H, 1_049 * H, 1_064 * H)
    assert fills_weekend_bps([], {"a"}, [wk]) == {}


def test_load_fills_csv_parses_types(tmp_path):
    p = tmp_path / "fills.csv"
    p.write_text("time_utc,time,coin,dir,side,px,sz,closedPnl,fee\n"
                 "x,1768076337856,km:US500,Open Short,A,660.9,1.5,0.0,0.05\n", encoding="utf-8")
    [row] = load_fills_csv(str(p))
    assert row == {"time": 1768076337856, "coin": "km:US500", "dir": "Open Short", "px": 660.9,
                   "sz": 1.5, "closedPnl": 0.0, "fee": 0.05}


def test_friday_daytime_opens_count_because_their_closes_land_in_the_weekend():
    wk = Weekend(anchor_ms=1_000 * H, reopen_ms=1_049 * H, cash_open_ms=1_064 * H)
    fills = [
        fill(wk.anchor_ms - 10 * H, "km:US500", "Open Short", 100.0, 10.0),       # Friday morning: counted
        fill(wk.anchor_ms + 1 * H, "cash:USA500", "Open Long", 100.0, 10.0),
        fill(wk.reopen_ms, "km:US500", "Close Short", 99.0, 10.0, pnl=10.0),
    ]
    out = fills_weekend_bps(fills, {"km:US500", "cash:USA500"}, [wk])
    assert out[wk.anchor_ms]["n_fills"] == 3
    assert out[wk.anchor_ms]["one_leg_opened_usd"] == pytest.approx(1_000.0)


def test_a_weekend_with_opens_on_only_one_leg_of_the_pair_is_skipped_not_reported_as_basis_pnl():
    wk = Weekend(anchor_ms=1_000 * H, reopen_ms=1_049 * H, cash_open_ms=1_064 * H)
    fills = [
        fill(wk.anchor_ms + 2 * H, "km:US500", "Open Short", 100.0, 10.0),      # only km was opened: a directional bet here
        fill(wk.reopen_ms, "km:US500", "Close Short", 99.0, 10.0, pnl=10.0),
    ]
    assert fills_weekend_bps(fills, {"km:US500", "xyz:SP500"}, [wk]) == {}       # the owner hedged with cash, not xyz
    fills.append(fill(wk.anchor_ms + 3 * H, "xyz:SP500", "Open Long", 100.0, 10.0))
    assert wk.anchor_ms in fills_weekend_bps(fills, {"km:US500", "xyz:SP500"}, [wk])
