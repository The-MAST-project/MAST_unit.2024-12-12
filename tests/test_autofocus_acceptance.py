"""An autofocus solution is accepted on whether its sweep brackets focus, not on `tolerance` (#237).

ps3cli's `tolerance` is the depth of focus: in all twelve fits of 2026-11-26/27,
`tolerance / half_width = sqrt(0.05)`, `half_width = d0 / sqrt(a)`. So `max_tolerance`
rejected every broad V-curve however well it was measured (mast03, 27 Nov: five fits,
22332 +- 24, all rejected) and passed a fit whose vertex lay outside its own sweep
(mast01, 26 Nov 0001: 23460 saved as known-good, about 385 ticks from focus).

The rows below are the samples each run's `status.json` recorded
(`/Storage/mast-share/MAST/<unit>/<date>/Autofocus/<run>/`), with the vertex and
tolerance ps3cli reported. `trusted` is from the outcome: agreeing fits, or the
position the night's focus was later found at.
"""

from __future__ import annotations

import math
import types

import pytest
import test_autofocus_retries
from test_autofocus_retries import ENTRY_POSITION, IMAGES, TICKS_PER_STEP, Unit

from autofocusing import Autofocuser, focus_solution_problem
from focus_analysis import PS3AutofocusStatus, PS3FocusAnalysisResult, PS3FocusSample

harness = test_autofocus_retries.harness

# (run, trusted, vertex, tolerance, [(position, rms diameter px), ...])
SOLVED = [
    (
        "mast01 2026-11-26 0001",
        False,
        23459.85,
        28.10,
        [(23101, 56.26), (23176, 57.98), (23251, 28.98), (23326, 25.84), (23401, 25.66)],
    ),
    (
        "mast01 2026-11-26 0005",
        True,
        23844.72,
        37.49,
        [(23649, 16.79), (23724, 13.89), (23799, 11.26), (23874, 10.95), (23949, 13.07)],
    ),
    (
        "mast01 2026-11-27 0001",
        True,
        23847.74,
        43.20,
        [(23656, 17.09), (23731, 14.17), (23806, 12.70), (23881, 11.98), (23956, 14.04)],
    ),
    (
        "mast02 2026-11-27 0001",
        True,
        8847.85,
        72.77,
        [(8626, 14.51), (8701, 13.68), (8776, 12.24), (8851, 11.92), (8926, 12.59)],
    ),
    (
        "mast02 2026-11-27 0002",
        True,
        8806.97,
        59.95,
        [(8626, 14.66), (8701, 14.62), (8776, 11.95), (8851, 12.26), (8926, 13.99)],
    ),
    (
        "mast03 2026-11-27 0001",
        True,
        22353.92,
        95.57,
        [(22183, 16.27), (22283, 15.36), (22383, 15.44), (22483, 15.48), (22583, 17.30)],
    ),
    (
        "mast03 2026-11-27 0002",
        True,
        22328.27,
        100.27,
        [(22183, 15.80), (22283, 16.12), (22383, 15.08), (22483, 15.94), (22583, 17.79)],
    ),
    (
        "mast03 2026-11-27 0003",
        True,
        22292.64,
        109.24,
        [(22183, 15.52), (22283, 14.75), (22383, 15.45), (22483, 16.19), (22583, 17.44)],
    ),
    (
        "mast03 2026-11-27 0004",
        True,
        22340.41,
        85.28,
        [
            (22083, 18.10),
            (22183, 16.20),
            (22283, 15.12),
            (22383, 15.29),
            (22483, 16.82),
            (22583, 16.45),
            (22683, 20.67),
        ],
    ),
    (
        "mast03 2026-11-27 0005",
        True,
        22344.62,
        74.47,
        [
            (22083, 18.44),
            (22183, 16.28),
            (22283, 15.80),
            (22383, 15.22),
            (22483, 15.99),
            (22583, 16.34),
            (22683, 21.83),
        ],
    ),
    (
        "mast04 2026-11-26 0004",
        True,
        22649.97,
        48.16,
        [(22499, 13.25), (22574, 12.02), (22649, 11.11), (22724, 11.09), (22799, 13.57)],
    ),
    (
        "mast04 2026-11-27 0001",
        True,
        22646.07,
        55.23,
        [(22461, 13.91), (22536, 12.65), (22611, 11.07), (22686, 11.34), (22761, 12.44)],
    ),
    # mast01 2026-09-14/15; focus was later found at 25017-25025 (0006, 0009).
    # 0001's vertex is 45 ticks short of it, extrapolated past its smallest sample at
    # the sweep's top edge: not trusted.
    (
        "mast01 2026-09-14 0001",
        False,
        24975.68,
        48.59,
        [(24812, 18.26), (24862, 16.10), (24912, 15.21), (24962, 14.70), (25012, 14.61)],
    ),
    (
        "mast01 2026-09-14 0003",
        False,
        16994.40,
        math.nan,
        [(24975, 16.31), (25025, 16.18), (25075, 16.06), (25125, 18.56), (25175, 17.19)],
    ),
    (
        "mast01 2026-09-14 0004",
        False,
        23189.07,
        math.nan,
        [(25225, 18.91), (25275, 20.40), (25325, 24.01), (25375, 24.90), (25425, 27.30)],
    ),
    (
        "mast01 2026-09-14 0006",
        True,
        25016.60,
        79.29,
        [(24850, 17.42), (24900, 16.56), (24950, 16.15), (25000, 15.67), (25050, 15.87)],
    ),
    (
        "mast01 2026-09-14 0009",
        True,
        25024.62,
        73.11,
        [
            (24525, 28.11),
            (24625, 26.10),
            (24725, 22.08),
            (24825, 18.49),
            (24925, 16.00),
            (25025, 15.00),
            (25125, 16.62),
            (25225, 18.67),
            (25325, 21.74),
        ],
    ),
]


def _samples(rows) -> list[PS3FocusSample]:
    return [PS3FocusSample(is_valid=d is not None, focus_position=p, star_rms_diameter_pixels=d) for p, d in rows]


def _result(vertex, tolerance, rows) -> PS3FocusAnalysisResult:
    return PS3FocusAnalysisResult(
        has_solution=True,
        best_focus_position=vertex,
        best_focus_star_diameter=None,
        tolerance=tolerance,
        vcurve_a=None,
        vcurve_b=None,
        vcurve_c=None,
        focus_samples=_samples(rows),
    )


class TestTheGateOnRecordedFits:
    @pytest.mark.parametrize(
        ("vertex", "tolerance", "rows", "trusted"),
        [pytest.param(v, t, rows, trusted, id=run) for run, trusted, v, t, rows in SOLVED],
    )
    def test_trusts_exactly_the_fits_that_bracket_focus(self, vertex, tolerance, rows, trusted):
        problem = focus_solution_problem(_result(vertex, tolerance, rows))

        assert (problem is None) == trusted, problem

    def test_a_wide_tolerance_is_not_a_reason(self):
        """mast03 27 Nov 0003: tolerance 109, the widest of the night, and a good fit."""
        run = next(r for r in SOLVED if r[0] == "mast03 2026-11-27 0003")

        assert focus_solution_problem(_result(run[2], run[3], run[4])) is None

    @pytest.mark.parametrize("tolerance", [None, math.nan])
    def test_a_missing_tolerance_is_still_a_reason(self, tolerance):
        """NaN is what kept the focuser off 16994 on 2026-09-14; it is free to keep."""
        run = next(r for r in SOLVED if r[0] == "mast03 2026-11-27 0003")

        assert focus_solution_problem(_result(run[2], tolerance, run[4])) is not None

    def test_a_vertex_outside_the_sweep(self):
        """Smallest stars inside the sweep, yet a vertex beyond it: the fit, not the data, put it there."""
        rows = [(24900, 16.0), (24950, 15.2), (25000, 15.0), (25050, 15.1), (25100, 16.1)]

        assert focus_solution_problem(_result(25300, 50.0, rows)) is not None

    def test_no_valid_samples(self):
        assert focus_solution_problem(_result(25000, 50.0, [(None, None)] * 5)) is not None

    def test_too_few_valid_samples(self):
        assert focus_solution_problem(_result(25000, 50.0, [(24900, 16.0), (25000, 15.0)])) is not None

    def test_a_nan_diameter_is_not_a_sample(self):
        """A NaN would make the smallest-sample index depend on where it sits in the sweep."""
        rows = [(25000, math.nan), (25050, 16.0), (25100, 15.0), (25150, 15.5), (25200, math.nan)]

        assert focus_solution_problem(_result(25100, 50.0, rows)) is None


def _run(module, unit, results):
    handed = iter(results)
    module.analyze_focus_files = lambda files, timeout=60: next(handed)
    Autofocuser(unit).do_start_autofocus(exposure=5, ticks_per_step=TICKS_PER_STEP, number_of_images=IMAGES)  # type: ignore[arg-type]


class TestTheRun:
    def test_a_wide_tolerance_is_accepted(self, harness):
        unit = Unit(max_tries=3)
        run = next(r for r in SOLVED if r[0] == "mast03 2026-11-27 0003")
        status = PS3AutofocusStatus(is_running=False, analysis_result=_result(run[2], run[3], run[4]))

        _run(harness, unit, [status])

        assert len(unit.imager.positions_exposed) == IMAGES
        assert unit.focuser.position == int(run[2])

    def test_an_unbracketed_fit_is_not_taken(self, harness):
        """mast01 26 Nov 0001: tolerance 28, under max_tolerance, yet its vertex is outside its sweep."""
        unit = Unit(max_tries=1)
        run = next(r for r in SOLVED if r[0] == "mast01 2026-11-26 0001")
        status = PS3AutofocusStatus(is_running=False, analysis_result=_result(run[2], run[3], run[4]))

        _run(harness, unit, [status])

        assert unit.focuser.position == ENTRY_POSITION


class TestTheEndpointSweepsAsConfigured:
    def test_spacing_and_images_come_from_the_configuration(self, harness, monkeypatch):
        unit = Unit(max_tries=1)
        unit.unit_conf.autofocus = types.SimpleNamespace(**vars(unit.unit_conf.autofocus), spacing=100, images=7, exposure=5)
        started: list[list] = []
        monkeypatch.setattr(
            harness, "Thread", lambda target, args=(), **kw: types.SimpleNamespace(start=lambda: started.append(args))
        )

        Autofocuser(unit).start_autofocus()  # type: ignore[arg-type]

        [args] = started
        _ra, _dec, _exposure, _start, ticks_per_step, number_of_images = args
        assert (ticks_per_step, number_of_images) == (100, 7)
