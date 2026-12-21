"""The mount runaway guard (MAST_unit#435): an axis that keeps moving with its setpoint at 0.

On mast01, 26-28 Nov 2026, a bad axis1 drive tune left axis1 swinging +-10..37 deg at up to
28 deg/s after a home, with PWI4 reporting setpoint velocity 0, `is_slewing` False and RMS
error 0. Only disconnecting the mount stopped it. Oren Ironi recorded PWI4's status at 2 Hz
through the reproduction (28 Nov, runs 1-10) and on the nights; the rows the tests replay are
extracted into `tests/data/mount_runaway/`, one CSV per segment.

The replays poll each recording every 2 s, the cadence of `Mount.ontimer`, taking the latest
row at each poll time, and run 20 start offsets 0.1 s apart, so a result does not hang on where
the poll happened to land. (The 28 Nov runs are 0.5 s apart, the 26 Nov rows 0.42 s, and the
27 Nov rows have 3-4 s gaps, so a fixed every-Nth-row stride would not be a 2 s poll.)

The thresholds (the constants in `mount.py`) were then checked against two full-speed slews
stopped mid-way on mast01, 14 Dec 2026, by `mount/abort` and by `/unit/abort`, recorded by Oren
Ironi at about 1.7 Hz: the axis moved with its setpoint at rest for one poll at most.
"""

from __future__ import annotations

import csv
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from common.activities import MountActivities
from common.utils import RepeatTimer
from failure_streaks import FailureStreaks
from mount import (
    RUNAWAY_PERSISTENCE_SECONDS,
    RUNAWAY_SPEED_DEGS_PER_SECOND,
    AxisReading,
    Mount,
    RunawayDetector,
    SpeedSource,
)

DATA = Path(__file__).resolve().parent / "data" / "mount_runaway"
POLL_SECONDS = 2.0  # Mount's RepeatTimer
PHASES = [round(0.1 * k, 1) for k in range(20)]
#: The poll lands up to one interval after the persistence time is up.
LATEST_TRIP_SECONDS = RUNAWAY_PERSISTENCE_SECONDS + 2.5

#: Recordings in which an axis ran away, and must trip on every phase.
RUNAWAYS = [
    "run01_home_then_goto_swing",  # home from target A, swing, then a goto sent into it
    "run03_home_swing",  # home from target A, swing left to grow until a hand disconnect
    "night1126_2120_home_swing",  # 26 Nov 21:20, a home that left axis1 swinging +-34 deg
]

#: Recordings of normal motion, and must not trip on any phase.
NORMAL = [
    "run02_disconnected_at_swing_onset",  # the script disconnected 4.5 s into the swing
    "run04_home_near_home_rings",  # end-of-home ringing, +-1.5 deg, damped
    "run05_home_near_home_rings",  # end-of-home ringing, +-3 deg, damped in ~5 s
    "run06_gotos",  # 16 gotos and the tracking between them
    "run07_gotos",  # 15 gotos: meridian, 50-105 deg Dec jumps
    "run08_gotos_unit_command_order",  # 12 gotos in the acquirer's and autofocus's command order
    "run09_homes_at_rest",  # after the drive fix: homes from target A at rest in 9.5 s
    "run10_homes_at_rest",
    "night1126_rerun_goto_correction_guiding",  # 26 Nov 21:12: goto, a 2' correction, guiding
    "night1127_slew_2133",  # 27 Nov, measured velocity recorded: a slew, then tracking
    "night1127_slew_2220",
    "night1214_midslew_stops",  # 14 Dec: 20 deg/s slews stopped 1 s in, by mount/abort and /unit/abort
]


def _load(name: str) -> list[dict]:
    with (DATA / f"{name}.csv").open(newline="") as f:
        return [
            {
                "t": float(row["t"]),
                "connected": row["connected"] == "1",
                "axes": [
                    AxisReading(
                        setpoint=float(row[f"setpoint{n}"]),
                        measured=float(row[f"measured{n}"]) if row[f"measured{n}"] else None,
                        position=float(row[f"position{n}"]),
                    )
                    for n in (0, 1)
                ],
            }
            for row in csv.DictReader(f)
        ]


def _with_derived_measured(rows: list[dict]) -> list[dict]:
    """Stand in a measured velocity from the 0.5 s position change, for recordings without one."""
    out = []
    for previous, row in zip(rows, rows[1:], strict=False):
        dt = row["t"] - previous["t"]
        axes = [
            AxisReading(setpoint=axis.setpoint, measured=(axis.position - before.position) / dt, position=axis.position)
            for axis, before in zip(row["axes"], previous["axes"], strict=True)
        ]
        out.append({**row, "axes": axes})
    return out


def _polls(rows: list[dict], offset: float):
    """(poll time, the latest row at or before it), every POLL_SECONDS from `offset`."""
    t, i = rows[0]["t"] + offset, 0
    while t <= rows[-1]["t"]:
        while i + 1 < len(rows) and rows[i + 1]["t"] <= t:
            i += 1
        yield t, rows[i]
        t += POLL_SECONDS


def _replay(rows: list[dict], phase: float):
    """What `Mount.ontimer` would have done at a 2 s poll: the first trip, or None."""
    detector = RunawayDetector()
    for t, row in _polls(rows, phase):
        if not row["connected"]:
            detector.reset()
            continue
        trip = detector.observe(t, row["axes"])
        if trip is not None:
            return trip
    return None


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("name", RUNAWAYS)
def test_a_recorded_runaway_trips_on_the_swinging_axis(name, phase):
    trip = _replay(_load(name), phase)

    assert trip is not None, f"{name} phase {phase}: no trip"
    assert trip.axis == 1
    assert trip.speed_degs_per_second > RUNAWAY_SPEED_DEGS_PER_SECOND
    assert RUNAWAY_PERSISTENCE_SECONDS <= trip.at_rest_for_seconds <= LATEST_TRIP_SECONDS


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("name", RUNAWAYS)
def test_a_recorded_runaway_trips_on_measured_velocity_too(name, phase):
    """The trip recordings carry no measured velocity, so the live path (PWI4 4.1.x reports it)
    is replayed with one derived from the 0.5 s position change."""
    trip = _replay(_with_derived_measured(_load(name)), phase)

    assert trip is not None, f"{name} phase {phase}: no trip"
    assert trip.axis == 1
    assert trip.source is SpeedSource.MeasuredVelocity


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("name", NORMAL)
def test_normal_motion_does_not_trip(name, phase):
    assert _replay(_load(name), phase) is None


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("name", [n for n in NORMAL if not n.startswith(("night1127", "night1214"))])
def test_normal_motion_does_not_trip_on_measured_velocity_either(name, phase):
    assert _replay(_with_derived_measured(_load(name)), phase) is None


@pytest.mark.parametrize("derived", [False, True])
def test_the_re_home_that_rang_for_13_s_is_borderline(derived):
    """The closest call in the recordings, pinned so a threshold change shows here: 26 Nov 21:22,
    a home started inside the 21:20 swing, under the bad tune. axis1 rang for ~13 s, 3.9 deg/s
    at 8 s and 1.9 deg/s at 10 s, and stopped 11 deg from home. Whether it trips depends on where
    the poll lands. Tripping on it would be right; whether missing it is acceptable is open."""
    rows = _load("night1126_2122_rehome_rings_13s")
    trips = sum(_replay(_with_derived_measured(rows) if derived else rows, phase) is not None for phase in PHASES)

    assert 0 < trips < len(PHASES), f"trips on {trips} of {len(PHASES)} offsets"


def _reading(setpoint: float = 0.0, measured: float | None = 0.0, position: float = 0.0) -> AxisReading:
    return AxisReading(setpoint=setpoint, measured=measured, position=position)


def test_measured_velocity_is_preferred_to_a_position_change_across_a_short_slew():
    """A move finished between two polls shows as a position change, not as motion now."""
    detector = RunawayDetector()
    still = _reading(position=10.0)
    detector.observe(0.0, [still, still])
    assert detector.observe(RUNAWAY_PERSISTENCE_SECONDS + 2, [_reading(position=25.0), still]) is None


def test_without_measured_velocity_the_position_change_decides():
    detector = RunawayDetector()
    detector.observe(0.0, [_reading(measured=None, position=10.0)] * 2)
    detector.observe(RUNAWAY_PERSISTENCE_SECONDS, [_reading(measured=None, position=10.0)] * 2)

    trip = detector.observe(
        RUNAWAY_PERSISTENCE_SECONDS + 2, [_reading(measured=None, position=10.0), _reading(measured=None, position=30.0)]
    )

    assert trip is not None
    assert trip.source is SpeedSource.PositionChange
    assert trip.speed_degs_per_second == pytest.approx(10.0)


def test_tracking_at_sidereal_rate_never_trips():
    detector = RunawayDetector()
    sidereal = 0.0041781
    for tick in range(600):
        position = 180.0 + sidereal * 2 * tick
        trip = detector.observe(2.0 * tick, [_reading(sidereal, sidereal, position), _reading()])
        assert trip is None


def test_a_commanded_setpoint_restarts_the_persistence_time():
    detector = RunawayDetector()
    detector.observe(0.0, [_reading(), _reading()])
    detector.observe(6.0, [_reading(), _reading(setpoint=5.0, measured=5.0)])
    assert detector.observe(10.0, [_reading(), _reading(measured=5.0)]) is None
    assert detector.observe(16.0, [_reading(), _reading(measured=5.0)]) is None
    assert detector.observe(10.0 + RUNAWAY_PERSISTENCE_SECONDS, [_reading(), _reading(measured=5.0)]) is not None


def test_an_unreported_setpoint_is_not_taken_as_zero():
    detector = RunawayDetector()
    for t in (0.0, 4.0, 8.0, 12.0):
        assert detector.observe(t, [_reading(), AxisReading(setpoint=None, measured=20.0, position=0.0)]) is None


def test_reset_forgets_how_long_the_setpoint_has_been_zero():
    detector = RunawayDetector()
    detector.observe(0.0, [_reading(), _reading()])
    detector.reset()
    assert detector.observe(RUNAWAY_PERSISTENCE_SECONDS + 2, [_reading(), _reading(measured=20.0)]) is None


# ---- the trip, through Mount.ontimer -------------------------------------------------------


def _pw_status(connected=True, setpoint1=0.0, measured1=0.0, position1=70.0):
    def axis(setpoint, measured, position):
        return SimpleNamespace(
            rms_error_arcsec=0.0,
            setpoint_velocity_degs_per_sec=setpoint,
            measured_velocity_degs_per_sec=measured,
            position_degs=position,
            is_enabled=connected,
        )

    return SimpleNamespace(
        mount=SimpleNamespace(
            is_connected=connected,
            is_slewing=False,
            is_tracking=False,
            axis0=axis(0.0, 0.0, 174.5),
            axis1=axis(setpoint1, measured1, position1),
        )
    )


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakePw:
    def __init__(self):
        self.calls: list[str] = []
        self._status = _pw_status()

    def status(self):
        return self._status

    def mount_stop(self):
        self.calls.append("mount_stop")

    def mount_tracking_off(self):
        self.calls.append("mount_tracking_off")


class Stub:
    """Enough of a Mount to run `ontimer`, `abort` and the trip; records what was done, in order."""

    def __init__(self, *, unit_abort_raises: bool = False, disconnect_disables: bool = True):
        self.calls: list[str] = []
        self._disconnect_disables = disconnect_disables
        self.activities = MountActivities(0)
        self.timings: dict = {}
        self.pw = FakePw()
        self.is_moving = False
        self.target = None
        self._connected = True
        self._warned_no_axis_velocities = False
        self._runaway_detector = RunawayDetector()
        self._runaway = None
        self._unit_abort_raises = unit_abort_raises
        self.unit = SimpleNamespace(unit_shutdown_event=SimpleNamespace(is_set=lambda: False), abort=self._unit_abort)

    @property
    def connected(self):
        return self._connected

    def disconnect(self):
        self.calls.append(f"disconnect(latched={self._runaway is not None})")
        self._connected = False
        if self._disconnect_disables:
            self.pw._status = _pw_status(connected=False)

    def _unit_abort(self):
        self.calls.append("unit.abort")
        Mount.abort(self)  # type: ignore[arg-type]
        if self._unit_abort_raises:
            raise RuntimeError("a sub-abort failed")

    def start_activity(self, activity, details=None, **kwargs):
        from common.activities import Timing

        self.activities |= activity
        self.timings[activity] = Timing()

    def end_activity(self, activity, **kwargs):
        self.activities &= ~activity

    def is_active(self, activity) -> bool:
        return bool(self.activities & activity)

    def __getattr__(self, name):
        return getattr(Mount, name).__get__(self)


@pytest.fixture
def clock(monkeypatch):
    import mount as mount_module

    fake = FakeClock()
    monkeypatch.setattr(mount_module.time, "monotonic", fake)
    return fake


def _swing(stub: Stub, clock: FakeClock, seconds: float, measured1: float = 20.0) -> None:
    """Poll every 2 s with axis1 moving at `measured1` and its setpoint at 0."""
    stub.pw._status = _pw_status(measured1=0.0)
    Mount.ontimer(stub)  # type: ignore[arg-type]
    elapsed = 0.0
    while elapsed < seconds and stub.connected:
        clock.now += 2.0
        elapsed += 2.0
        stub.pw._status = _pw_status(measured1=measured1, position1=70.0 + elapsed)
        Mount.ontimer(stub)  # type: ignore[arg-type]


def test_a_trip_latches_then_disconnects_then_aborts_the_unit(clock):
    stub = Stub()
    stub.start_activity(MountActivities.StartingUp)
    stub.start_activity(MountActivities.FindingHome)

    _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2)

    assert stub.calls == ["disconnect(latched=True)", "unit.abort"]
    assert stub._runaway is not None and stub._runaway.axis == 1


@pytest.mark.parametrize("unit_abort_raises", [False, True])
def test_no_mount_activity_is_left_raised_after_a_trip(clock, unit_abort_raises):
    """`Mount.abort` raises `Aborting` for `ontimer` to end, and `ontimer` returns early once the
    mount is disconnected (#253): the trip has to bring every flag down itself."""
    stub = Stub(unit_abort_raises=unit_abort_raises)
    for activity in (MountActivities.StartingUp, MountActivities.FindingHome, MountActivities.Moving):
        stub.start_activity(activity)

    _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2)

    assert not stub.connected
    assert stub.activities == MountActivities(0), f"left raised: {stub.activities!r}"


def test_the_trip_is_logged_as_a_degradation(clock, caplog):
    stub = Stub()

    with caplog.at_level(logging.WARNING):
        _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2, measured1=14.41)

    degraded = [r.getMessage() for r in caplog.records if r.getMessage().startswith("DEGRADED mount-runaway=")]
    assert len(degraded) == 1
    assert degraded[0].startswith("DEGRADED mount-runaway=axis1 speed=14.41deg/s source=measured-velocity at-rest-for=")


def test_slower_than_the_threshold_does_not_trip(clock):
    stub = Stub()

    _swing(stub, clock, seconds=60, measured1=RUNAWAY_SPEED_DEGS_PER_SECOND / 2)

    assert stub.connected
    assert stub.calls == []


def test_a_disconnect_resets_the_detector(clock):
    """A quiet-since from before a disconnect must not trip the first poll after reconnecting."""
    stub = Stub()
    stub.pw._status = _pw_status()
    Mount.ontimer(stub)  # type: ignore[arg-type]
    clock.now += RUNAWAY_PERSISTENCE_SECONDS
    stub._connected = False
    Mount.ontimer(stub)  # type: ignore[arg-type]
    stub._connected = True
    clock.now += 2.0
    stub.pw._status = _pw_status(measured1=20.0)

    Mount.ontimer(stub)  # type: ignore[arg-type]

    assert stub.calls == []


def test_an_axis_still_enabled_after_the_disconnect_is_reported(clock, caplog):
    """The connected setter logs and swallows a failed `mount_disable`: read the axes back."""
    stub = Stub(disconnect_disables=False)

    with caplog.at_level(logging.ERROR):
        _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2)

    assert "runaway: axis0, axis1 still enabled after the disconnect" in caplog.text
    assert stub.calls == ["disconnect(latched=True)", "unit.abort"]


def test_a_trip_during_startup_ends_startingup_and_findinghome(clock):
    """The unit then completes its startup with the mount disconnected; `Unit.startup` is unchanged."""
    stub = Stub()
    stub.start_activity(MountActivities.StartingUp)
    stub.start_activity(MountActivities.FindingHome)

    _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2)

    assert not stub.is_active(MountActivities.StartingUp)
    assert not stub.is_active(MountActivities.FindingHome)


# ---- fast moves PWI4 does not report as a slew ----------------------------------------------
#
# An interim guard run outside the unit on mast01 tripped on "setpoint above 0.5 deg/s on two
# reads while `is_slewing` is False" and fired twice on 29 Nov 2026, on two moves that were not
# runaways (values from its log). That condition describes a home, so it must never be a trigger.

#: 29 Nov 18:42:15, 1 s into the unit's startup home.
STARTUP_HOME_DEGS_PER_SECOND = 18.24
#: 29 Nov 18:51:27, a move sent to PWI4 directly, with no unit activity before it.
EXTERNAL_MOVE_DEGS_PER_SECOND = 13.68
COMMANDED_MOVE_SECONDS = 2 * RUNAWAY_PERSISTENCE_SECONDS


def _commanded_move(stub: Stub, clock: FakeClock, seconds: float, speed: float, *, reverse: bool = False) -> None:
    """Poll every 2 s with axis1 moving as commanded, `is_slewing` False; out and back if `reverse`."""
    elapsed = 0.0
    while elapsed < seconds:
        velocity = -speed if reverse and elapsed >= seconds / 2 else speed
        stub.pw._status = _pw_status(setpoint1=velocity, measured1=velocity, position1=70.0 + elapsed)
        Mount.ontimer(stub)  # type: ignore[arg-type]
        clock.now += 2.0
        elapsed += 2.0


def test_a_startup_home_does_not_trip(clock):
    stub = Stub()
    stub.start_activity(MountActivities.StartingUp)
    stub.start_activity(MountActivities.FindingHome)

    _commanded_move(stub, clock, COMMANDED_MOVE_SECONDS, STARTUP_HOME_DEGS_PER_SECOND, reverse=True)

    assert stub.connected
    assert stub.calls == []
    assert stub._runaway is None
    assert stub.is_active(MountActivities.FindingHome)


def test_a_move_commanded_in_pwi4_outside_the_unit_does_not_trip(clock):
    stub = Stub()

    _commanded_move(stub, clock, COMMANDED_MOVE_SECONDS, EXTERNAL_MOVE_DEGS_PER_SECOND)

    assert stub.connected
    assert stub.calls == []
    assert stub._runaway is None


def test_a_swing_after_a_home_trips_counting_from_the_end_of_the_home(clock):
    stub = Stub()
    stub.start_activity(MountActivities.StartingUp)
    stub.start_activity(MountActivities.FindingHome)
    _commanded_move(stub, clock, COMMANDED_MOVE_SECONDS, STARTUP_HOME_DEGS_PER_SECOND, reverse=True)
    assert stub.calls == []

    _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2, measured1=STARTUP_HOME_DEGS_PER_SECOND)

    assert stub.calls == ["disconnect(latched=True)", "unit.abort"]
    assert stub._runaway is not None
    assert RUNAWAY_PERSISTENCE_SECONDS <= stub._runaway.at_rest_for_seconds <= LATEST_TRIP_SECONDS


# ---- reporting and clearing -----------------------------------------------------------------


class ReportingStub(Stub):
    name = "mount"
    detected = False
    was_shut_down = False
    ascom: object | None = None

    def is_on(self):
        return True


def test_the_trip_comes_first_in_why_not_operational(clock):
    stub = ReportingStub()
    _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2)

    reasons = Mount.why_not_operational.fget(stub)  # type: ignore[attr-defined]

    assert reasons[0].startswith("mount: runaway: axis1 moved at ")
    assert "mount: (via PWI4) not detected" in reasons[1:]


def test_a_tripped_mount_is_not_operational_even_once_reconnected(clock):
    stub = ReportingStub()
    _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2)
    stub.detected = True
    stub.ascom = object()
    stub.pw._status = _pw_status(connected=True)
    stub._connected = True

    assert Mount.operational.fget(stub) is False  # type: ignore[attr-defined]


def _home(stub: Stub, *, at_rest: bool) -> None:
    import datetime

    stub.start_activity(MountActivities.FindingHome)
    seconds = 30 if at_rest else 200
    stub.timings[MountActivities.FindingHome].start_time -= datetime.timedelta(seconds=seconds)
    stub.pw._status = _pw_status(measured1=0.0 if at_rest else 0.5)
    Mount._end_finding_home_when_homed(stub, stub.pw._status)  # type: ignore[arg-type]


def test_a_home_that_ends_at_rest_clears_the_trip(clock, caplog):
    stub = Stub()
    _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2)
    stub._connected = True

    with caplog.at_level(logging.INFO):
        _home(stub, at_rest=True)

    assert stub._runaway is None
    assert any(r.getMessage().startswith("mount-runaway=at-rest ") for r in caplog.records)


def test_a_home_ended_at_the_ceiling_does_not_clear_the_trip(clock):
    stub = Stub()
    _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2)
    stub._connected = True

    _home(stub, at_rest=False)

    assert stub._runaway is not None


# ---- the poll survives an exception ---------------------------------------------------------


def _failing_poll(fails: list[bool]):
    def ontimer():
        if fails.pop(0):
            raise ConnectionError("PWI4 not answering")

    return SimpleNamespace(ontimer=ontimer, _ontimer_failures=FailureStreaks())


def test_an_ontimer_exception_is_logged_once_per_streak_and_does_not_raise(caplog):
    """A PWI4 outage fails every 2 s poll; one traceback, then one line when it recovers."""
    stub = _failing_poll([True, True, True, False, True])

    with caplog.at_level(logging.INFO):
        for _ in range(5):
            Mount._ontimer_guarded(stub)  # type: ignore[arg-type]

    failed = [r for r in caplog.records if "mount ontimer failed" in r.getMessage()]
    assert len(failed) == 2
    assert failed[0].exc_info is not None
    assert sum("mount ontimer recovered" in r.getMessage() for r in caplog.records) == 1


def test_the_mount_timer_keeps_polling_after_an_exception():
    """`RepeatTimer.run` has no try: one exception from its function ends the thread for good."""
    polls: list[int] = []
    again = threading.Event()

    def ontimer():
        polls.append(len(polls))
        if len(polls) == 1:
            raise ConnectionError("PWI4 not answering")
        if len(polls) >= 3:
            again.set()

    stub = SimpleNamespace(ontimer=ontimer, _ontimer_failures=FailureStreaks())
    timer = RepeatTimer(0.01, function=lambda: Mount._ontimer_guarded(stub))  # type: ignore[arg-type]
    timer.start()
    try:
        assert again.wait(5), f"polls stopped after {len(polls)}"
    finally:
        timer.cancel()


def test_connecting_or_disconnecting_resets_the_detector():
    """A shutdown and a startup can both land between two polls, so the disconnected early
    return in `ontimer` is not enough: a home's reversal must not trip on a stale quiet-since."""
    detector = RunawayDetector()
    detector.observe(0.0, [_reading(), _reading()])
    stub = SimpleNamespace(errors=[], _runaway_detector=detector, is_on=lambda: False)

    Mount.connected.fset(stub, True)  # type: ignore[attr-defined]

    assert detector.observe(RUNAWAY_PERSISTENCE_SECONDS + 2, [_reading(), _reading(measured=20.0)]) is None


def test_a_home_judged_on_is_slewing_alone_does_not_clear_the_trip(clock):
    """A PWI4 that reports no axis velocities ends FindingHome on `not is_slewing`: not at rest."""
    import datetime

    stub = Stub()
    _swing(stub, clock, seconds=RUNAWAY_PERSISTENCE_SECONDS + 2)
    stub._connected = True
    stub.start_activity(MountActivities.FindingHome)
    stub.timings[MountActivities.FindingHome].start_time -= datetime.timedelta(seconds=30)
    status = _pw_status()
    for axis in (status.mount.axis0, status.mount.axis1):
        axis.setpoint_velocity_degs_per_sec = None
        axis.measured_velocity_degs_per_sec = None

    Mount._end_finding_home_when_homed(stub, status)  # type: ignore[arg-type]

    assert not stub.is_active(MountActivities.FindingHome)
    assert stub._runaway is not None
