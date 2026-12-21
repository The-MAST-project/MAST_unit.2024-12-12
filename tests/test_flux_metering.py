"""The flux-metering spiral walk, driven end to end without hardware.

What is actually being checked is the stopping rule, because it is the part most easily
got wrong and the part whose failure is silent: a spiral circles the origin, so flux rises
and falls on every ring, and a rule that keys on "it went up then came down" stops at the
first near-pass and reports a confident wrong answer. These tests put the peak several
cells out and assert the walk finds it rather than the first local rise.

The mount, the imager and the flux meter are all fakes. The flux meter is the one the
production code already accepts by injection; the other two are here.
"""

from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from common.models.statuses import ImagerRoi
from flux_metering.flux_meter import SimulatedFluxMeter
from flux_metering.session import FluxMeteringError, FluxMeteringParams, FluxMeteringSession
from stage import StagePresetPosition


def square_spiral(n: int):
    """The cells of a square spiral, in the order PWI4 walks them.

    (0,0), then round ring 1, then ring 2 ... Only the ORDER matters here: the production
    code derives the ring from the cell it is handed rather than assuming a sequence, so
    this fake is free to differ in detail from PWI4 without invalidating the test.
    """
    x = y = 0
    yield (x, y)
    step = 1
    while True:
        for dx, dy, count in ((1, 0, step), (0, 1, step), (-1, 0, step + 1), (0, -1, step + 1)):
            for _ in range(count):
                x, y = x + dx, y + dy
                yield (x, y)
                n -= 1
                if n <= 0:
                    return
        step += 2


class FakeImager:
    """Writes a small frame where the real one would write a 94 MB one."""

    def __init__(self, shape=(64, 64)):
        self.full_frame = ImagerRoi.verbatim(x=0, y=0, width=shape[1], height=shape[0])
        self.latest_settings = None
        self.shape = shape
        self.exposures = 0

    def start_exposure(self, settings):
        self.exposures += 1
        fits.PrimaryHDU(data=np.zeros(self.shape, dtype=np.uint16)).writeto(settings.image_path, overwrite=True)
        return SimpleNamespace(failed=False, errors=None)

    def wait_for_image_saved(self):
        return None


class FakeMount:
    """Walks the spiral the fake generator dictates, and reports the cell it is on."""

    def __init__(self, cells):
        self._cells = list(cells)
        self._index = 0
        self.settles = 0
        self.spiral_restarts = 0
        self.pw = SimpleNamespace(
            mount_spiral_offset_new=self._new,
            mount_spiral_offset_next=self._next,
            status=self._status,
        )

    def _new(self, x_step_arcsec, y_step_arcsec):
        self.spiral_restarts += 1
        self.steps_commanded = (x_step_arcsec, y_step_arcsec)
        self._index = 0

    def _next(self):
        self._index += 1

    def _status(self):
        cell = self._cells[min(self._index, len(self._cells) - 1)]
        return SimpleNamespace(mount=SimpleNamespace(spiral_offset=SimpleNamespace(x=cell[0], y=cell[1])))

    def wait_until_settled(self, mode, **kwargs):
        self.settles += 1

    def status(self):
        # The full set the frame headers read. `_pointing` takes all four from ONE status
        # call, so a fake that carried only dec would make the pointing cards silently
        # absent rather than wrong -- and the tests would pass while proving nothing.
        return SimpleNamespace(
            dec_j2000_degs=41.0,
            ra_j2000_hours=13.5,
            ha_hours=0.25,
            lmst_hours=14.0,
        )


class FakeStage:
    """A folding-mirror stage that arrives after a given number of polls.

    `is_moving` is deliberately ALWAYS False -- that is the real stage's behaviour for up
    to one 2-second poll period after a move is commanded, because `move_to_preset` does
    not set it and only `ontimer` refreshes it. Any wait built on that flag falls straight
    through, which is what happened on 2026-09-02.
    """

    def __init__(self, polls_to_arrive: int = 3, arrives: bool = True):
        self._remaining = polls_to_arrive
        self._arrives = arrives
        self.moves: list = []
        self.is_moving = False
        self.position = 150000
        self.move_error = None  # set non-None to simulate a stop short of the preset (#412)
        self.homing_error = None  # set to simulate a stage that did not home at startup (#312)
        self.min_travel, self.max_travel = 0, 343544
        self.presets = {StagePresetPosition.Spec: 321297}  # inside travel; require_can_start checks it

    def at_preset(self, preset) -> bool:
        if not self._arrives:
            return False
        if self._remaining > 0:
            self._remaining -= 1
            return False
        self.position = 283350
        return True

    def move_to_preset(self, preset):
        self.moves.append(preset)


class FakeUnit:
    def __init__(self, mount, imager):
        self.mount = mount
        self.imager = imager
        self.pw = mount.pw
        self.hostname = "test-unit"
        self.unit_conf = SimpleNamespace(acquisition=SimpleNamespace(gain=170))
        self.acquirer = object()
        self.stage = FakeStage()
        self.activities = 0
        self.activities_verbal = []
        self.spiral = SimpleNamespace(is_active=False)
        self.started: list = []
        self.ended: list = []

    def is_active(self, flag):
        return bool(self.activities & flag)

    def start_activity(self, flag, **kwargs):
        self.activities |= flag
        self.started.append(flag)

    def end_activity(self, flag, **kwargs):
        self.activities &= ~flag
        self.ended.append(flag)


def _make_session(folder, peak_cell=(2, -1), cells=200, **params):
    """A session wired to fakes, writing into `folder`. See the `session` fixture."""
    mount = FakeMount(square_spiral(cells))
    unit = FakeUnit(mount, FakeImager())
    meter_kwargs = {k: params.pop(k) for k in ("peak_counts", "sigma_cells") if k in params}
    meter = SimulatedFluxMeter(peak_cell=peak_cell, **meter_kwargs)
    s = FluxMeteringSession(unit, flux_meter=meter)  # type: ignore[arg-type]
    s.params = FluxMeteringParams(**params)
    s.state.folder = str(folder)
    s._meter = meter
    # The simulator's reading follows wherever the mount says it is.
    original = s._read_spiral_offset

    def tracking_read():
        cell, ring, offset = original()
        if cell is not None:
            meter.at_cell = cell
        return cell, ring, offset

    s._read_spiral_offset = tracking_read  # type: ignore[method-assign]
    return s, unit, mount, meter


def _stub_the_mover(monkeypatch) -> None:
    """`move_ram_to_shared` is a no-op here: these frames are in a tmp directory that is
    under no configured root, and what is under test is the walk, not the mover."""
    import flux_metering.session as session_module

    monkeypatch.setattr(session_module.filer, "move_ram_to_shared", lambda *a, **k: None)


@pytest.fixture
def session(tmp_path, monkeypatch):
    """A session wired to fakes, with the mover stubbed out."""
    _stub_the_mover(monkeypatch)

    def build(**params):
        return _make_session(tmp_path, **params)

    return build


def test_it_finds_a_peak_several_cells_out(session):
    """The rule must not stop at the first rise-then-fall, which a spiral produces on every
    ring long before it reaches an off-centre peak."""
    s, _unit, _mount, _meter = session(peak_cell=(2, -1))

    terminal = s._walk_spiral()

    assert terminal == "converged"
    best = max(s.steps, key=lambda step: step.flux)
    assert best.cell == (2, -1)
    assert s.state.best_cell == (2, -1)


def test_it_walks_past_ring_one_to_get_there(session):
    """The specific failure the ring rule exists to prevent: ring 1 contains a local rise
    and fall, so a step-wise rule would stop inside it."""
    s, _unit, _mount, _meter = session(peak_cell=(3, 2))

    s._walk_spiral()

    best = max(s.steps, key=lambda step: step.flux)
    assert best.cell == (3, 2)
    assert best.ring == 3
    assert max(step.ring or 0 for step in s.steps) >= 4, "must complete a ring beyond the peak"


def test_a_centred_fibre_converges_at_the_origin(session):
    """The likely outcome for an already-calibrated unit, and the one that later
    short-circuits the correlation rather than correlating a frame with itself."""
    s, _unit, _mount, _meter = session(peak_cell=(0, 0))

    s._walk_spiral()

    assert max(s.steps, key=lambda step: step.flux).cell == (0, 0)


def test_max_rings_stops_a_search_that_will_not_converge(session):
    """A peak outside the search bound must end as `max_rings`, not as `converged` -- the
    two mean different things and only one says the arg-max is a peak."""
    s, _unit, _mount, _meter = session(peak_cell=(9, 9), sigma_cells=6.0, max_rings=2, cells=400)

    terminal = s._walk_spiral()

    assert terminal in ("max_rings", "max_radius")


def test_abort_stops_the_walk(session):
    s, _unit, _mount, _meter = session(peak_cell=(2, -1))
    s._stop.set()

    assert s._walk_spiral() == "aborted"
    assert s.steps == []


def test_saturation_is_recorded_and_does_not_stop_the_run(session):
    """Saturation is an observation, never a control action -- the run finishes and the
    result says whether the arg-max frame was clipped."""
    s, _unit, _mount, _meter = session(peak_cell=(1, 1), peak_counts=60000.0)

    terminal = s._walk_spiral()

    assert terminal == "converged"
    assert s.state.saturated_frames > 0
    assert any(step.saturated for step in s.steps)


def test_both_frames_are_written_for_every_step(session, tmp_path):
    s, _unit, _mount, _meter = session(peak_cell=(1, 0))

    s._walk_spiral()

    for step in s.steps:
        for exposure in step.exposures:
            assert (tmp_path / exposure.imager_frame).exists(), exposure.imager_frame
            assert (tmp_path / exposure.flux_frame).exists(), exposure.flux_frame
        # The step points at the pair the correlation would use.
        assert step.imager_frame == step.exposures[step.representative].imager_frame


def test_exposures_overlap_so_the_windows_can_be_checked(session):
    """The two exposures are taken in parallel and each records its own start and end, so
    the overlap is verifiable afterwards rather than assumed."""
    s, _unit, _mount, _meter = session(peak_cell=(1, 0))

    s._walk_spiral()

    for step in s.steps:
        for exposure in step.exposures:
            assert exposure.imager_started_utc <= exposure.imager_ended_utc
            assert exposure.flux_started_utc <= exposure.flux_ended_utc


def test_the_flux_exposure_follows_the_imager_exposure():
    assert FluxMeteringParams(seconds=5.0).flux_exposure_us == 5_000_000
    assert FluxMeteringParams(seconds=0.25).flux_exposure_us == 250_000


def test_the_radius_is_the_offset_on_the_sky(session):
    """The steps are sky angles in both axes (MAST_unit#136), so no cos(dec) enters."""
    s, _unit, _mount, _meter = session()

    assert s._radius_arcsec((3.0, 4.0)) == pytest.approx(5.0)


def test_the_walk_commands_an_ra_step_square_on_the_sky(session):
    """PWI4 steps the RA coordinate, so the walk widens the RA step by 1/cos(dec): at the
    fake mount's dec +41 a 10" step on the sky is 13.25" of RA."""
    s, _unit, mount, _meter = session(peak_cell=(1, 0))
    s.params.x_step_arcsec, s.params.y_step_arcsec = 10.0, 4.0

    s._walk_spiral()

    assert mount.steps_commanded == pytest.approx((10.0 / np.cos(np.radians(41.0)), 4.0))


def test_a_walk_with_no_declination_is_refused(session):
    s, unit, mount, _meter = session()
    unit.mount.status = lambda: SimpleNamespace(dec_j2000_degs=None)

    with pytest.raises(FluxMeteringError, match="declination"):
        s._walk_spiral()
    assert mount.spiral_restarts == 0


def test_the_status_is_the_typed_model_and_carries_the_steps(session):
    """`FullUnitStatus.flux_metering` is typed as this model, so the session must hand back
    the model itself -- a dict would be accepted by nothing downstream."""
    from common.models.statuses import FluxMeteringStatus

    s, _unit, _mount, _meter = session(peak_cell=(1, 0))
    s._walk_spiral()

    status = s.status()

    assert isinstance(status, FluxMeteringStatus)
    assert len(status.steps) == len(s.steps)
    assert status.best_cell == (1, 0)
    # The flux curve is plottable from the status alone, without fetching the products.
    assert all(step.flux > 0 for step in status.steps)


def test_it_nests_in_the_unit_status_without_an_envelope(session):
    """The endpoint contract's one load-bearing exception: a status returns its bare model,
    because `FullUnitStatus` types its fields as the status models and an envelope nested in
    the payload would break every consumer silently."""
    from common.models.statuses import FluxMeteringStatus, FullUnitStatus

    s, _unit, _mount, _meter = session(peak_cell=(1, 0))
    s._walk_spiral()

    full = FullUnitStatus(id=1, flux_metering=s.status())
    round_tripped = FullUnitStatus.model_validate(full.model_dump())

    assert isinstance(round_tripped.flux_metering, FluxMeteringStatus)
    assert round_tripped.flux_metering.best_cell == (1, 0)
    assert len(round_tripped.flux_metering.steps) == len(s.steps)


def test_flux_metering_is_absent_from_the_status_until_a_run_happens(session):
    """A unit that never meters flux pays nothing for the field."""
    s, _unit, _mount, _meter = session()

    assert s.has_run is False


def test_the_step_flux_is_the_median_and_names_the_nearest_frame():
    """Median, not mean: the arg-max is decided where the coupling curve is flattest, which
    is exactly where one outlier has most leverage over which cell wins."""
    flux, nearest = FluxMeteringSession.representative_of([100.0, 101.0, 5000.0])

    assert flux == 101.0, "a single wild sample must not move the step's flux"
    assert nearest == 1, "and the frame chosen must be the one that produced the median"


def test_an_odd_burst_picks_an_actual_sample():
    """With an odd count the median IS a sample, so the chosen pair is exact rather than
    nearest to an interpolated value -- the reason odd counts are preferred."""
    fluxes = [30.0, 10.0, 20.0]

    flux, nearest = FluxMeteringSession.representative_of(fluxes)

    assert flux == 20.0
    assert fluxes[nearest] == flux


def test_an_even_burst_still_resolves_to_one_frame():
    """Even counts are allowed and must not be ambiguous, even though the median is then
    interpolated and belongs to no frame."""
    flux, nearest = FluxMeteringSession.representative_of([10.0, 20.0, 30.0, 100.0])

    assert flux == 25.0
    assert nearest in (1, 2)


def test_every_step_takes_the_requested_number_of_frames(session):
    s, _unit, _mount, _meter = session(peak_cell=(1, 0), number_of_frames=3)

    s._walk_spiral()

    assert all(len(step.exposures) == 3 for step in s.steps)
    assert s.state.frames == 3 * len(s.steps)


def test_a_stalled_mover_stops_the_run_instead_of_filling_the_disk(session, monkeypatch):
    """Frames are moved to the share as they are written, so the ram disk holds only the
    backlog -- until the share stalls. Then the run must stop while frames are still whole,
    rather than fill the disk and fail part-way through writing one."""
    import flux_metering.session as session_module

    s, _unit, _mount, _meter = session(peak_cell=(1, 0))
    monkeypatch.setattr(session_module.filer, "flush", lambda **kw: False)
    monkeypatch.setattr(s, "_ram_disk_free_bytes", lambda: 100 * 1024**2)  # 100 MB left

    assert s._walk_spiral() == "disk_full"
    assert "not draining" in (s.state.last_error or "")


def test_a_transient_backlog_only_pauses_the_run(session, monkeypatch):
    """A share hiccup that the mover recovers from must not end a 40-minute run."""
    import flux_metering.session as session_module

    s, _unit, _mount, _meter = session(peak_cell=(1, 0))
    readings = iter([100 * 1024**2])  # low once, then plenty

    def free_space():
        return next(readings, 50 * 1024**3)

    monkeypatch.setattr(session_module.filer, "flush", lambda **kw: True)
    monkeypatch.setattr(s, "_ram_disk_free_bytes", free_space)

    assert s._walk_spiral() == "converged"


def test_unreadable_free_space_does_not_stop_a_run(session, monkeypatch):
    """A run must be stopped by a real answer, never by the inability to ask."""
    s, _unit, _mount, _meter = session(peak_cell=(1, 0))
    monkeypatch.setattr(s, "_ram_disk_free_bytes", lambda: None)

    assert s._walk_spiral() == "converged"


def test_step_frames_are_not_read_back(session, monkeypatch):
    """A step keeps the file name and reads only the one frame that turns out to matter, so
    nothing pays for a 94 MB read and a 374 MB float64 array per exposure."""
    s, _unit, _mount, _meter = session(peak_cell=(1, 0))
    reads: list[str] = []
    original = s._expose_imager

    def counting(file_name, read_back=False):
        reads.append(f"{file_name}:{read_back}")
        return original(file_name, read_back)

    monkeypatch.setattr(s, "_expose_imager", counting)
    s._walk_spiral()

    assert reads, "the walk must have exposed something"
    assert all(entry.endswith(":False") for entry in reads), reads


def test_the_coordinates_the_operator_actually_types_are_accepted():
    """`RA_PATTERN` accepts space-separated sexagesimal, so `float()` is not enough --
    which is how a real request with `03 08 10.142` blew up. `acquirer.py` carries a
    comment about having fixed this exact defect once already."""
    from common.parsers import parse_target

    ra, dec = parse_target("03 08 10.142", " +40 57 20.275")

    assert ra == pytest.approx(3 + 8 / 60 + 10.142 / 3600)
    assert dec == pytest.approx(40 + 57 / 60 + 20.275 / 3600)


@pytest.mark.parametrize(
    ("ra", "dec"),
    [
        ("12:30:45.123", "-45:30:00.123"),  # colon-separated
        ("12 30 45.123", "-45 30 00.123"),  # space-separated
        (12.5125, -45.5),  # already decimal
        ("12.5125", "-45.5"),  # decimal as text
    ],
)
def test_every_accepted_coordinate_form_parses(ra, dec):
    from common.parsers import parse_target

    parsed_ra, parsed_dec = parse_target(ra, dec)

    assert parsed_ra == pytest.approx(12.5125, abs=1e-4)
    assert parsed_dec == pytest.approx(-45.5, abs=1e-4)


def test_absent_coordinates_stay_absent():
    """None means 'take it from the mount', which only the acquirer can do."""
    from common.parsers import parse_target

    assert parse_target(None, None) == (None, None)


def test_an_ra_of_zero_is_a_coordinate_not_a_missing_value():
    """Truthiness would send RA 0h to the mount instead of using it."""
    from common.parsers import parse_target

    assert parse_target(0.0, 0.0) == (0.0, 0.0)


def test_a_bad_coordinate_raises_rather_than_being_guessed_at():
    from common.parsers import parse_target

    with pytest.raises(ValueError):
        parse_target("not a coordinate", None)


def test_a_moved_frame_is_read_from_the_share(tmp_path, monkeypatch):
    """The fallback is the normal path, not an edge case: frames go to the mover as they
    are written, so the arg-max frame has usually LEFT the ram disk by the time the
    correlation wants it. A first real run failed here because `change_top_to` compared
    against roots spelled POSIX-style while the folder came from pathlib with backslashes,
    so the prefix test silently missed. The real `to_top`, on roots spelled as in
    production, against a folder spelled natively -- the Windows runner's mismatch."""
    import flux_metering.session as session_module
    from common.filer import Location

    ram, shared = tmp_path / "ram", tmp_path / "shared"
    (shared / "run").mkdir(parents=True)
    (ram / "run").mkdir(parents=True)
    fits.PrimaryHDU(data=np.full((8, 8), 7, dtype=np.uint16)).writeto(shared / "run" / "step-00000-00.fits")
    monkeypatch.setattr(session_module.filer, "ram", Location(ram.as_posix()))
    monkeypatch.setattr(session_module.filer, "shared", Location(shared.as_posix()))

    s = FluxMeteringSession.__new__(FluxMeteringSession)
    s.state = session_module.FluxMeteringStatus(folder=str(ram / "run"))  # backslashes on Windows

    data = s._read_fits("step-00000-00.fits")

    assert data.shape == (8, 8)
    assert data[0][0] == 7


def test_a_frame_that_is_nowhere_says_where_it_looked(tmp_path, monkeypatch):
    import flux_metering.session as session_module

    # tmp_path is under none of the suite's filing areas, so `to_top` raises.
    s = FluxMeteringSession.__new__(FluxMeteringSession)
    s.state = session_module.FluxMeteringStatus(folder=str(tmp_path))

    with pytest.raises(session_module.FluxMeteringError, match="neither on the ram disk"):
        s._read_fits("missing.fits")


# --------------------------------------------------------------- frame headers --
#
# The ThorCam frames used to carry only the six mandatory structural keywords, so one
# separated from its run folder was anonymous -- and `flux-00007-00.fits` is a name that
# repeats in every run on the share. These pin what each frame now says about itself.


@pytest.fixture(scope="module")
def walked(tmp_path_factory):
    """A finished walk whose products sit in a properly shaped run folder.

    The folder shape matters: RUNDATE and RUNSEQ are read back out of it, so a bare
    tmp_path would omit them and the test would prove nothing.

    Built once per distinct set of parameters for the whole module, and shared. A walk is
    the expensive part of these tests -- around 8 s, nearly all of it the aperture
    photometry of each simulated frame -- and the tests using this fixture only read its
    products back; none writes to it. Six of them ask for the same default walk.
    """
    mp = pytest.MonkeyPatch()
    _stub_the_mover(mp)
    walks: dict = {}

    def build(**params):
        key = tuple(sorted(params.items()))
        if key not in walks:
            folder = tmp_path_factory.mktemp("walked") / "2026-09-01" / "FluxMetering" / "0004"
            folder.mkdir(parents=True)
            s, _unit, _mount, _meter = _make_session(folder, **params)
            s._expose_reference()
            s._walk_spiral()
            walks[key] = (s, folder)
        return walks[key]

    yield build
    mp.undo()


def _header(folder, name):
    return fits.getheader(str(folder / name))


def test_a_flux_frame_carries_the_settings_it_was_taken_with(walked):
    _s, folder = walked(flux_gain=7, flux_black_level=3)
    h = _header(folder, "flux-00000-00.fits")

    assert h["INSTRUME"] == "SimulatedFluxMeter"  # the CAMERA, not the hostname
    assert h["TELESCOP"] == "test-unit"  # the hostname belongs here
    assert h["CAMSN"] == "simulated"
    assert h["GAIN"] == 7
    assert h["CREATOR"] == "MAST flux_metering"
    assert h["DATE-OBS"] and h["DATE-END"]
    assert "EXPOSURE" not in h  # EXPTIME only; not a third convention


def test_the_black_level_is_recorded_so_the_frame_can_be_re_reduced(walked):
    """`frame_flux` subtracts it, so a frame without it cannot have its flux recomputed --
    the number needed for the sum absent from the data being summed."""
    _s, folder = walked(flux_black_level=5)
    assert _header(folder, "flux-00000-00.fits")["BLKLEVEL"] == 5


def test_a_step_frame_locates_itself_in_its_run(walked):
    _s, folder = walked()
    h = _header(folder, "flux-00000-00.fits")

    assert h["RUNDATE"] == "2026-09-01"
    assert h["RUNSEQ"] == "0004"
    assert h["STEPIDX"] == 0
    assert h["RING"] == 0
    # The one card tying this frame to the imager frame of the same exposure window; that
    # pairing otherwise exists only inside result.json.
    assert h["IMGFRAME"] == "step-00000-00.fits"


def test_the_cards_describe_the_step_being_exposed_not_the_previous_one(walked):
    """`self.state` is advanced only AFTER a step's exposures finish, so cards read off it
    would be one step stale. They come from `_measure_step`'s arguments instead."""
    s, folder = walked()
    later = next(step for step in s.steps if step.index == 3)
    h = _header(folder, "flux-00003-00.fits")

    assert h["STEPIDX"] == 3
    assert (h["CELLX"], h["CELLY"]) == tuple(later.cell)
    assert h["RING"] == later.ring


def test_the_reference_frame_omits_the_step_cards(walked):
    """Omitted, not zeroed: zeros would read as the origin cell, which is a real cell."""
    _s, folder = walked()
    h = _header(folder, "reference-flux-00.fits")

    for card in ("STEPIDX", "CELLX", "CELLY", "RING", "OFFRA", "OFFDEC"):
        assert card not in h
    # It is still identifiable as a frame of this run.
    assert h["CREATOR"] == "MAST flux_metering"
    assert h["RUNSEQ"] == "0004"
    assert h["IMGFRAME"] == "reference-00.fits"


def test_the_pointing_is_recorded_in_degrees_and_named(walked):
    _s, folder = walked()
    h = _header(folder, "flux-00000-00.fits")

    assert h["RA"] == pytest.approx(13.5 * 15)  # hours -> degrees, so nobody has to guess
    assert h["DEC"] == pytest.approx(41.0)
    assert h["EQUINOX"] == 2000.0
    assert h["RADESYS"] == "ICRS"
    assert h["HA"] == pytest.approx(0.25)
    assert h["LMST"] == pytest.approx(14.0)


def test_no_wcs_is_written(walked):
    """The ThorCam sees only the light out of the fibre and has no field. A missing card is
    an absence; a WCS would be an assertion that these pixels map to sky, and would invite a
    solver to solve it and DS9 to overlay catalogues on it."""
    _s, folder = walked()
    h = _header(folder, "flux-00000-00.fits")

    for card in ("CRVAL1", "CRVAL2", "CRPIX1", "CRPIX2", "CTYPE1", "CTYPE2", "CD1_1", "CDELT1"):
        assert card not in h


def test_an_unrequested_target_is_absent_rather_than_defaulted(walked):
    """On a skip_acquisition run no target was asked for. Absent, so a reader can tell that
    from a target that happened to be at the origin."""
    _s, folder = walked()
    assert "OBJECT" not in _header(folder, "flux-00000-00.fits")


def test_a_requested_target_is_recorded(walked):
    _s, folder = walked(ra_j2000_hours=13.5, dec_j2000_degs=41.0)
    assert "13.5" in _header(folder, "flux-00000-00.fits")["OBJECT"]


# ------------------------------------------------------------- the start guard --


def test_a_run_with_everything_present_is_allowed(session):
    """Guards the refusal tests below: if this returned a refusal they would all pass
    vacuously, on whatever reason happened to fire first."""
    s, _unit, _mount, _meter = session()
    assert s.require_can_start() is None


def test_a_run_without_a_stage_is_refused(session):
    """No stage means no folding mirror, and the fibre only sees light with the mirror in --
    so such a run would meter darkness and report it as a flux curve.

    A refusal string rather than an `assert`: asserts vanish under `python -O`, and the
    envelope renders AssertionError as an anonymous error the caller cannot act on.
    """
    s, unit, _mount, _meter = session()
    unit.stage = None

    refusal = s.require_can_start()

    assert refusal is not None
    assert "folding mirror" in refusal


def test_an_unhomed_stage_is_refused_up_front(session):
    """A stage that did not home would otherwise surface only as a 120 s move timeout mid-run (#312)."""
    s, unit, _mount, _meter = session()
    unit.stage.homing_error = "timeout during homing"

    refusal = s.require_can_start()

    assert refusal is not None and "did not home" in refusal


def test_a_spec_preset_outside_the_stage_travel_is_refused_up_front(session):
    """mast03's SPEC preset (362889) sat outside its 0..343544 travel; the move was refused and the
    run died on the 120 s timeout instead of saying so up front (#312)."""
    s, unit, _mount, _meter = session()
    unit.stage.presets = {StagePresetPosition.Spec: 999999}

    refusal = s.require_can_start()

    assert refusal is not None and "'spec' preset" in refusal and "outside the stage travel" in refusal


def test_a_second_run_is_refused_while_one_is_in_progress(session):
    s, _unit, _mount, _meter = session()
    s._thread = SimpleNamespace(is_alive=lambda: True)
    assert "already in progress" in (s.require_can_start() or "")


def test_a_run_is_refused_while_a_spiral_session_is_open(session):
    """Both drive PWI4's one spiral, and would reset it under each other (MAST_unit#385)."""
    s, unit, _mount, _meter = session()
    unit.spiral = SimpleNamespace(is_active=True)

    refusal = s.require_can_start()

    assert refusal is not None and "spiral session" in refusal


def test_a_busy_unit_is_refused_and_says_what_it_is_doing(session):
    from common.activities import UnitActivities

    s, unit, _mount, _meter = session()
    unit.activities = UnitActivities.Guiding

    refusal = s.require_can_start()

    assert refusal is not None and "busy" in refusal


# ------------------------------------------------- positioning the folding mirror --


def test_it_waits_for_the_folding_mirror_rather_than_for_is_moving(session):
    """The 2026-09-02 regression.

    `Stage.is_moving` is a plain attribute refreshed by a 2-second poll, and
    `move_to_preset` does not set it -- so `while stage.is_moving` returns immediately and
    the run exposes with the mirror still travelling. `FakeStage.is_moving` is permanently
    False, so a wait built on it would return before `at_preset` was ever true.
    """
    s, unit, _mount, _meter = session()
    unit.stage = FakeStage(polls_to_arrive=4)

    assert s._position_folding_mirror() is True
    assert unit.stage.at_preset(None) is True  # it really did arrive
    assert unit.stage.moves, "the mirror was never commanded to SPEC"


def test_a_mirror_already_at_spec_is_not_commanded(session):
    s, unit, _mount, _meter = session()
    unit.stage = FakeStage(polls_to_arrive=0)

    assert s._position_folding_mirror() is True
    assert unit.stage.moves == [], "no move was needed"


def test_a_mirror_that_never_arrives_fails_the_run(session, monkeypatch):
    """Fails with a stated reason rather than exposing into a dark fibre."""
    import flux_metering.session as session_module

    monkeypatch.setattr(session_module, "STAGE_TIMEOUT_SECONDS", 0.5)
    s, unit, _mount, _meter = session()
    unit.stage = FakeStage(arrives=False)

    assert s._position_folding_mirror() is False
    assert "did not reach SPEC" in (s.state.last_error or "")


def test_a_mirror_that_stops_short_fails_fast_with_the_reason(session):
    """A stop short of SPEC sets move_error (#412); fail at once with that reason rather than
    waiting out the whole timeout for a bare 'did not reach'."""
    s, unit, _mount, _meter = session()
    unit.stage = FakeStage(arrives=False)
    unit.stage.move_error = "move to 334889 stopped at 50000 with MVCMD_ERROR"

    assert s._position_folding_mirror() is False
    assert "stopped at 50000 with MVCMD_ERROR" in (s.state.last_error or "")


def test_a_refused_mirror_move_fails_the_run(session):
    from common.canonical import CanonicalResponse

    s, unit, _mount, _meter = session()
    unit.stage = FakeStage(arrives=False)
    unit.stage.move_to_preset = lambda preset: CanonicalResponse(errors=["out of range"])

    assert s._position_folding_mirror() is False
    assert "refused" in (s.state.last_error or "")


def test_positioning_is_visible_in_the_status(session):
    s, unit, _mount, _meter = session()
    unit.stage = FakeStage(polls_to_arrive=2)

    s._position_folding_mirror()

    assert s.state.phase == "positioning"


def test_an_abort_during_positioning_stops_the_run(session):
    s, unit, _mount, _meter = session()
    unit.stage = FakeStage(arrives=False)
    s._stop.set()

    assert s._position_folding_mirror() is False
    assert "aborted" in (s.state.last_error or "")


# ---------------------------------------------------------------- acquisition --


class FakeAcquirer:
    """Shaped like the real one: `begin` admits the run and raises `Acquiring`, and
    `run_acquisition` ends it after a delay; the endpoint spawns it on a thread and returns at
    once. The delay is the window in which "not started yet" used to read as "finished"
    (MAST_unit#316)."""

    START_DELAY_S = 0.3
    RUN_S = 0.3

    def __init__(self, unit, *, failure=None, refusal=None, admission_refusal=None):
        self.unit = unit
        self.failure = failure
        self.refusal = refusal
        self.admission_refusal = admission_refusal
        self.begun = 0
        self.requested: dict = {}
        self.finished = False

    def prepare_acquisition(self, **kwargs):
        from common.canonical import CanonicalResponse

        self.requested = kwargs
        if self.refusal is not None:
            return CanonicalResponse(errors=[self.refusal])
        return SimpleNamespace(failure=None, folder="unused")

    def begin(self, acquisition):
        from common.activities import UnitActivities

        self.begun += 1
        self.unit.start_activity(UnitActivities.Acquiring)
        return self.admission_refusal

    def run_acquisition(self, acquisition):
        from common.activities import UnitActivities

        time.sleep(self.START_DELAY_S)
        time.sleep(self.RUN_S)
        acquisition.failure = self.failure
        self.unit.end_activity(UnitActivities.Acquiring)
        self.finished = True

    def endpoint_start_acquisition_and_guiding(self, **kwargs):
        from threading import Thread

        from common.canonical import CanonicalResponse, CanonicalResponse_Ok

        prepared = self.prepare_acquisition(**kwargs)
        if isinstance(prepared, CanonicalResponse):
            return prepared
        Thread(target=self.run_acquisition, args=[prepared]).start()
        return CanonicalResponse_Ok


def test_the_run_waits_for_an_acquisition_that_starts_late(session):
    s, unit, _mount, _meter = session()
    unit.acquirer = FakeAcquirer(unit)

    assert s._acquire() is True
    assert unit.acquirer.finished, "the spiral must not start before the acquisition ends"


def test_the_acquisition_is_admitted_once_before_it_runs(session):
    s, unit, _mount, _meter = session()
    unit.acquirer = FakeAcquirer(unit)

    assert s._acquire() is True
    assert unit.acquirer.begun == 1


def test_an_acquisition_the_acquirer_refuses_fails_the_run_and_never_runs(session, monkeypatch):
    import flux_metering.session as session_module

    released: list = []
    monkeypatch.setattr(
        session_module, "MoveGuardian", lambda: SimpleNamespace(release_folder=lambda folder, **kw: released.append(folder))
    )
    s, unit, _mount, _meter = session()
    unit.acquirer = FakeAcquirer(unit, admission_refusal="an acquisition is in progress")

    assert s._acquire() is False
    assert "an acquisition is in progress" in (s.state.last_error or "")
    assert not unit.acquirer.finished
    assert released == ["unused"]


def test_an_acquisition_that_misses_tolerance_fails_the_run(session):
    s, unit, _mount, _meter = session()
    unit.acquirer = FakeAcquirer(unit, failure="phase 'SPEC' did not reach tolerance in 20 tries")

    assert s._acquire() is False
    assert "phase 'SPEC' did not reach tolerance in 20 tries" in (s.state.last_error or "")


def test_a_refused_acquisition_fails_the_run_with_the_reason(session):
    s, unit, _mount, _meter = session()
    unit.acquirer = FakeAcquirer(unit, refusal="no target coordinates were determined")

    assert s._acquire() is False
    assert "no target coordinates were determined" in (s.state.last_error or "")
    assert not unit.acquirer.finished


def test_the_acquisition_is_spec_only_and_hands_nothing_to_the_guider(session):
    s, unit, _mount, _meter = session()
    unit.acquirer = FakeAcquirer(unit)

    s._acquire()

    assert unit.acquirer.requested["skip_sky"] is True
    assert unit.acquirer.requested["handover_automatically_to_guider"] is False


def test_an_abort_during_acquisition_fails_the_run(session):
    s, unit, _mount, _meter = session()
    unit.acquirer = FakeAcquirer(unit)
    s._stop.set()

    assert s._acquire() is False
    assert "aborted" in (s.state.last_error or "")


def _run_recording_the_order(s, unit, *, leaves_mirror_at_spec: bool) -> list[str]:
    """Drive `do_acquire_and_find_max_flux` with everything after the reference stubbed,
    recording when the acquisition, the mirror and the reference happen."""
    events: list[str] = []

    class OrderedAcquirer(FakeAcquirer):
        START_DELAY_S = 0.0
        RUN_S = 0.0

        def run_acquisition(self, acquisition):
            super().run_acquisition(acquisition)
            if leaves_mirror_at_spec:
                # The real acquirer's last act on FCU v2: the mirror goes back in.
                unit.stage._remaining = 0
            events.append("acquire")

    unit.acquirer = OrderedAcquirer(unit)
    stage_move = unit.stage.move_to_preset

    def recording_move(preset):
        events.append("mirror")
        stage_move(preset)

    unit.stage.move_to_preset = recording_move
    s._expose_reference = lambda: events.append("reference")  # type: ignore[method-assign]
    s.start_solving_the_reference = lambda: None  # type: ignore[method-assign]
    s._walk_spiral = lambda: "converged"  # type: ignore[method-assign]
    s._await_reference_solve = lambda: None  # type: ignore[method-assign]
    s._measure = lambda reference: None  # type: ignore[method-assign]
    s._finish = lambda terminal: events.append(f"finish:{terminal}")  # type: ignore[method-assign]

    s.do_acquire_and_find_max_flux()
    return events


def test_the_mirror_is_not_moved_when_the_acquisition_leaves_it_in(session):
    """Putting the mirror in before acquiring was undone at once: the acquisition takes it
    out to solve and puts it back, two 42 s traverses for nothing (MAST_unit#312)."""
    s, unit, _mount, _meter = session()

    events = _run_recording_the_order(s, unit, leaves_mirror_at_spec=True)

    assert events == ["acquire", "reference", "finish:converged"]
    assert unit.stage.moves == []


def test_a_mirror_the_acquisition_left_out_is_put_in_before_the_reference(session):
    s, unit, _mount, _meter = session()

    events = _run_recording_the_order(s, unit, leaves_mirror_at_spec=False)

    assert events == ["acquire", "mirror", "reference", "finish:converged"]


def test_a_run_without_acquisition_still_puts_the_mirror_in_first(session):
    s, unit, _mount, _meter = session(skip_acquisition=True)

    events = _run_recording_the_order(s, unit, leaves_mirror_at_spec=False)

    assert events == ["mirror", "reference", "finish:converged"]


# ------------------------------------------------- solving the reference frame --


def _fake_solver(monkeypatch, *, result=None, raises=None, delay=0.0, recorder=None):
    """Stand in for MastrometryDotNet. Imported inside `do_solve_reference`, so the patch
    goes on the module it is imported FROM."""
    import solvers.mastrometry as mastrometry_module

    class FakeSolver:
        name = "mastrometry.net"  # the real backend has one; the session records it

        def solve(self, unit=None, phase=None, full_frame_input_image_path=None, **kw):
            if recorder is not None:
                recorder.append(full_frame_input_image_path)
            if delay:
                time.sleep(delay)
            if raises is not None:
                raise raises
            return result

    monkeypatch.setattr(mastrometry_module, "MastrometryDotNet", FakeSolver)


def _solution(**kw):
    from common.interfaces.solving import SolvingResult, SolvingSolution

    base = {"ra_hours": 3.967, "dec_degs": -13.51, "pixel_scale": 0.524085, "rotation_angle_degs": 158.559}
    return SolvingResult(succeeded=True, solution=SolvingSolution(**{**base, **kw}))


def _ready(session, tmp_path, name="reference-00.fits"):
    s, unit, _mount, _meter = session()
    (tmp_path / name).write_bytes(b"not really a fits, the solver is faked")
    s.state.reference_frame = name
    return s, unit


def test_a_solved_reference_is_recorded(session, tmp_path, monkeypatch):
    _fake_solver(monkeypatch, result=_solution())
    s, _unit = _ready(session, tmp_path)

    s.start_solving_the_reference()
    s._solve_thread.join(5)

    assert s._reference_solution["succeeded"] is True
    assert s._reference_solution["pixel_scale"] == pytest.approx(0.524085)
    assert s._reference_solution["rotation_angle_degs"] == pytest.approx(158.559)
    assert s._reference_solution["frame"] == "reference-00.fits"


def test_the_solve_does_not_block_the_walk(session, tmp_path, monkeypatch):
    """It runs while the spiral walks. A solve takes ~13 s against a spiral of tens of
    minutes, and nothing in the walk depends on the answer."""
    _fake_solver(monkeypatch, result=_solution(), delay=1.0)
    s, _unit = _ready(session, tmp_path)

    started = time.monotonic()
    s.start_solving_the_reference()
    returned_in = time.monotonic() - started

    assert returned_in < 0.5, "start_solving_the_reference blocked"
    assert s._solve_thread.is_alive()
    s._solve_thread.join(5)


def test_a_solver_that_raises_does_not_fail_the_run(session, tmp_path, monkeypatch):
    """A WCS is worth having and is not worth losing a spiral for."""
    _fake_solver(monkeypatch, raises=RuntimeError("solve-field is not installed"))
    s, _unit = _ready(session, tmp_path)

    s.start_solving_the_reference()
    s._solve_thread.join(5)

    assert s._reference_solution["succeeded"] is False
    assert "solve-field" in s._reference_solution["errors"][0]


def test_a_refusal_to_solve_is_recorded_rather_than_raised(session, tmp_path, monkeypatch):
    from common.interfaces.solving import SolvingResult

    _fake_solver(monkeypatch, result=SolvingResult(succeeded=False, errors=["too few sources"]))
    s, _unit = _ready(session, tmp_path)

    s.start_solving_the_reference()
    s._solve_thread.join(5)

    assert s._reference_solution["succeeded"] is False
    assert s._reference_solution["errors"] == ["too few sources"]


def test_the_solver_is_handed_the_path_and_the_frame_is_left_alone(session, tmp_path, monkeypatch):
    """The frame is an input, never an output. The backend opens it read-only and writes
    its artifacts as `<frame>,solver=<name>.fits` beside it, so the original cannot be
    overwritten -- and a full frame is 94 MB, so it is passed by path, not read in."""
    seen: list = []
    _fake_solver(monkeypatch, result=_solution(), recorder=seen)
    s, _unit = _ready(session, tmp_path)
    frame = tmp_path / "reference-00.fits"
    before = frame.read_bytes()

    s.start_solving_the_reference()
    s._solve_thread.join(5)

    assert seen == [str(frame)]
    assert frame.read_bytes() == before


def test_nothing_is_solved_when_there_is_no_reference(session, tmp_path, monkeypatch):
    _fake_solver(monkeypatch, result=_solution())
    s, _unit, _mount, _meter = session()
    s.state.reference_frame = None

    s.start_solving_the_reference()

    assert s._solve_thread is None
    assert s._reference_solution is None


# ------------------------------------------- which plate scale the conversion uses --


def _with_solution(session, pixel_scale=0.524085, succeeded=True):
    s, unit, _mount, _meter = session()
    s._reference_solution = {"succeeded": succeeded, "pixel_scale": pixel_scale}
    return s, unit


def test_the_solved_scale_wins_over_the_configured_one(session):
    """The solved value is measured from this run's own reference frame; the configured one
    is a database field that has already been wrong once (MAST_unit#138, where it sat at 0.0
    and made commanded_offset_px silently absent)."""
    from solvers.mastrometry import DOWNSAMPLE_FACTOR

    s, _unit = _with_solution(session, pixel_scale=0.524085)

    scale, source = s._effective_pixel_scale()

    assert scale == pytest.approx(0.524085 / DOWNSAMPLE_FACTOR)
    assert "solved" in source


def test_the_downsample_factor_comes_from_the_backend_not_a_hardcoded_two(session):
    """The solver reports its scale per DOWNSAMPLED pixel. Dividing by a literal 2 would go
    quietly wrong the day the backend changed it, so the constant is imported."""
    import solvers.mastrometry as mastrometry_module

    s, _unit = _with_solution(session, pixel_scale=1.0)
    original = mastrometry_module.DOWNSAMPLE_FACTOR
    try:
        mastrometry_module.DOWNSAMPLE_FACTOR = 4
        assert s._solved_pixel_scale_at_bin1() == pytest.approx(0.25)
    finally:
        mastrometry_module.DOWNSAMPLE_FACTOR = original


def test_a_run_that_did_not_solve_falls_back_to_the_configured_scale(session):
    s, unit, _mount, _meter = session()
    s._reference_solution = {"succeeded": False, "errors": ["too few sources"]}
    unit.unit_conf = SimpleNamespace(
        acquisition=SimpleNamespace(gain=170), imager=SimpleNamespace(pixel_scale_at_bin1=0.2616)
    )

    scale, source = s._effective_pixel_scale()

    assert scale == pytest.approx(0.2616)
    assert "configured" in source and "did not solve" in source


def test_neither_a_solve_nor_a_configured_scale_says_so(session):
    s, unit, _mount, _meter = session()
    unit.unit_conf = SimpleNamespace(acquisition=SimpleNamespace(gain=170), imager=SimpleNamespace(pixel_scale_at_bin1=0.0))

    scale, source = s._effective_pixel_scale()

    assert scale is None
    assert "neither" in source


def test_the_commanded_offset_uses_the_solved_scale(session):
    """The end-to-end version: the number the run checks itself against is computed from
    the measurement, not from configuration."""
    s, unit = _with_solution(session, pixel_scale=1.0)  # -> 0.5 arcsec/px at bin 1
    unit.unit_conf = SimpleNamespace(acquisition=SimpleNamespace(gain=170), imager=SimpleNamespace(pixel_scale_at_bin1=0.25))
    unit.mount.status = lambda: SimpleNamespace(dec_j2000_degs=0.0, ra_j2000_hours=0.0, ha_hours=0.0, lmst_hours=0.0)

    offset = s._commanded_offset_px((0.0, 2.0))

    # 2.0 arcsec at the SOLVED 0.5 arcsec/px = 4 px. At the configured 0.25 it would be 8.
    assert offset[1] == pytest.approx(4.0)


def test_the_solve_is_joined_before_the_correlation_needs_it(session, tmp_path, monkeypatch):
    """`_measure` converts arcsec with the solved scale, so the answer must be in before it
    runs -- not merely before the document is written, which is one line later."""
    _fake_solver(monkeypatch, result=_solution(), delay=0.4)
    s, _unit = _ready(session, tmp_path)

    s.start_solving_the_reference()
    s._await_reference_solve()

    assert s._solve_thread is not None and not s._solve_thread.is_alive()
    assert s._reference_solution["succeeded"] is True


# ------------------------------------------------- dx, dy on the sky --


def _solved(session, **cd):
    s, unit, _mount, _meter = session()
    base = {"succeeded": True, "dec_degs": -13.51, "pixel_scale": 0.524085}
    s._reference_solution = {**base, **cd}
    return s, unit


def test_the_declination_comes_from_the_solve_not_the_mount(session):
    """`_dec_degrees` reads wherever the mount is pointing WHEN ASKED, so it is right only
    while the run is happening. The solve pins it to the reference frame."""
    s, unit = _solved(session)
    unit.mount.status = lambda: SimpleNamespace(dec_j2000_degs=41.0, ra_j2000_hours=0, ha_hours=0, lmst_hours=0)

    dec, source = s._effective_dec()

    assert dec == pytest.approx(-13.51)
    assert "solved" in source


def test_the_declination_falls_back_to_the_mount_when_nothing_solved(session):
    s, unit, _mount, _meter = session()
    s._reference_solution = {"succeeded": False}

    dec, source = s._effective_dec()

    assert dec == pytest.approx(41.0)  # the fake mount's
    assert "mount" in source and "did not solve" in source


def test_the_sky_offset_uses_the_cd_matrix(session):
    """A clean 90-degree rotation with no mirror: +x on the detector is +Dec, +y is -RA."""
    from solvers.mastrometry import DOWNSAMPLE_FACTOR

    scale_deg = 0.5 / 3600.0  # 0.5 arcsec per downsampled pixel
    s, _unit = _solved(session, cd1_1=0.0, cd1_2=-scale_deg, cd2_1=scale_deg, cd2_2=0.0)

    dra, ddec, source = s._sky_offset(dx=2.0 * DOWNSAMPLE_FACTOR, dy=0.0)

    assert dra == pytest.approx(0.0)
    assert ddec == pytest.approx(1.0)  # 2 downsampled px at 0.5 arcsec
    assert "CD matrix" in source


def test_parity_is_honoured_rather_than_assumed(session):
    """The reason the CD matrix is used instead of `rotation_angle_degs`.

    These two matrices describe the SAME rotation and differ only in handedness. A
    conversion built on a rotation angle alone cannot tell them apart: it would give the
    same dRA for both -- right in magnitude, wrong in sign for one. That is the error
    section 9.1 of the design calls the likeliest bug in the whole procedure.
    """
    from solvers.mastrometry import DOWNSAMPLE_FACTOR

    scale_deg = 1.0 / 3600.0
    one_pixel = 1.0 * DOWNSAMPLE_FACTOR

    upright, _ = _solved(session, cd1_1=scale_deg, cd1_2=0.0, cd2_1=0.0, cd2_2=scale_deg)
    mirrored, _ = _solved(session, cd1_1=-scale_deg, cd1_2=0.0, cd2_1=0.0, cd2_2=scale_deg)

    upright_dra, _, _ = upright._sky_offset(dx=one_pixel, dy=0.0)
    mirrored_dra, _, _ = mirrored._sky_offset(dx=one_pixel, dy=0.0)

    assert upright_dra == pytest.approx(1.0)
    assert mirrored_dra == pytest.approx(-1.0)


def test_no_cd_matrix_means_no_sky_offset_and_a_reason(session):
    s, _unit = _solved(session)  # solved, but no CD terms
    dra, ddec, source = s._sky_offset(dx=5.0, dy=5.0)

    assert dra is None and ddec is None
    assert "no CD matrix" in source


def test_an_unsolved_reference_means_no_sky_offset_and_a_reason(session):
    s, _unit, _mount, _meter = session()
    s._reference_solution = {"succeeded": False}

    dra, ddec, source = s._sky_offset(dx=5.0, dy=5.0)

    assert dra is None and ddec is None
    assert "did not solve" in source


# --------------------------- the measurement, written into the solved frame's header --


def _solved_frame(session, tmp_path, name="reference-00,solver=mastrometry.net.fits"):
    """A session whose solve produced an artifact, with that artifact on disk."""
    s, unit, _mount, _meter = session()
    s.state.reference_frame = "reference-00.fits"
    s._solver_name = "mastrometry.net"
    s._reference_solution = {"succeeded": True, "dec_degs": -13.5}
    fits.PrimaryHDU(data=np.zeros((8, 8), dtype=np.uint16)).writeto(tmp_path / name, overwrite=True)
    return s, tmp_path / name


def _result(**kw):
    from common.models.statuses import FluxMeteringResult

    base = {"dx": 1.25, "dy": -3.5, "sky_dx_arcsec": 0.33, "sky_dy_arcsec": -0.92, "confidence": 0.87}
    return FluxMeteringResult(**{**base, **kw})


def test_the_measurement_is_written_into_the_solved_frames_header(session, tmp_path):
    s, artifact = _solved_frame(session, tmp_path)

    s.do_record_sky_offset(_result())

    h = fits.getheader(str(artifact))
    assert h["FMDXPX"] == pytest.approx(1.25)
    assert h["FMDYPX"] == pytest.approx(-3.5)
    assert h["FMDXSKY"] == pytest.approx(0.33)
    assert h["FMDYSKY"] == pytest.approx(-0.92)
    assert h["FMLOWCNF"] is False


def test_the_original_reference_frame_is_never_written_to(session, tmp_path):
    """The original is an input, and the correlation depends on it being exactly what the
    run exposed. Only the solver's own copy is annotated."""
    s, _artifact = _solved_frame(session, tmp_path)
    original = tmp_path / "reference-00.fits"
    fits.PrimaryHDU(data=np.zeros((8, 8), dtype=np.uint16)).writeto(original, overwrite=True)
    before = original.read_bytes()

    s.do_record_sky_offset(_result())

    assert original.read_bytes() == before


def test_a_missing_solved_frame_does_not_fail_the_run(session, tmp_path, monkeypatch):
    """The backend places that file from a background cleanup thread, so it may be absent.
    A header that cannot be annotated is a lost convenience, not a lost run."""
    import flux_metering.session as session_module

    monkeypatch.setattr(session_module, "SOLVED_FRAME_WAIT_SECONDS", 0.2)
    s, artifact = _solved_frame(session, tmp_path)
    artifact.unlink()

    s.do_record_sky_offset(_result())  # must not raise


def test_nothing_is_written_when_there_was_no_solve(session, tmp_path):
    s, artifact = _solved_frame(session, tmp_path)
    s._solver_name = None
    before = artifact.read_bytes()

    s.do_record_sky_offset(_result())

    assert artifact.read_bytes() == before


def test_a_low_confidence_measurement_says_so_in_the_header(session, tmp_path):
    """So a reader of the frame cannot take an unusable dx/dy at face value."""
    s, artifact = _solved_frame(session, tmp_path)

    s.do_record_sky_offset(_result(low_confidence=True, confidence=0.01))

    assert fits.getheader(str(artifact))["FMLOWCNF"] is True


# ------------------------------- the simulator must model what it stands in for --
#
# These pin geometry, not behaviour. The simulator was built for a whole-frame sum, which
# needs no geometry at all: any frame size and any spot width give a usable number. Aperture
# photometry does not, and each of these was wrong before 2026-09-14.


def test_the_simulator_frame_can_hold_the_extraction_aperture():
    """A 64x64 frame -- what this was -- cannot hold a 36 px aperture at all."""
    from flux_metering.aperture_photometry_single import DEFAULT_RADIUS
    from flux_metering.flux_meter import SimulatedFluxMeter

    ny, nx = SimulatedFluxMeter().expose().shape

    assert min(ny, nx) / 2 > DEFAULT_RADIUS, (
        f"a {DEFAULT_RADIUS:g} px aperture centred in a {nx}x{ny} frame falls off the edge"
    )


def test_the_simulator_models_the_real_fibre_width():
    """FWHM 12.7 px, which is what the fibre output measures on the real camera: 12.4-13.3 px
    across every frame of run 0006. The aperture radius is a fixed 36 px, so the spot width
    sets the enclosed-flux fraction -- a spot half the true width would make the simulator
    agree with the photometry for the wrong reason."""
    from flux_metering.flux_meter import SimulatedFluxMeter

    fwhm = 2.355 * SimulatedFluxMeter().spot_sigma_px

    assert 12.0 <= fwhm <= 13.5, f"simulated FWHM {fwhm:.1f} px is not the measured 12.4-13.3"


def test_the_simulator_does_not_report_false_saturation():
    """The aperture code counts pixels at or above 1022 -- the rail observed on the 10-bit
    Zelux. A 12-bit simulator peaking at 3000, which is what this was, reported hundreds of
    saturated pixels while sitting nowhere near its own full scale."""
    from flux_metering.aperture_photometry_single import SATURATION_ADU
    from flux_metering.flux_meter import SimulatedFluxMeter

    meter = SimulatedFluxMeter()
    frame = meter.expose()

    assert meter.saturation_level < 2 * SATURATION_ADU, "simulator full scale disagrees with the photometry's"
    assert int((frame >= SATURATION_ADU).sum()) == 0, "the default simulator must not look saturated"


def test_a_far_cell_gives_the_photometry_nothing_to_detect(session):
    """Not a defect -- the case the fallback exists for. Most of a spiral is far from the
    peak, where the fibre is dark, and the aperture code raises rather than returning zero."""
    import warnings

    import numpy as np

    from flux_metering.aperture_photometry_single import measure_single_image
    from flux_metering.flux_meter import SimulatedFluxMeter

    meter = SimulatedFluxMeter(peak_cell=(0, 0))
    meter.at_cell = (8, 0)

    with warnings.catch_warnings(), pytest.raises(RuntimeError):
        warnings.simplefilter("ignore")
        measure_single_image(np.asarray(meter.expose(), dtype=float), verbose=False)


# ------------------------------------------------ the aperture measurement itself --


def _dark_frame(shape=(256, 256), background=3.0):
    return np.full(shape, background, dtype=np.uint16)


def _spot_frame(x=100.0, y=140.0, peak=800.0, background=3.0, shape=(256, 256)):
    yy, xx = np.mgrid[0 : shape[0], 0 : shape[1]]
    data = background + peak * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2.0 * 5.4**2))
    return np.clip(data, 0, 1023).astype(np.uint16)


def test_a_detected_source_is_measured_where_it_actually_is():
    from flux_metering.flux_meter import measure_frame

    m = measure_frame(_spot_frame(x=100.0, y=140.0))

    assert m.position_source == "detected"
    assert m.x == pytest.approx(100.0, abs=1.0)
    assert m.y == pytest.approx(140.0, abs=1.0)
    assert m.net_counts > 0 and m.snr > 0


def test_the_aperture_is_redetected_per_frame():
    """Two frames with the source in different places must give two different centres --
    the measurement follows the source rather than a position fixed once."""
    from flux_metering.flux_meter import measure_frame

    a = measure_frame(_spot_frame(x=80.0, y=80.0))
    b = measure_frame(_spot_frame(x=170.0, y=120.0))

    assert a.x == pytest.approx(80.0, abs=1.0)
    assert b.x == pytest.approx(170.0, abs=1.0)


def test_a_frame_with_nothing_to_detect_falls_back_to_the_last_position():
    """Most of a spiral is far from the peak. The frame is still measured, through the same
    aperture as every other step, so the curve stays continuous and comparable."""
    from flux_metering.flux_meter import measure_frame

    m = measure_frame(_dark_frame(), last_position=(100.0, 140.0))

    assert m.position_source == "inherited"
    assert m.measured
    assert (m.x, m.y) == (100.0, 140.0)


def test_nothing_to_detect_and_no_previous_position_is_not_a_flux_of_zero():
    """The distinction the plain sum could not make. A frame that could not be measured and
    a frame containing no light give the same number under a sum, and the arg-max cannot
    tell them apart."""
    from flux_metering.flux_meter import measure_frame

    m = measure_frame(_dark_frame(), last_position=None)

    assert m.net_counts is None
    assert m.measured is False
    assert m.position_source == "none"
    assert m.error


def test_the_measurement_never_raises_on_a_hopeless_frame():
    from flux_metering.flux_meter import measure_frame

    for frame in (_dark_frame(), np.zeros((256, 256), dtype=np.uint16), _dark_frame(shape=(16, 16))):
        assert measure_frame(frame).measured in (True, False)  # the point is that it returns


def test_a_hot_pixel_far_from_the_source_does_not_enter_the_measurement():
    """It does under a whole-frame sum, at full weight."""
    from flux_metering.flux_meter import measure_frame

    clean = _spot_frame(x=100.0, y=140.0)
    fouled = clean.copy()
    fouled[20, 220] = 1023  # a corner, well outside a 36 px aperture on the source

    a, b = measure_frame(clean), measure_frame(fouled)

    assert b.net_counts == pytest.approx(a.net_counts, rel=1e-6)
    assert b.saturated_in_aperture == 0
    assert b.saturated_in_frame == 1, "but it is still visible as a whole-frame diagnostic"


def test_the_saturation_threshold_is_recorded_not_implied():
    from flux_metering.aperture_photometry_single import SATURATION_ADU
    from flux_metering.flux_meter import measure_frame

    assert measure_frame(_spot_frame()).saturation_threshold == SATURATION_ADU


def test_a_clipped_core_is_reported():
    """Fails against the old whole-frame count at 1023: this sensor rails at 1022, so
    `saturated_pixels(frame, 1023)` could never be true and argmax_saturated was dead."""
    from flux_metering.flux_meter import measure_frame

    m = measure_frame(_spot_frame(peak=5000.0))  # clips well before full scale

    assert m.saturated_in_aperture > 10, "a clipped core shows tens of pixels at the rail"


def test_an_unmeasurable_exposure_is_excluded_from_the_step_median_not_counted_as_zero():
    from flux_metering.session import FluxMeteringSession

    flux, nearest = FluxMeteringSession.representative_of([100.0, None, 102.0])

    assert flux == 101.0
    assert nearest in (0, 2)


def test_a_step_whose_exposures_all_failed_has_no_flux():
    from flux_metering.session import FluxMeteringSession

    flux, nearest = FluxMeteringSession.representative_of([None, None])

    assert flux is None
    assert nearest == 0


def _spike_frame(x=220, y=20, shape=(256, 256), background=3.0):
    """A hot pixel in an otherwise empty frame -- what run 0006's step 22 contained."""
    frame = np.full(shape, background, dtype=np.uint16)
    frame[y, x] = 1023
    return frame


def test_a_narrow_spike_is_not_accepted_as_the_fibre():
    """The defect real data found, and the reason the fallback cannot key on the backend
    raising. When segmentation finds nothing, `measure_single_image` falls back internally
    to a smoothed peak search and returns successfully -- with `detect_method` still reading
    'segment'. On run 0006 it locked onto a hot pixel at (943, 162), FWHM 1.1 px, and
    reported 1338 counts as though they were the fibre.
    """
    from flux_metering.flux_meter import measure_frame

    m = measure_frame(_spike_frame(), last_position=(100.0, 140.0))

    assert m.position_source == "inherited", "the spike must not be taken for the source"
    assert (m.x, m.y) == (100.0, 140.0)
    # Rejected on CONCENTRATION here, not width. On a noiseless frame `measure_fwhm` finds
    # no positive peak above the background and returns the configured guess of 11 px, which
    # clears any width floor -- so the width test alone would let this through. The real
    # 0006 frame, which has noise, is caught by width instead. Each covers the other's blind
    # spot, which is why both exist.
    assert m.error and "one pixel" in m.error


def test_a_rejected_spike_with_no_previous_position_is_unmeasurable():
    from flux_metering.flux_meter import measure_frame

    m = measure_frame(_spike_frame(), last_position=None)

    assert m.net_counts is None
    assert m.position_source == "none"
    assert "rejected a detection" in m.error


def test_a_real_source_is_well_clear_of_the_width_floor():
    """Guards the test above from passing by rejecting everything: the floor is 3 px and the
    fibre measures 12.4-13.3 on the real camera."""
    from flux_metering.flux_meter import MIN_PLAUSIBLE_FWHM_PX, measure_frame

    m = measure_frame(_spot_frame())

    assert m.position_source == "detected"
    assert m.fwhm_px > 2 * MIN_PLAUSIBLE_FWHM_PX


def test_the_width_floor_rejects_on_its_own():
    """The other discriminator, exercised directly.

    The concentration test above catches a spike on a clean frame; this one catches what
    real data produced. On run 0006's step 22 the backend's internal peak search found a hot
    pixel and reported FWHM 1.1 px -- noise there let `measure_fwhm` actually work, so the
    width is real and damning. Without this, removing the width check would leave every test
    passing.
    """
    from flux_metering.aperture_photometry_single import SPIKE_PEAK_FRACTION
    from flux_metering.flux_meter import _why_not_the_fibre

    data = np.full((256, 256), 3.0)
    found = {"fwhm_pix": 1.1, "x": 943.0, "y": 162.0, "net_counts": 1338.0, "radius_pix": 36.0, "bkg_level": 3.0}

    verdict = _why_not_the_fibre(data, found, SPIKE_PEAK_FRACTION)

    assert verdict and "too narrow" in verdict


def test_a_plausible_detection_is_not_rejected_by_either_test():
    """Guards both discriminators from passing by rejecting everything."""
    from flux_metering.aperture_photometry_single import SPIKE_PEAK_FRACTION
    from flux_metering.flux_meter import _why_not_the_fibre

    data = _spot_frame().astype(float)
    found = {"fwhm_pix": 12.7, "x": 100.0, "y": 140.0, "net_counts": 145000.0, "radius_pix": 36.0, "bkg_level": 3.0}

    assert _why_not_the_fibre(data, found, SPIKE_PEAK_FRACTION) is None


def test_the_exposure_model_carries_the_aperture_fields():
    """A paired-repo guard, not a formality.

    pydantic IGNORES unknown keyword arguments rather than raising, so if `common` lacks
    these fields the session would construct exposures that silently drop them and every
    other test here would still pass. That is exactly how the CD-matrix fields went onto the
    wrong SolvingSolution and took down every successful plate solve (MAST_common#113).
    """
    from common.models.statuses import FluxMeteringExposure

    e = FluxMeteringExposure(
        flux=None,
        position_source="detected",
        aperture_x=1.5,
        aperture_y=2.5,
        aperture_radius_px=36.0,
        counts_err=1.0,
        snr=2.0,
        bkg_level=2.6,
        fwhm_px=12.7,
        saturated_in_aperture=3,
        saturation_threshold=1022,
    )

    assert e.flux is None, "flux must accept None -- unmeasurable is not zero"
    assert e.position_source == "detected"
    assert e.aperture_x == 1.5
    assert e.saturation_threshold == 1022
