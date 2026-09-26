from datetime import datetime, timezone

from research.basis.calendar import HOUR_MS, NY, placebo_anchor_ms, weekends


def utc_ms(y, m, d, h=0, mi=0):
    return int(datetime(y, m, d, h, mi, tzinfo=timezone.utc).timestamp() * 1000)


def test_winter_weekend_is_utc_offset_by_est():
    # Fri 2026-01-16 17:00 EST = 22:00 UTC; Sun 2026-01-18 18:00 EST = 23:00 UTC; Mon 09:30 EST = 14:30 UTC
    [wk] = weekends(utc_ms(2026, 1, 16), utc_ms(2026, 1, 20))
    assert wk.anchor_ms == utc_ms(2026, 1, 16, 22)
    assert wk.reopen_ms == utc_ms(2026, 1, 18, 23)
    assert wk.cash_open_ms == utc_ms(2026, 1, 19, 14, 30)


def test_summer_weekend_is_utc_offset_by_edt():
    # Fri 2026-06-12 17:00 EDT = 21:00 UTC; Sun 18:00 EDT = 22:00 UTC; Mon 09:30 EDT = 13:30 UTC
    [wk] = weekends(utc_ms(2026, 6, 12), utc_ms(2026, 6, 16))
    assert wk.anchor_ms == utc_ms(2026, 6, 12, 21)
    assert wk.reopen_ms == utc_ms(2026, 6, 14, 22)
    assert wk.cash_open_ms == utc_ms(2026, 6, 15, 13, 30)


def test_elapsed_hours_change_across_dst_but_ny_wall_time_does_not():
    # Spring forward on Sun 2026-03-08: Fri 17:00 EST -> Sun 18:00 EDT is only 48 elapsed hours.
    [spring] = weekends(utc_ms(2026, 3, 6), utc_ms(2026, 3, 10))
    assert (spring.reopen_ms - spring.anchor_ms) // HOUR_MS == 48
    # Normal weekend: 49 elapsed hours.
    [normal] = weekends(utc_ms(2026, 3, 13), utc_ms(2026, 3, 17))
    assert (normal.reopen_ms - normal.anchor_ms) // HOUR_MS == 49
    # Fall back on Sun 2026-11-01: 50 elapsed hours.
    [fall] = weekends(utc_ms(2026, 10, 30), utc_ms(2026, 11, 3))
    assert (fall.reopen_ms - fall.anchor_ms) // HOUR_MS == 50
    for wk in (spring, normal, fall):
        a = datetime.fromtimestamp(wk.anchor_ms / 1000, tz=NY)
        r = datetime.fromtimestamp(wk.reopen_ms / 1000, tz=NY)
        assert (a.weekday(), a.hour) == (4, 17)   # Friday 17:00 ET
        assert (r.weekday(), r.hour) == (6, 18)   # Sunday 18:00 ET


def test_weekends_only_returns_whole_weekends_inside_the_range():
    # Range starts after the Friday anchor -> that weekend is excluded; ends before the second's cash open.
    out = weekends(utc_ms(2026, 1, 17), utc_ms(2026, 1, 30))
    assert len(out) == 1
    assert datetime.fromtimestamp(out[0].anchor_ms / 1000, tz=NY).day == 23


def test_weekends_are_sorted_and_one_per_friday():
    out = weekends(utc_ms(2026, 1, 1), utc_ms(2026, 2, 1))
    assert [w.anchor_ms for w in out] == sorted(w.anchor_ms for w in out)
    assert len(out) == 4  # Fridays Jan 2, 9, 16, 23; Jan 30's Monday cash open (Feb 2) is after the range end


def test_placebo_anchor_is_the_following_tuesday_1700_et():
    [wk] = weekends(utc_ms(2026, 1, 16), utc_ms(2026, 1, 20))
    p = datetime.fromtimestamp(placebo_anchor_ms(wk) / 1000, tz=NY)
    assert (p.year, p.month, p.day, p.weekday(), p.hour) == (2026, 1, 20, 1, 17)


def test_weekends_include_both_boundary_instants_exactly():
    [wk] = weekends(utc_ms(2026, 1, 16), utc_ms(2026, 1, 20))
    assert weekends(wk.anchor_ms, wk.cash_open_ms) == [wk]           # both ends inclusive
    assert weekends(wk.anchor_ms + 1, wk.cash_open_ms) == []         # starts after the anchor
    assert weekends(wk.anchor_ms, wk.cash_open_ms - 1) == []         # ends before the cash open


def test_weekend_touches_holiday_for_a_monday_or_a_friday_holiday():
    from research.basis.calendar import weekend_touches_holiday
    [mlk] = weekends(utc_ms(2026, 1, 16), utc_ms(2026, 1, 20))       # Monday 2026-01-19 is MLK Day
    [good_friday] = weekends(utc_ms(2026, 4, 3), utc_ms(2026, 4, 7))  # Friday 2026-04-03
    [labor] = weekends(utc_ms(2026, 9, 4), utc_ms(2026, 9, 8))       # Monday 2026-09-07
    [ordinary] = weekends(utc_ms(2026, 3, 13), utc_ms(2026, 3, 17))
    assert all(weekend_touches_holiday(w) for w in (mlk, good_friday, labor))
    assert weekend_touches_holiday(ordinary) is False
