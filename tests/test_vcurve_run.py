"""`vcurve.png` says which run it came from: unit, UT, exposure, pointing, try, fit and code."""

from __future__ import annotations

import datetime
import math
import types
from unittest.mock import MagicMock

import matplotlib
import matplotlib.figure

matplotlib.use("Agg")

import pytest
import test_autofocus_retries
import test_focus_on_star_run
from test_autofocus_retries import IMAGES, TICKS_PER_STEP, _solved, _unsolved

import calibration.phases.focuser as focuser_mod
import focus_on_star.session as session_mod
import plotting
import vcurve_run
from autofocusing import Autofocuser
from calibration.analysis.models import HFDAutofocusResult, HFDAutofocusStatus, HFDFocusSample
from calibration.phases.artifacts import plot_vcurve
from calibration.phases.focuser import FocuserCalibrator
from common.config.calibration import FocuserCalibrationSettings
from focus_analysis import PS3FocusAnalysisResult, PS3FocusSample
from vcurve_run import VCurveRun, checked_out_commit

harness = test_autofocus_retries.harness
scripted = test_focus_on_star_run.scripted

A, BEST, D_MIN = 0.002, 25000, 15.0
POSITIONS = [BEST + 50 * i for i in range(-2, 3)]
COMMIT = "2aab5a7c" + "0" * 32


def _diameter(position: float) -> float:
    return math.sqrt(A * (position - BEST) ** 2 + D_MIN**2)


def _run(**changes) -> VCurveRun:
    known = {
        "unit": "mast04",
        "started": datetime.datetime(2026, 12, 22, 19, 31, 7, tzinfo=datetime.UTC),
        "exposure": 5.0,
        "binning": 1,
        "try_number": 2,
        "max_tries": 3,
        "altitude_degs": 63.21,
        "azimuth_degs": 141.04,
        "commit": "2aab5a7c",
    }
    return VCurveRun(**(known | changes))


class TestCaption:
    def test_it_names_the_run(self):
        assert _run().caption(fit_r2=0.9871, folder="D:/MAST/2026-12-22/Autofocus/0003") == (
            "mast04, 2026-12-22 19:31:07 UT, 2026-12-22/Autofocus/0003, try 2 of 3\n"
            "5 s, binning 1, alt 63.2\N{DEGREE SIGN} az 141.0\N{DEGREE SIGN}, "
            "fit R\N{SUPERSCRIPT TWO} 0.987, code 2aab5a7c"
        )

    def test_what_is_not_known_is_left_out(self):
        run = _run(altitude_degs=None, azimuth_degs=None, commit=None)
        assert run.caption(fit_r2=None, folder=None).splitlines() == [
            "mast04, 2026-12-22 19:31:07 UT, try 2 of 3",
            "5 s, binning 1",
        ]

    def test_the_folder_starts_at_the_night(self):
        """A sweep after midnight UT is filed under the previous date: the folder says which."""
        run = _run(started=datetime.datetime(2026, 12, 23, 0, 30, tzinfo=datetime.UTC))
        caption = run.caption(fit_r2=None, folder="D:\\MAST\\2026-12-22\\Calibration\\Focuser\\0001")
        assert caption.startswith("mast04, 2026-12-23 00:30:00 UT, 2026-12-22/Calibration/Focuser/0001, ")


class TestStarting:
    def test_it_reads_the_pointing_and_an_aware_utc_time(self):
        unit = test_autofocus_retries.Unit(max_tries=1)
        run = VCurveRun.starting(unit, exposure=5, binning=1, try_number=1, max_tries=1)
        assert (run.unit, run.altitude_degs, run.azimuth_degs) == ("mast-test", 63.2, 141.0)
        assert run.started.utcoffset() == datetime.timedelta(0)

    @pytest.mark.parametrize("pw", [None, types.SimpleNamespace(status=MagicMock(side_effect=ConnectionError("PWI4")))])
    def test_no_pointing_never_costs_the_run(self, pw):
        unit = types.SimpleNamespace(hostname="mast04", pw=pw)
        run = VCurveRun.starting(unit, exposure=5, binning=1, try_number=1, max_tries=1)
        assert run.altitude_degs is None and run.azimuth_degs is None


class TestCheckedOutCommit:
    def test_detached(self, tmp_path):
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text(COMMIT + "\n")
        assert checked_out_commit(tmp_path) == "2aab5a7c"

    def test_on_a_branch(self, tmp_path):
        heads = tmp_path / ".git" / "refs" / "heads"
        heads.mkdir(parents=True)
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        (heads / "main").write_text(COMMIT + "\n")
        assert checked_out_commit(tmp_path) == "2aab5a7c"

    def test_on_a_packed_branch(self, tmp_path):
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        (tmp_path / ".git" / "packed-refs").write_text(f"# pack-refs with: peeled\n{COMMIT} refs/heads/main\n")
        assert checked_out_commit(tmp_path) == "2aab5a7c"

    def test_in_a_worktree(self, tmp_path):
        clone, tree = tmp_path / "clone" / ".git", tmp_path / "tree"
        (clone / "worktrees" / "tree").mkdir(parents=True)
        tree.mkdir()
        (tree / ".git").write_text(f"gitdir: {clone / 'worktrees' / 'tree'}\n")
        (clone / "worktrees" / "tree" / "HEAD").write_text("ref: refs/heads/main\n")
        (clone / "worktrees" / "tree" / "commondir").write_text("../..\n")
        (clone / "refs" / "heads").mkdir(parents=True)
        (clone / "refs" / "heads" / "main").write_text(COMMIT + "\n")
        assert checked_out_commit(tree) == "2aab5a7c"

    def test_no_repository(self, tmp_path):
        assert checked_out_commit(tmp_path) is None


class TestBothPlottersPrintIt:
    @pytest.mark.parametrize("run", [_run(), _run(altitude_degs=None, azimuth_degs=None, commit=None)])
    def test_ps3cli(self, tmp_path, monkeypatch, run):
        folder = tmp_path / "2026-12-22" / "Autofocus" / "0003"
        folder.mkdir(parents=True)
        moved: list[str] = []
        monkeypatch.setattr(plotting, "filer", types.SimpleNamespace(move_ram_to_shared=moved.append))
        monkeypatch.setattr(plotting.plt, "show", lambda: None)
        result = PS3FocusAnalysisResult(
            has_solution=True,
            best_focus_position=BEST,
            best_focus_star_diameter=D_MIN,
            tolerance=10.0,
            vcurve_a=A,
            vcurve_b=-2 * A * BEST,
            vcurve_c=A * BEST**2 + D_MIN**2,
            focus_samples=[
                PS3FocusSample(is_valid=True, focus_position=p, num_stars=12, star_rms_diameter_pixels=_diameter(p))
                for p in POSITIONS
            ]
            # As ps3cli reports a frame it could not measure.
            + [PS3FocusSample(is_valid=False, focus_position=0.0, num_stars=0, star_rms_diameter_pixels=0.0)],
        )

        plotting.plot_autofocus_analysis(result, str(folder), run=run)

        title = plotting.plt.gca().get_title()
        plotting.plt.close("all")
        assert title.endswith(run.caption(fit_r2=1.0, folder=str(folder)))
        assert (folder / "vcurve.png").exists()
        assert moved == [str(folder)]

    def test_hfd(self, tmp_path, monkeypatch):
        folder = tmp_path / "2026-12-22" / "Calibration" / "Focuser" / "0001"
        folder.mkdir(parents=True)
        titles: list[str] = []
        savefig = matplotlib.figure.Figure.savefig

        def record(figure, *args, **kwargs):
            titles.append(figure.axes[0].get_title())
            return savefig(figure, *args, **kwargs)

        monkeypatch.setattr(matplotlib.figure.Figure, "savefig", record)
        result = HFDAutofocusResult(
            has_solution=True,
            best_focus_position=BEST,
            fit_r2=0.93,
            focus_samples=[HFDFocusSample(is_valid=True, focus_position=p, hfd_pixels=_diameter(p)) for p in POSITIONS],
        )

        plot_vcurve(str(folder), result, run=_run())

        assert len(titles) == 2, "one on white, one on dark"
        assert all(title.endswith(_run().caption(fit_r2=0.93, folder=str(folder))) for title in titles)


class TestThePlotGetsTheSweepItShows:
    def test_autofocus_hands_over_the_try_that_solved(self, harness, monkeypatch):
        plotted: list[VCurveRun] = []
        monkeypatch.setattr(harness, "plot_autofocus_analysis", lambda *args: plotted.append(args[-1]))
        monkeypatch.setattr(harness, "Thread", lambda target, args, **kw: types.SimpleNamespace(start=lambda: target(*args)))
        outcomes = iter([_unsolved(), _solved()])
        monkeypatch.setattr(harness, "analyze_focus_files", lambda files, timeout: next(outcomes))

        Autofocuser(test_autofocus_retries.Unit(max_tries=3)).do_start_autofocus(  # type: ignore[arg-type]
            exposure=5, ticks_per_step=TICKS_PER_STEP, number_of_images=IMAGES
        )

        [run] = plotted
        assert (run.unit, run.exposure, run.binning, run.try_number, run.max_tries) == ("mast-test", 5, 1, 2, 3)

    def test_focus_on_star_stopped_in_its_second_sweep_shows_the_first(self, scripted, monkeypatch):
        _, script, _ = scripted
        script["analysis"] = test_focus_on_star_run._status(best=None)
        sweeps = iter([[(1.0, None)] * 7, None])
        monkeypatch.setattr(session_mod.FocusOnStarRun, "_sweep", lambda self, seed, st, folder: next(sweeps))
        monkeypatch.setattr(session_mod.FocusOnStarRun, "_recentre", lambda self, status, seed, st: seed + 100)
        plotted: list[VCurveRun] = []
        monkeypatch.setattr(session_mod, "plot_vcurve", lambda folder, result, run: plotted.append(run))

        unit = test_focus_on_star_run.FakeUnit()
        unit.unit_conf.calibration.settings.focus_on_star.max_tries = 2
        test_focus_on_star_run._run(unit)

        assert next(sweeps, "both used") == "both used"
        assert [run.try_number for run in plotted] == [1]

    def test_focuser_calibration_stopped_in_its_second_sweep_shows_the_first(self, monkeypatch, tmp_path):
        settings = FocuserCalibrationSettings()
        sweeps = iter([[(float(p), None) for p in POSITIONS], None])
        for name, stub in {
            "_wait_stage": lambda self: None,
            "_goto": lambda self, ra, dec: True,
            "_acquire_near_focus": lambda self, seed, st, folder: seed,
            "_low_coma_zone": lambda self, conf, image, st: (None, None),
            "_sweep": lambda self, seed, st, folder: next(sweeps),
            "_recentre": lambda self, status, seed, st: seed + 100,
        }.items():
            monkeypatch.setattr(FocuserCalibrator, name, stub)
        samples = [HFDFocusSample(is_valid=True, focus_position=p, hfd_pixels=_diameter(p)) for p in POSITIONS]
        unsolved = HFDAutofocusStatus(analysis_result=HFDAutofocusResult(has_solution=False, focus_samples=samples))
        monkeypatch.setattr(focuser_mod, "analyze_focus_samples", lambda samples, **kw: unsolved)
        plotted: list[VCurveRun] = []
        monkeypatch.setattr(focuser_mod, "plot_vcurve", lambda folder, result, run: plotted.append(run))
        unit = MagicMock(hostname="mast04")

        FocuserCalibrator(unit).calibrate(settings=settings, folder=str(tmp_path), seed=BEST)

        assert [(run.unit, run.try_number, run.max_tries) for run in plotted] == [("mast04", 1, settings.max_tries)]


def test_the_commit_is_read_once_at_import():
    """A checkout changed under a running service must not be reported as the code it runs."""
    assert (
        VCurveRun.starting(
            types.SimpleNamespace(hostname="mast04", pw=None), exposure=5, binning=1, try_number=1, max_tries=1
        ).commit
        == vcurve_run.RUNNING_COMMIT
    )
