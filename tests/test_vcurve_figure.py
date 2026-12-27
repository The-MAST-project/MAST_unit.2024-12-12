"""`vcurve.png` stays on white; `vcurve-dark.png` beside it is the same picture on dark."""

from __future__ import annotations

import types
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.image
import pytest
from matplotlib.colors import to_rgb

import plotting
import vcurve_figure
from calibration.analysis.models import HFDAutofocusResult, HFDFocusSample
from calibration.phases.artifacts import plot_vcurve
from focus_analysis import PS3FocusAnalysisResult, PS3FocusSample
from vcurve_figure import DARK_PNG_FILE, PNG_FILE, PS3_DARK, PS3_LIGHT, save_light_and_dark

A, BEST, D_MIN = 0.002, 25000, 15.0
FIT = {"vcurve_a": A, "vcurve_b": -2 * A * BEST, "vcurve_c": A * BEST**2 + D_MIN**2}
SAMPLES = [(BEST + 50 * i, (A * (50 * i) ** 2 + D_MIN**2) ** 0.5) for i in range(-2, 3)]


def _plot_ps3cli(folder: Path) -> None:
    result = PS3FocusAnalysisResult(
        has_solution=True,
        best_focus_position=BEST,
        best_focus_star_diameter=D_MIN,
        tolerance=10.0,
        **FIT,
        focus_samples=[
            PS3FocusSample(is_valid=True, focus_position=p, num_stars=12, star_rms_diameter_pixels=d) for p, d in SAMPLES
        ],
    )
    plotting.plot_autofocus_analysis(result, str(folder))


def _plot_hfd(folder: Path) -> None:
    samples = [HFDFocusSample(is_valid=True, focus_position=p, hfd_pixels=d) for p, d in SAMPLES]
    plot_vcurve(str(folder), HFDAutofocusResult(has_solution=True, best_focus_position=BEST, **FIT, focus_samples=samples))


@pytest.fixture
def moved(monkeypatch):
    paths: list[str] = []
    monkeypatch.setattr(plotting, "filer", types.SimpleNamespace(move_ram_to_shared=paths.append))
    monkeypatch.setattr(plotting.plt, "show", lambda: None)
    yield paths
    plotting.plt.close("all")


def _corner(path: Path) -> tuple[float, ...]:
    return tuple(matplotlib.image.imread(path)[0, 0, :3])


@pytest.mark.parametrize("plot", [_plot_ps3cli, _plot_hfd])
def test_both_plotters_save_one_on_white_and_one_on_dark(plot, tmp_path, moved):
    plot(tmp_path)

    assert sorted(p.name for p in tmp_path.glob("vcurve*")) == [DARK_PNG_FILE, PNG_FILE], "and no .part left"
    assert _corner(tmp_path / PNG_FILE) == pytest.approx((1, 1, 1))
    assert _corner(tmp_path / DARK_PNG_FILE) == pytest.approx(to_rgb(PS3_DARK.background), abs=0.01)


def test_the_window_is_dark(tmp_path, moved):
    _plot_ps3cli(tmp_path)

    figure = plotting.plt.gcf()
    assert to_rgb(figure.get_facecolor()) == pytest.approx(to_rgb(PS3_DARK.background))
    assert to_rgb(figure.axes[0].title.get_color()) == pytest.approx(to_rgb(PS3_DARK.ink))


def test_the_light_one_lands_last(tmp_path, monkeypatch):
    landed: list[str] = []
    replace = vcurve_figure.os.replace
    monkeypatch.setattr(
        vcurve_figure, "os", types.SimpleNamespace(replace=lambda a, b: (landed.append(b.name), replace(a, b)))
    )

    save_light_and_dark(str(tmp_path), lambda ax, palette: None, light=PS3_LIGHT, dark=PS3_DARK, figsize=(2, 2), dpi=50)

    assert landed == [DARK_PNG_FILE, PNG_FILE]


def test_a_plot_that_fails_does_not_cost_the_frames(tmp_path, moved, monkeypatch):
    """Nothing but the plotter moves a solve's folder off the RAM disk (#272)."""

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(plotting, "save_light_and_dark", fail)

    with pytest.raises(OSError, match="disk full"):
        _plot_ps3cli(tmp_path)

    assert moved == [str(tmp_path)]
