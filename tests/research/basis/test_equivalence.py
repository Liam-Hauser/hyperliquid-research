import math
import random

from research.basis.equivalence import (detect_scale, group_markets, underlying_key)
from research.basis.universe import MarketInfo

H = 3_600_000


def walk(seed, n=200, start=7700.0, vol=0.002):
    rng = random.Random(seed)
    p, out = start, {}
    for i in range(n):
        p *= 1 + rng.gauss(0, vol)
        out[i * H] = p
    return out


def mk(name):
    dex, ticker = name.split(":")
    return MarketInfo(dex, ticker, name, False, True, 1e6, 1e6, 1.0, 2)


def test_scale_ten_when_leg_is_quoted_at_a_tenth_and_returns_track():
    ref = walk(1)
    leg = {t: p / 10 * (1 + 1e-4 * math.sin(t)) for t, p in ref.items()}
    res = detect_scale(ref, leg)
    assert res.ok and res.scale == 10.0 and res.corr > 0.99


def test_scale_one_for_same_level_and_scale_point_one_in_reverse():
    ref = walk(2)
    same = {t: p * (1 + 2e-4 * math.cos(t)) for t, p in ref.items()}
    assert detect_scale(ref, same).scale == 1.0
    small = {t: p / 10 for t, p in ref.items()}
    assert detect_scale(small, ref).scale == 0.1     # ref is the small one; leg must be scaled DOWN


def test_ratio_of_ten_but_uncorrelated_is_rejected_as_low_corr():
    ref = walk(3)
    other = {t: p / 10 for t, p in walk(99).items()}   # independent random walk at 1/10 the level
    res = detect_scale(ref, other)
    assert not res.ok and res.reason == "low_corr"


def test_ratio_that_is_not_a_power_of_ten_is_rejected_as_ratio_off():
    ref = walk(4)
    leg = {t: p / 3.3 for t, p in ref.items()}
    res = detect_scale(ref, leg)
    assert not res.ok and res.reason == "ratio_off"


def test_a_ten_to_twenty_percent_price_difference_like_oil_contract_months_is_rejected():
    ref = walk(5)
    leg = {t: p * 1.15 for t, p in ref.items()}
    assert detect_scale(ref, leg).reason == "ratio_off"


def test_too_little_overlap_is_no_overlap():
    ref = walk(6, n=200)
    leg = {t: p for t, p in list(ref.items())[:30]}
    assert detect_scale(ref, leg).reason == "no_overlap"


def test_underlying_key_uses_aliases_case_insensitively():
    assert underlying_key("SP500") == underlying_key("us500") == underlying_key("USA500") == "SP500"
    assert underlying_key("TSLA") == "TSLA"
    assert underlying_key("cl") == underlying_key("USOIL") == "WTI"


def test_group_markets_links_alias_names_and_records_rejections_explicitly():
    ref = walk(7)
    closes = {
        "xyz:SP500": ref,                                                   # reference: most bars
        "mkts:US500": {t: p / 10 for t, p in list(ref.items())[:150]},      # x10, alias of SP500
        "xyz:CL": ref,                                                      # oil on xyz
        "km:USOIL": {t: p * 1.15 for t, p in ref.items()},                  # different contract month
        "xyz:LONER": ref,                                                   # only on one dex -> no group
    }
    markets = [mk(n) for n in closes]
    groups, rejected = group_markets(markets, closes)
    by = {g.underlying: g for g in groups}
    assert set(by) == {"SP500"}
    legs = {l.name: l.scale for l in by["SP500"].legs}
    assert legs == {"xyz:SP500": 1.0, "mkts:US500": 10.0}
    assert by["SP500"].legs[0].name == "xyz:SP500"           # most bars => reference leg
    # oil: equal bar counts, so the name tie-break makes km:USOIL the reference; xyz:CL (15% away) is rejected
    reasons = {(r.name, r.reason) for r in rejected if r.underlying == "WTI"}
    assert reasons == {("xyz:CL", "ratio_off"), ("km:USOIL", "no_accepted_partner")}
    assert not any(r.name == "xyz:LONER" for r in rejected)   # single-dex tickers are not candidates


def test_an_odd_reference_candidate_does_not_veto_two_consistent_legs():
    base = walk(11)
    closes = {
        "aaa:SP500": {t: p * 3.3 for t, p in base.items()},                     # sorts first, but is the odd one out
        "mkts:SP500": dict(base),
        "xyz:SP500": {t: p * (1 + 1e-4 * math.sin(t)) for t, p in base.items()},
    }
    groups, rejected = group_markets([mk(n) for n in closes], closes)
    [g] = groups
    assert [leg.name for leg in g.legs] == ["mkts:SP500", "xyz:SP500"]          # the two that agree; tie -> name
    assert {(r.name, r.reason) for r in rejected} == {("aaa:SP500", "ratio_off")}


def test_a_zero_close_does_not_crash_scale_detection():
    ref = walk(12)
    leg = dict(ref)
    leg[5 * H] = 0.0
    assert detect_scale(ref, leg).ok


def test_a_zero_close_in_the_reference_leg_does_not_crash_either():
    leg = walk(13)
    ref = dict(leg)
    ref[7 * H] = 0.0
    assert detect_scale(ref, leg).ok
