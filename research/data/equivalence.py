"""Group markets that are the same underlying and detect each leg's price scale.

Candidates come from identical tickers across dexes or a small curated alias
set; the NUMERIC checks decide. A leg is accepted only if its price is a clean
power-of-ten multiple of the reference leg's AND their hourly log-returns are
strongly correlated. Everything rejected is returned with a reason -- nothing is
silently dropped or included. Oil legs on different contract months are
expected to be rejected (their prices differ by 10-20%)."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise

from research.data.candle_fetch import INTERVAL_MS as _INTERVAL_MS_BY_KEY
from research.data.universe import MarketInfo

INTERVAL_MS = _INTERVAL_MS_BY_KEY["1h"]  # this module (like the rest of Phase A) is 1h-only

ALIASES: dict[str, set[str]] = {
    "SP500": {"SP500", "US500", "USA500"},
    "WTI": {"CL", "OIL", "USOIL", "WTI", "WTIOIL"},
    "NDX100": {"XYZ100", "USA100"},
}
_CANONICAL = {t: canon for canon, ts in ALIASES.items() for t in ts}


def underlying_key(ticker: str) -> str:
    t = ticker.upper()
    return _CANONICAL.get(t, t)


@dataclass(frozen=True)
class ScaleResult:
    ok: bool
    scale: float | None       # None when not ok
    reason: str | None        # "no_overlap" | "ratio_off" | "low_corr" when not ok
    n_overlap: int
    median_ratio: float | None
    corr: float | None


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 2:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / math.sqrt(sxx * syy)


def detect_scale(ref: dict[int, float], leg: dict[int, float], min_overlap: int = 48,
                 ratio_tol: float = 0.03, min_corr: float = 0.90) -> ScaleResult:
    """`ref`/`leg` map bar open time -> close. Returns the scale s such that
    leg_price * s is comparable to ref_price (s = 10^k)."""
    # a non-positive close is bad data (it would divide by zero); drop such bars rather than crash the run
    ref = {t: p for t, p in ref.items() if p > 0}
    leg = {t: p for t, p in leg.items() if p > 0}
    times = sorted(set(ref) & set(leg))
    if len(times) < min_overlap:
        return ScaleResult(False, None, "no_overlap", len(times), None, None)
    ratios = sorted(ref[t] / leg[t] for t in times)
    med = ratios[len(ratios) // 2] if len(ratios) % 2 else (ratios[len(ratios) // 2 - 1] + ratios[len(ratios) // 2]) / 2
    if med <= 0:
        return ScaleResult(False, None, "ratio_off", len(times), med, None)
    k = round(math.log10(med))
    scale = 10.0 ** k
    if abs(med / scale - 1.0) > ratio_tol:
        return ScaleResult(False, None, "ratio_off", len(times), med, None)
    xs, ys = [], []
    for t0, t1 in pairwise(times):
        if t1 - t0 == INTERVAL_MS:
            xs.append(math.log(ref[t1] / ref[t0]))
            ys.append(math.log(leg[t1] / leg[t0]))
    corr = _pearson(xs, ys)
    if corr is None or corr < min_corr:
        return ScaleResult(False, None, "low_corr", len(times), med, corr)
    return ScaleResult(True, scale, None, len(times), med, corr)


@dataclass(frozen=True)
class GroupLeg:
    name: str
    scale: float


@dataclass(frozen=True)
class Group:
    underlying: str
    legs: tuple[GroupLeg, ...]      # legs[0] is the reference leg (scale 1.0)


@dataclass(frozen=True)
class Rejection:
    name: str
    underlying: str
    reason: str


def group_markets(markets: list[MarketInfo], closes_by_name: dict[str, dict[int, float]],
                  min_overlap: int = 48) -> tuple[list[Group], list[Rejection]]:
    """Candidate groups = the same underlying key on two or more dexes. The reference leg is the
    candidate that the MOST other legs agree with (so one odd leg cannot veto two consistent ones);
    ties go to the leg with the most bars, then the lexicographically smallest name."""
    by_key: dict[str, list[MarketInfo]] = defaultdict(list)
    for m in markets:
        by_key[underlying_key(m.ticker)].append(m)
    groups: list[Group] = []
    rejected: list[Rejection] = []
    for key, members in sorted(by_key.items()):
        if len({m.dex for m in members}) < 2:
            continue
        candidates = []
        for cand in members:
            results = {m.name: detect_scale(closes_by_name.get(cand.name, {}), closes_by_name.get(m.name, {}),
                                            min_overlap=min_overlap)
                       for m in members if m.name != cand.name}
            n_ok = sum(1 for r in results.values() if r.ok)
            rank = (-n_ok, -len(closes_by_name.get(cand.name, {})), cand.name)
            candidates.append((rank, cand, results))
        _, ref, results = min(candidates, key=lambda candidate: candidate[0])
        legs = [GroupLeg(ref.name, 1.0)]
        for m in sorted(members, key=lambda x: x.name):
            if m.name == ref.name:
                continue
            res = results[m.name]
            if res.scale is not None:
                legs.append(GroupLeg(m.name, res.scale))
            else:
                rejected.append(Rejection(m.name, key, res.reason or "rejected"))
        if len(legs) >= 2:
            groups.append(Group(key, tuple(legs)))
        else:
            rejected.append(Rejection(ref.name, key, "no_accepted_partner"))
    return groups, rejected
