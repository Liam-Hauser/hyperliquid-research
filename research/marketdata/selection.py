"""The selection file of a long collection campaign: the coins chosen at the first start, kept in a
small CSV so every restart collects the same coins (a restart re-ranking by volume would change them).

Single responsibility: read and write that file. Choosing coins lives in `collect_cli`."""

from __future__ import annotations

import csv
import os
from dataclasses import dataclass
from pathlib import Path

LOG_DIR = Path("logs")     # where `collect` writes its logs and each run's own selection file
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
            reader = csv.DictReader(fh, restval="")
            if reader.fieldnames != HEADER:
                raise ValueError(f"expected the header {','.join(HEADER)}")
            rows = [SelectionRow(r["coin"].strip(), r["universe"].strip(),
                                 float(r["day_volume_usd"]) if r["day_volume_usd"].strip() else None,
                                 r["selected_at_utc"].strip()) for r in reader]
    except (OSError, ValueError) as exc:    # incl. a non-UTF-8 file or a volume that is not a number
        raise ValueError(f"selection file {path} is unreadable or malformed: {exc}") from None
    if not rows or not all(row.coin for row in rows):
        raise ValueError(f"selection file {path} is malformed: it lists no coins, or a line has none")
    return rows
