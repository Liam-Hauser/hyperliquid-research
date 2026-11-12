"""The selection file of a long collection campaign: the coins chosen at the first start, kept in a
small CSV so every restart collects the same coins (a restart re-ranking by volume would change them).

Single responsibility: read and write that file. Choosing coins lives in `collect_cli`."""

from __future__ import annotations

import csv
import math
import os
from dataclasses import dataclass
from pathlib import Path

HEADER = ["coin", "universe", "day_volume_usd", "selected_at_utc"]


@dataclass(frozen=True)
class SelectionRow:
    coin: str
    universe: str                 # "native" or "hip3"
    day_ntl_vlm: float | None     # 24 h volume when picked; None for coins named with --coins
    selected_at: str              # UTC timestamp of the selection, e.g. 2026-11-12T10:00:00Z


def write_selection(path: str | Path, rows: list[SelectionRow]) -> None:
    """Write the file atomically (temp file in the same folder, then `os.replace`)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(HEADER)
            for row in rows:
                writer.writerow([row.coin, row.universe,
                                 "" if row.day_ntl_vlm is None else repr(float(row.day_ntl_vlm)),
                                 row.selected_at])
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def read_selection(path: str | Path) -> list[SelectionRow]:
    """Read the file; raises ValueError naming it when it is missing, empty or malformed."""
    path = Path(path)
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            table = list(csv.reader(fh))
    except OSError as exc:
        raise ValueError(f"cannot read selection file {path}: {exc}") from None
    except UnicodeDecodeError:
        raise ValueError(f"selection file {path} is not valid UTF-8 text") from None
    if not table or table[0] != HEADER:
        raise ValueError(f"selection file {path} is malformed: expected the header {','.join(HEADER)}")
    rows: list[SelectionRow] = []
    seen: set[str] = set()
    for number, cells in enumerate(table[1:], start=2):
        if not cells:
            continue
        if len(cells) != len(HEADER):
            raise ValueError(f"selection file {path} is malformed: line {number} has {len(cells)} "
                             f"columns, expected {len(HEADER)}")
        coin, universe, volume, selected_at = (c.strip() for c in cells)
        if not coin or not universe:
            raise ValueError(f"selection file {path} is malformed: line {number} has no coin or universe")
        if coin in seen:
            raise ValueError(f"selection file {path} is malformed: {coin} appears twice")
        seen.add(coin)
        vlm: float | None = None
        if volume:
            try:
                vlm = float(volume)
            except ValueError:
                raise ValueError(f"selection file {path} is malformed: line {number} has volume "
                                 f"{volume!r}, not a number") from None
            if not math.isfinite(vlm):
                raise ValueError(f"selection file {path} is malformed: line {number} has a non-finite volume")
        rows.append(SelectionRow(coin, universe, vlm, selected_at))
    if not rows:
        raise ValueError(f"selection file {path} is empty: it lists no coins")
    return rows
