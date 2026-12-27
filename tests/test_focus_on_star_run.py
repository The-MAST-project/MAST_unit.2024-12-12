"""focus_on_star's run: what it refuses, where it leaves the focuser, and what it never writes.

No hardware.  The steps that drive hardware or the catalog (`_select_star`, `_goto`,
`_acquire`, `_probe`, `_sweep`, `_move_focuser`) are replaced on the run class, so what is
tested is the sequence around them: the outcome, the focuser's final position, the
activity flag, and that the config DB is never written.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

import focus_on_star.session as session_mod
from calibration.analysis.models import HFDAutofocusResult, HFDAutofocusStatus, HFDFocusSample
from common.activities import UnitActivities
from common.config.calibration import CalibrationConfig, FocuserCalibration
from common.config.rois import FcuVersion
from focus_on_star.session import FocusOnStarParams, FocusOnStarRun, FocusOnStarSession, focus_reference
from focus_on_star.star_selection import FocusStar
from imaging.hfd import StarMeasure

START = 20000


class FakeUnit:
    """Enough of a Unit: real activity bookkeeping, mocked components."""

    hostname = "mast-test"

    def __init__(self, *, focus_product=True, known_as_good_position=0):
        self.activities = UnitActivities.Idle
        self.operational = True
        self.why_not_operational: list[str] = []
        for name in ("mount", "pw", "imager", "stage", "solver", "acquirer", "guider"):
            setattr(self, name, MagicMock(name=name))
        self.imager.camera_x_size, self.imager.camera_y_size = 8288, 5644
        self.focuser = SimpleNamespace(position=START)
        self.required_focuser = self.focuser
        self.required_imager = self.imager
        self.required_mount = self.mount
        self.required_pw = self.pw
        self.fcu_version = FcuVersion.v2
        calibration = CalibrationConfig()
        if focus_product:
            calibration.products.focuser = FocuserCalibration(best_position=START, timestamp="t")
        self.unit_conf = SimpleNamespace(
            calibration=calibration,
            guiding=SimpleNamespace(rois={FcuVersion.v2: SimpleNamespace(fiber_x=4100, fiber_y=2750)}),
            imager=SimpleNamespace(pixel_scale_at_bin1=0.2616),
            focuser=SimpleNamespace(known_as_good_position=known_as_good_position),
        )

    def is_active(self, flag):
        return bool(self.activities & flag)

    def start_activity(self, flag):
        self.activities |= flag

    def end_activity(self, flag):
        self.activities &= ~flag

    @property
    def activities_verbal(self):
        return str(self.activities)


def _status(best=None):
    result = HFDAutofocusResult(
        has_solution=best is not None, best_focus_position=best, best_focus_star_diameter=None if best is None else 9.0
    )
    return HFDAutofocusStatus(message="test", analysis_result=result)


@pytest.fixture
def scripted(monkeypatch):
    """Replace the hardware steps; return the list of focuser moves and a knob for the analysis."""
    moves: list[int] = []
    script = {
        "analysis": _status(best=20040),
        "sweep": [(1.0, None)] * 7,
        # What each probe answers, in turn: the star's pixel, or a fainter limit to pick at.
        "probes": [session_mod._Probe(star_xy=(4100.0, 2750.0))],
        "picked_at": [],  # the magnitude limit of each pick
        "analysis_kw": {},
    }

    star = FocusStar(
        ra_deg=90.0, dec_deg=30.0, mag=10.1, separation_deg=0.1, search_radius_deg=0.5, n_candidates=9, n_rejected=0
    )
    monkeypatch.setattr(FocusOnStarRun, "_sky_position", lambda self, params: (6.0, 30.0))

    def select(self, sky, mag_limit, ls, iso):
        script["picked_at"].append(mag_limit)
        return star

    monkeypatch.setattr(FocusOnStarRun, "_select_star", select)
    monkeypatch.setattr(FocusOnStarRun, "_position_stage", lambda self: None)
    monkeypatch.setattr(FocusOnStarRun, "_goto", lambda self, ra, dec: True)
    monkeypatch.setattr(FocusOnStarRun, "_acquire", lambda self, star, ls: True)
    monkeypatch.setattr(FocusOnStarRun, "_probe", lambda self, *a: script["probes"].pop(0))
    monkeypatch.setattr(FocusOnStarRun, "_sweep", lambda self, seed, st, folder: script["sweep"])

    def move(self, position, st):
        moves.append(position)
        self.unit.focuser.position = position

    monkeypatch.setattr(FocusOnStarRun, "_move_focuser", move)

    def persist(*a, **k):
        raise AssertionError("focus_on_star must never persist a calibration product")

    monkeypatch.setattr(FocusOnStarRun, "_persist", persist)

    def analyze(samples, **kw):
        script["analysis_kw"] = kw
        return script["analysis"]

    monkeypatch.setattr(session_mod, "analyze_focus_samples", analyze)
    config = MagicMock()
    monkeypatch.setattr("calibration.phases.focuser.Config", config)
    return moves, script, config


def _run(unit):
    session = FocusOnStarSession(unit)
    unit.start_activity(UnitActivities.FocusingOnStar)
    session.do_focus_on_star(FocusOnStarParams(), folder=None)
    return session.state


def test_a_solved_run_leaves_the_focuser_at_best_focus_and_writes_nothing(scripted):
    moves, _, config = scripted
    unit = FakeUnit()
    state = _run(unit)
    assert state.outcome == "solved"
    assert moves == [20040]
    assert state.start_position == START and state.best_position == 20040 and state.final_position == 20040
    assert not config.mock_calls  # no Config().set_unit / update_unit
    assert state.focus_center == (4100.0, 2750.0)
    assert state.focus_reference == "calibration"
    x0, x1, y0, y1 = state.box
    assert (x1 - x0, y1 - y0) == (829, 564)
    assert not unit.is_active(UnitActivities.FocusingOnStar)
    unit.mount.stop_tracking.assert_not_called()  # a solved run keeps tracking the star


def test_the_sweep_measures_only_the_star_the_probe_found(scripted):
    _, script, _ = scripted
    _run(FakeUnit())
    assert script["analysis_kw"]["star_xy"] == (4100.0, 2750.0)
    assert "box" not in script["analysis_kw"]


def test_the_exposure_is_the_fixed_one(scripted):
    state = _run(FakeUnit())
    assert state.exposure == 5.0


def test_a_saturated_star_is_replaced_once_by_a_fainter_one(scripted):
    _, script, _ = scripted
    script["probes"] = [session_mod._Probe(fainter_limit=12.6), session_mod._Probe(star_xy=(4101.0, 2749.0))]
    state = _run(FakeUnit())
    assert state.outcome == "solved"
    assert script["picked_at"] == [11.0, 12.6]
    assert script["analysis_kw"]["star_xy"] == (4101.0, 2749.0)


def test_a_replacement_that_saturates_too_fails_the_run(scripted):
    moves, script, _ = scripted
    script["probes"] = [session_mod._Probe(fainter_limit=12.6), session_mod._Probe(fainter_limit=13.8)]
    state = _run(FakeUnit())
    assert state.outcome == "failed"
    assert script["picked_at"] == [11.0, 12.6]
    assert any("saturated too" in e for e in state.errors)
    assert moves == []  # no sweep, so the focuser never moved


def _too_bright(x=4100.0, y=2750.0, limit=11.6, peak=50000.0):
    return session_mod._Probe(star_xy=(x, y), fainter_limit=limit, peak_adu=peak)


def test_a_star_too_bright_for_the_sweep_is_replaced_once_by_a_fainter_one(scripted):
    """Unsaturated on the probe is not enough: the sweep's brightest frame peaks 1.15-1.34 x higher."""
    _, script, _ = scripted
    script["probes"] = [_too_bright(), session_mod._Probe(star_xy=(4101.0, 2749.0), peak_adu=24000.0)]
    state = _run(FakeUnit())
    assert state.outcome == "solved"
    assert script["picked_at"] == [11.0, 11.6]
    assert script["analysis_kw"]["star_xy"] == (4101.0, 2749.0)


def test_a_replacement_that_is_still_too_bright_is_used_not_refused(scripted, monkeypatch):
    """It is not saturated, so the run can go on; refusing would turn a possible dropped frame into a failure."""
    _, script, _ = scripted
    warnings: list[str] = []
    monkeypatch.setattr(session_mod.logger, "warning", lambda msg, *a, **k: warnings.append(msg))
    script["probes"] = [_too_bright(), _too_bright(x=4101.0, y=2749.0, limit=12.0, peak=46000.0)]
    state = _run(FakeUnit())
    assert state.outcome == "solved"
    assert script["picked_at"] == [11.0, 11.6]  # no third pick
    assert script["analysis_kw"]["star_xy"] == (4101.0, 2749.0)
    assert any("may saturate" in w for w in warnings)


def _probe_with(monkeypatch, peak, flux=2.0e6, mag=10.1):
    """`_probe` on a frame whose one star measures as given (the imager and the measurement are replaced)."""
    star = SimpleNamespace(mag=mag)
    measured = StarMeasure(x=4100.0, y=2750.0, hfd=15.0, fwhm=10.0, peak=peak, flux=flux, saturated=False)
    monkeypatch.setattr(session_mod, "measure_star", lambda *a, **k: measured)
    me = SimpleNamespace(_still_calibrating=lambda: True, _expose=lambda st, folder, tag: np.zeros((8, 8)))
    ls = SimpleNamespace(binning=1, star_search_px=30)
    st = SimpleNamespace(exposure=3.0)
    return FocusOnStarRun._probe(me, st, 22450, (4100, 2750), None, star, ls, None, 1)


def test_a_probe_peak_over_the_margin_asks_for_a_fainter_star(monkeypatch):
    probe = _probe_with(monkeypatch, peak=48800.0)  # 48.8k -> 25.2k is 0.72 mag
    assert probe.star_xy == (4100.0, 2750.0)
    assert probe.peak_adu == 48800.0
    assert probe.fainter_limit == pytest.approx(10.1 + 0.7)


def test_a_probe_peak_within_the_margin_keeps_the_star(monkeypatch):
    probe = _probe_with(monkeypatch, peak=session_mod.PROBE_MAX_PEAK_ADU - 1)
    assert probe.fainter_limit is None and probe.star_xy == (4100.0, 2750.0)


def test_the_margin_leaves_room_for_the_sweeps_observed_rise():
    """mast03 2026-11-15/18: the highest sweep peak was up to 1.34 x the probe's."""
    assert session_mod.PROBE_MAX_PEAK_ADU * 1.34 < session_mod.SATURATION_ADU


def test_saturated_sweep_frames_are_reported(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(session_mod.logger, "warning", lambda msg, *a, **k: warnings.append(msg))

    def sample(pos, hfd, peak, saturated=False):
        return HFDFocusSample(
            is_valid=hfd is not None, focus_position=pos, hfd_pixels=hfd, peak_adu=peak, saturated=saturated
        )

    samples = [sample(22360, None, 65520.0, True), sample(22410, 17.0, 60000.0), sample(22460, None, 63984.0, True)]
    status = HFDAutofocusStatus(
        message="t", analysis_result=HFDAutofocusResult(has_solution=True, best_focus_position=22440, focus_samples=samples)
    )
    FocusOnStarRun._log_saturated_frames(SimpleNamespace(), status)
    assert len(warnings) == 1
    assert "2 of 3" in warnings[0] and "22360" in warnings[0] and "22460" in warnings[0] and "1 used" in warnings[0]


def test_no_report_when_nothing_saturated(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(session_mod.logger, "warning", lambda msg, *a, **k: warnings.append(msg))
    samples = [HFDFocusSample(is_valid=True, focus_position=1.0, hfd_pixels=9.0)]
    status = HFDAutofocusStatus(message="t", analysis_result=HFDAutofocusResult(has_solution=False, focus_samples=samples))
    FocusOnStarRun._log_saturated_frames(SimpleNamespace(), status)
    assert warnings == []


@pytest.mark.parametrize(
    ("flux", "fraction", "expected"),
    [
        (None, None, 11.0 + session_mod.FALLBACK_FAINTER_MAG),  # nothing to estimate from
        (1.0e6, 0.105, 12.5),  # true peak ~105k ADU -> 2.5 log10(105k / 25.2k) = 1.549 mag
        (1.0e6, 0.03, 12.0),  # an estimate under the minimum step takes the minimum
    ],
)
def test_the_fainter_limit(flux, fraction, expected):
    assert session_mod.fainter_limit(11.0, flux or 0.0, fraction) == pytest.approx(expected)


def test_an_unsolved_run_returns_the_focuser_to_where_it_was(scripted):
    moves, script, _ = scripted
    script["analysis"] = _status(best=None)
    unit = FakeUnit()
    state = _run(unit)
    assert state.outcome == "failed"
    assert moves == [START]
    assert state.final_position == START
    assert not unit.is_active(UnitActivities.FocusingOnStar)
    unit.mount.stop_tracking.assert_called()


def test_an_implausibly_broad_best_focus_is_not_taken(scripted):
    moves, script, _ = scripted
    broad = _status(best=20040)
    broad.analysis_result.best_focus_star_diameter = 80.0  # > max_best_hfd_px
    script["analysis"] = broad
    state = _run(FakeUnit())
    assert state.outcome == "failed"
    assert moves == [START]


def test_an_abort_during_the_sweep_leaves_the_focuser_alone(scripted):
    moves, script, _ = scripted
    script["sweep"] = None  # _sweep returns None when the flag was cleared
    unit = FakeUnit()
    state = _run(unit)
    assert state.outcome == "aborted"
    assert moves == []
    assert not unit.is_active(UnitActivities.FocusingOnStar)


def test_an_exception_in_the_run_still_ends_the_flag(scripted, monkeypatch):
    def boom(self, star, ls):
        raise RuntimeError("solver exploded")

    monkeypatch.setattr(FocusOnStarRun, "_acquire", boom)
    unit = FakeUnit()
    state = _run(unit)
    assert state.outcome == "failed"
    assert any("solver exploded" in e for e in state.errors)
    assert not unit.is_active(UnitActivities.FocusingOnStar)


@pytest.mark.parametrize(
    ("params", "reason"),
    [
        (FocusOnStarParams(zenith=True, ra_j2000_hours=6.0, dec_j2000_degs=30.0), "zenith=true"),
        (FocusOnStarParams(zenith=False, ra_j2000_hours=6.0), "both"),
        (FocusOnStarParams(steps=4), "odd"),
        (FocusOnStarParams(steps=1), "odd"),
        (FocusOnStarParams(fov_percent=0), "fov_percent"),
    ],
)
def test_bad_parameters_are_refused(params, reason):
    assert reason in FocusOnStarSession(FakeUnit()).require_can_start(params)


def test_a_unit_without_a_focus_calibration_or_known_good_position_is_refused():
    refusal = FocusOnStarSession(FakeUnit(focus_product=False)).require_can_start(FocusOnStarParams())
    assert "/calibrate/focuser" in refusal


def test_known_as_good_position_stands_in_for_a_missing_focus_calibration():
    unit = FakeUnit(focus_product=False, known_as_good_position=13267)
    assert FocusOnStarSession(unit).require_can_start(FocusOnStarParams()) is None
    assert focus_reference(unit.unit_conf) == "known_as_good_position"


def test_a_run_on_known_as_good_position_says_so(scripted):
    state = _run(FakeUnit(focus_product=False, known_as_good_position=13267))
    assert state.outcome == "solved"
    assert state.focus_reference == "known_as_good_position"


def test_a_focus_calibration_is_preferred_to_known_as_good_position():
    unit = FakeUnit(focus_product=True, known_as_good_position=13267)
    assert focus_reference(unit.unit_conf) == "calibration"


def test_a_unit_that_is_not_operational_is_refused():
    """Before /unit/startup: the components exist, but the stage is unhomed and the mount
    disconnected -- and the run's first move is the stage."""
    unit = FakeUnit()
    unit.operational = False
    unit.why_not_operational = ["mount: (via ASCOM) - not connected", "stage: at -1, not at a preset"]
    refusal = FocusOnStarSession(unit).require_can_start(FocusOnStarParams())
    assert "not operational" in refusal and "stage: at -1" in refusal


def test_a_busy_unit_is_refused():
    unit = FakeUnit()
    unit.start_activity(UnitActivities.Guiding)
    assert "busy" in FocusOnStarSession(unit).require_can_start(FocusOnStarParams())


def test_a_missing_fibre_pixel_is_refused():
    unit = FakeUnit()
    unit.fcu_version = FcuVersion.v1
    assert "fiber_x" in FocusOnStarSession(unit).require_can_start(FocusOnStarParams())


def test_abort_clears_the_flag():
    unit = FakeUnit()
    unit.start_activity(UnitActivities.FocusingOnStar)
    FocusOnStarSession(unit).abort()
    assert not unit.is_active(UnitActivities.FocusingOnStar)


def test_the_acquisition_uses_its_own_try_limit_not_the_units(monkeypatch):
    """`acquisition_tries`, not `acquisition.tries` (20 on mast00, ~7 min to give up)."""
    monkeypatch.setattr(
        session_mod,
        "Acquisition",
        lambda **kw: SimpleNamespace(folder="f", save_corrections=lambda phase: None, **kw),
    )
    monkeypatch.setattr(session_mod, "MoveGuardian", lambda: SimpleNamespace(release_folder=lambda *a, **k: None))
    unit = FakeUnit()
    unit.unit_conf.solving = SimpleNamespace(method="AstrometryDotNet")
    unit.unit_conf.acquisition = SimpleNamespace(tries=20)
    unit.required_solver = MagicMock(name="solver")
    unit.required_solver.solve_and_correct.return_value = True
    ls = CalibrationConfig().settings.focus_on_star.model_copy(update={"acquisition_tries": 4})
    star = SimpleNamespace(ra_deg=228.67, dec_deg=32.27)

    assert FocusOnStarRun(unit, session_mod.FocusOnStarStatus())._acquire(star, ls) is True

    assert unit.required_solver.solve_and_correct.call_args.kwargs["max_tries"] == 4


def test_a_solved_run_takes_the_sky_quality_frame_and_the_session_keeps_it(scripted, monkeypatch):
    calls = []
    boxes = []

    def sky(self, st, star, near_xy, box, ls, folder):
        calls.append(near_xy)
        boxes.append(box)
        self.sky_quality = session_mod.LatestMeasuredSkyQuality(fwhm_arcsec=2.0)

    monkeypatch.setattr(FocusOnStarRun, "_sky_quality", sky)
    unit = FakeUnit()
    session = FocusOnStarSession(unit)
    unit.start_activity(UnitActivities.FocusingOnStar)
    session.do_focus_on_star(FocusOnStarParams(), folder=None)

    assert session.state.outcome == "solved"
    assert calls == [(4100.0, 2750.0)]
    assert session.sky_quality.fwhm_arcsec == 2.0
    # The frame is measured over the wider sky-quality field, not the sweep's box.
    (x0, x1, y0, y1), (sx0, sx1, sy0, sy1) = session.state.box, boxes[0]
    assert (sx1 - sx0, sy1 - sy0) == pytest.approx(((x1 - x0) * 3, (y1 - y0) * 3), abs=2)


def test_an_unsolved_run_takes_no_sky_quality_frame(scripted, monkeypatch):
    _, script, _ = scripted
    script["analysis"] = _status(best=None)
    monkeypatch.setattr(FocusOnStarRun, "_sky_quality", lambda self, *a: pytest.fail("no frame on an unsolved run"))
    session = FocusOnStarSession(FakeUnit())
    session.unit.start_activity(UnitActivities.FocusingOnStar)
    session.do_focus_on_star(FocusOnStarParams(), folder=None)
    assert session.sky_quality is None


# ---- _position_stage: the stage must actually reach its preset before we solve/focus (#412) ----


def _position_stage_run(monkeypatch, *, move_response, move_error, fcu_version=FcuVersion.v2):
    """A FocusOnStarRun whose only live parts are the stage stub and `_position_stage` itself."""
    run = object.__new__(FocusOnStarRun)
    stage = SimpleNamespace(move_to_preset=lambda _p: move_response, move_error=move_error)
    run.unit = SimpleNamespace(fcu_version=fcu_version, required_stage=stage)
    monkeypatch.setattr(FocusOnStarRun, "_wait_stage", lambda self: None)
    return run


def test_position_stage_is_ok_when_the_stage_arrives(monkeypatch):
    from common.canonical import CanonicalResponse_Ok

    run = _position_stage_run(monkeypatch, move_response=CanonicalResponse_Ok, move_error=None)
    assert run._position_stage() is None


def test_position_stage_reports_a_refused_move(monkeypatch):
    from common.canonical import CanonicalResponse

    run = _position_stage_run(monkeypatch, move_response=CanonicalResponse(errors=["out of range"]), move_error=None)
    failure = run._position_stage()
    assert failure is not None and "refused" in failure


def test_position_stage_reports_a_stop_short(monkeypatch):
    from common.canonical import CanonicalResponse_Ok

    # The move was accepted and motion ended, but the stage stopped short (move_error set).
    run = _position_stage_run(monkeypatch, move_response=CanonicalResponse_Ok, move_error="did not reach 'sky'")
    failure = run._position_stage()
    assert failure is not None and "did not reach 'sky'" in failure
