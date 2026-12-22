"""One look for every time plot, and a line plot of any iterable of points, so a loop that yields can be drawn directly."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC
from pathlib import Path

import matplotlib
import matplotlib.dates as mdates
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from research.timeutil import DAY_MS

SURFACE, INK, INK_2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e4e3df"


@contextmanager
def time_figure(path: Path, title: str, panels: int = 1) -> Iterator[list[Axes]]:
    """Stacked panels on one UTC time axis; written to ``path`` when the block ends without an error. No pyplot, so
    it leaves the backend and the open figures of a notebook alone. Not for two threads at once: the style is process-wide while drawing."""
    with matplotlib.rc_context({"font.size": 9, "axes.edgecolor": GRID, "axes.labelcolor": INK_2, "xtick.color": INK_2,
                                "ytick.color": INK_2, "text.color": INK}):
        figure = Figure(figsize=(12, 1.5 + 2.75 * panels), facecolor=SURFACE)
        axes = list(figure.subplots(panels, 1, sharex=True, squeeze=False, gridspec_kw={"hspace": 0.08})[:, 0])
        for ax in axes:
            ax.set_facecolor(SURFACE)
            ax.grid(True, axis="y", color=GRID, linewidth=0.6)
            ax.spines[["top", "right"]].set_visible(False)
        locator = mdates.AutoDateLocator(tz=UTC, minticks=5, maxticks=10)
        axes[-1].xaxis.set_major_locator(locator)
        axes[-1].xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator, tz=UTC))
        axes[0].set_title(title, loc="left", fontsize=12, fontweight="bold", pad=10)
        yield axes
        figure.savefig(path, dpi=150, bbox_inches="tight")


def plot_line(points: Iterable[tuple[int, float]], path: Path, title: str, ylabel: str) -> None:
    """Draw (epoch ms, value) points, e.g. ``((s.t_ms, s.equity_usd) for s in engine.steps())``
    for an engine with one asset."""
    days_and_values = [(t_ms / DAY_MS, value) for t_ms, value in points]
    with time_figure(path, title) as (ax,):
        ax.set_ylabel(ylabel)
        ax.plot(*zip(*days_and_values, strict=True), color=INK, linewidth=1.4)
