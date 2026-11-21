"""Argparse `type=` factories shared by the collect, export and viewer commands."""

from __future__ import annotations

import argparse
import math
from datetime import datetime, timezone
from typing import Callable, Collection

from research.timeutil import parse_time


def csv_list(allowed: Collection[str] | None = None, what: str = "items") -> Callable[[str], list[str]]:
    """Comma-separated names: whitespace stripped, empty items and duplicates dropped, order and case kept.
    With ``allowed``, every item must be one of them."""
    def parse(value: str) -> list[str]:
        items = list(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))
        if not items:
            raise argparse.ArgumentTypeError(f"expected a comma-separated list of {what}")
        bad = [item for item in items if allowed is not None and item not in allowed]
        if bad:
            raise argparse.ArgumentTypeError(f"unsupported {what}: {', '.join(bad)} (supported: {', '.join(allowed)})")
        return items
    return parse


def number(cast: Callable[[str], float], *, lo: float | None = None, hi: float | None = None,
           lo_open: bool = False) -> Callable[[str], float]:
    """A finite ``cast`` number (``float`` or ``int``) with ``lo <= x <= hi`` (``lo < x`` if ``lo_open``)."""
    def parse(value: str) -> float:
        try:
            parsed = cast(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"not a {cast.__name__}: {value!r}") from None
        if not math.isfinite(parsed) or (lo is not None and (parsed <= lo if lo_open else parsed < lo)):
            bound = "" if lo is None else f" {'>' if lo_open else '>='} {lo:g}"
            raise argparse.ArgumentTypeError(f"must be a finite number{bound}, got {value}")
        if hi is not None and parsed > hi:
            raise argparse.ArgumentTypeError(f"must be at most {hi:g}, got {value}")
        return parsed
    return parse


def utc_time(value: str) -> datetime:
    """A moment like 2026-11-26T12:00 or "2026-11-26 12:00" (UTC unless it carries an offset or Z)."""
    try:
        return datetime.fromtimestamp(parse_time(value) / 1000, timezone.utc)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
