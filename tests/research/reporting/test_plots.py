import matplotlib.pyplot as plt
import pytest

from research.reporting.plots import plot_line, time_figure


def test_a_generator_of_points_is_drawn_in_days_since_1970(tmp_path, monkeypatch):
    drawn = []
    monkeypatch.setattr("matplotlib.axes.Axes.plot", lambda ax, x, y, **style: drawn.append((x, y)))
    plot_line(((t_ms, t_ms / 1000) for t_ms in (0, 43_200_000)), tmp_path / "line.png", "title", "USD")
    assert drawn == [((0.0, 0.5), (0.0, 43_200.0))]      # matplotlib's dates: days since 1970, UTC
    assert (tmp_path / "line.png").read_bytes().startswith(b"\x89PNG")


def test_no_points_still_give_a_picture(tmp_path):
    plot_line([], tmp_path / "empty.png", "title", "USD")
    assert (tmp_path / "empty.png").exists()


def test_the_callers_matplotlib_state_is_left_alone_and_an_error_writes_nothing(tmp_path):
    before = (dict(plt.rcParams), plt.get_fignums())
    with pytest.raises(RuntimeError), time_figure(tmp_path / "broken.png", "title", panels=2) as axes:
        assert len(axes) == 2
        raise RuntimeError
    assert (dict(plt.rcParams), plt.get_fignums()) == before
    assert not (tmp_path / "broken.png").exists()


def test_the_time_axis_is_utc_whatever_the_callers_time_zone(tmp_path):
    with plt.rc_context({"timezone": "America/New_York"}):
        with time_figure(tmp_path / "line.png", "title") as (ax,):
            ax.plot([0, 1], [0, 1])
        assert [label.get_text() for label in ax.get_xticklabels()][:2] == ["Jan-01", "03:00"]
