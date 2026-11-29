import datetime
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from logging import Logger
from typing import TYPE_CHECKING, Annotated

import win32com.client
from astropy.coordinates import Angle
from fastapi import Query
from fastapi.routing import APIRouter

from common.activities import MountActivities
from common.ascom import AscomDispatcher, ascom_run
from common.canonical import CanonicalResponse, CanonicalResponse_Ok
from common.const import Const
from common.dance import DEFAULT_STYLE, Step, dance_path
from common.dlipowerswitch import OutletDomain, SwitchedOutlet
from common.endpoints import Completion, Tier, add_api_route, endpoint, register_component_endpoints
from common.interfaces.components import Component
from common.mast_logging import get_logger
from common.models.statuses import MountStatus, SpiralSettings
from common.object_resolver import TOTAL_TIMEOUT_SECONDS, ObjectNameError, resolve_object_name
from common.parsers import (
    DEC_PATTERN,
    RA_PATTERN,
    sexagesimal_degrees_to_decimal,
    sexagesimal_hours_to_decimal,
)
from common.utils import RepeatTimer, caller_name, function_name, time_stamp
from failure_streaks import FailureStreaks
from imagers.usb_link import DEGRADED_TAG
from PlaneWave import pwi4_client

if TYPE_CHECKING:
    from unit import Unit

logger = get_logger(__name__)

#: How long after `find_home` before `ontimer` may take "at rest" as "homed": PWI4 may not
#: have started moving the axes by the next tick.
FINDING_HOME_GRACE_SECONDS = 5

#: Past this, FindingHome ends whatever the axes say, with an ERROR. Homing takes ~11 s.
FINDING_HOME_CEILING_SECONDS = 120

#: An axis whose measured velocity is below this (deg/s) counts as stopped. Homing peaks at
#: 20 deg/s; a stopped axis reads ~0.001 (mast00, 2026-10-12).
AXIS_AT_REST_DEGS_PER_SECOND = 0.01

# The runaway guard (MAST_unit#435). PROVISIONAL, all three: chosen by replaying Oren Ironi's
# 2 Hz PWI4 recordings of mast01, 26-28 Nov 2026 (tests/test_mount_runaway.py), and still to be
# measured on a unit, including a mount/stop and a /unit/abort mid-slew.
#
#: A setpoint velocity below this (deg/s) counts as "commanded to stay put". Admits sidereal
#: tracking (0.004) and the near-zero setpoints PWI4 reported during a goto sent into a swing
#: (0.0003-0.03).
RUNAWAY_SETPOINT_AT_REST_DEGS_PER_SECOND = 0.05

#: How long the setpoint must have stayed below that before motion counts as a runaway.
#: Normal end-of-move ringing (up to +-3 deg) was down to 0.07 deg/s or less 6 s after the
#: setpoint reached 0; homing passes through 0 only at its reversals.
RUNAWAY_PERSISTENCE_SECONDS = 8.0

#: An axis faster than this (deg/s) once the persistence time is up has run away. The
#: recorded runaways moved at 7-28 deg/s; every normal case was 0.07 or below by then.
RUNAWAY_SPEED_DEGS_PER_SECOND = 1.0

RUNAWAY_KEY = "mount-runaway"

# class SpiralSettings(BaseModel):
#     x: float
#     y: float
#     x_step_arcsec: float
#     y_step_arcsec: float


# class MountStatus(PowerStatus, AscomStatus, ComponentStatus):
#     errors: list[str] | None = None
#     target_verbal: str | None = None
#     tracking: bool = False
#     slewing: bool = False
#     axis0_enabled: bool = False
#     axis1_enabled: bool = False
#     ra_j2000_hours: float | None = None
#     dec_j2000_degs: float | None = None
#     ha_hours: float | None = None
#     lmst_hours: float | None = None
#     fans: bool = False
#     spiral: SpiralSettings | None = None
#     date: str | None = None


class SettleMode(StrEnum):
    SLEW = "slew"  # goto / find_home / park  (large move)
    OFFSET_STEP = "offset_step"  # discrete ra/dec_add_arcsec, spiral steps
    OFFSET_GRADUAL = "offset_gradual"  # ra/dec_add_gradual_offset_*


#: How long `wait_until_settled` waits for a commanded motion to show up, by default.
SETTLE_START_GRACE_SECONDS = 3.0

#: Following-distance tolerance for "did the slew arrive?".
#:
#: Deliberately far looser than ``wait_until_settled``'s 0.5" default, because
#: on-target following distance is WIND-DRIVEN, not a fixed offset: sampled on
#: mast02 over 20s while tracking on target (is_slewing=False), per-axis
#: ``dist_to_target`` swung between 0.06" and 5.89".  A 0.5" tolerance with
#: ``stable_samples=2`` cannot survive a gust, so the settle would burn its full
#: timeout on any breezy night and only pass in a lull.
#:
#: Neither calibration nor acquisition needs better -- focus wants the star somewhere
#: on a full frame, the shadow solve and the acquisition's first frame want a star
#: field.  This asks "did we arrive?", not "is tracking quiet?", and those are
#: different questions (the second is what PWI4's green/yellow/red RMS indicator
#: answers).
SLEW_SETTLE_TOLERANCE_ARCSEC = 10.0


_OFFSET_CHANNELS = ("ra", "dec", "axis0", "axis1", "path", "transverse")


def _max_dist_to_target_arcsec(st) -> float:
    """Largest absolute axis following-distance, in arcsec."""
    d0 = st.mount.axis0.dist_to_target_arcsec or 0.0
    d1 = st.mount.axis1.dist_to_target_arcsec or 0.0
    return max(abs(d0), abs(d1))


def _offset_channel(st, name: str):
    """Return the mount.offsets.<name>_arcsec section, or None if unavailable."""
    offsets = getattr(st.mount, "offsets", None)
    if offsets is None:  # PWI4 too old (offsets added in 4.0.11b5), or not reported
        return None
    return getattr(offsets, f"{name}_arcsec", None)


def target_as_text(target: str | tuple | None) -> str | None:
    """Render a mount target for the operator's status view.

    A tuple is an equatorial J2000 position, `(ra_hours, dec_DEGREES)`. A string is
    already human-readable and carries its own frame -- "Home", or the alt/az and
    apparent verbs, which must not render as bare RA/Dec.

    A function rather than a few lines inside `status()` so it can be tested: reading
    the declination as ARCSECONDS here displayed a target at -45.5 degrees as
    "-0:00:45.500", 3600x too small and plausible enough to go unnoticed.
    """
    if isinstance(target, str):
        return target
    if isinstance(target, tuple):
        return (
            f"[{Angle(target[0], unit='hour').to_string(unit='hour', sep=':', precision=3)}, "
            f"{Angle(target[1], unit='deg').to_string(unit='deg', sep=':', precision=3)}]"
        )
    return None


def _gradual_ramp_complete(prog) -> bool:
    """True when a gradual offset's ramp has finished.

    PWI4 reports ``gradual_offset_progress`` *signed by the offset direction*:
    a positive offset ramps 0 -> +1.0, a negative offset ramps 0 -> -1.0 (and may
    overshoot past |1| afterward). So completion is |progress| >= 1.0, not
    progress >= 1.0 -- the latter never fires for a negative-direction channel.
    A missing field (None) is treated as complete (nothing to wait for).
    """
    return prog is None or abs(prog) >= 1.0


#: The dance: how long to rest at each step, how often to look, how long one slew may take, and how long to
#: wait for a slew to start. Half a second's rest is enough: on mast02 (2026-11-25) the mount pointed within
#: 2-3" of each foxtrot step 0.5 s after PWI4 dropped `is_slewing`, as it did after 3 s.
DANCE_REST_SECONDS = 0.5
DANCE_POLL_SECONDS = 0.5
DANCE_SLEW_TIMEOUT_SECONDS = 180.0
DANCE_SLEW_START_GRACE_SECONDS = 5.0
#: How long the dance waits for a homing. `ontimer` ends `FindingHome` once the axes are at rest (~11 s), and
#: by FINDING_HOME_CEILING_SECONDS whatever they say; this outlasts that, for when `ontimer` is not running.
DANCE_HOME_TIMEOUT_SECONDS = FINDING_HOME_CEILING_SECONDS + 15.0


@dataclass(frozen=True)
class AlongsideHoming:
    """Work done while one of the dance's homings runs: the homing is not over until it is.

    `start` is called once the mount has been told to home, and returns why it could not
    start, or None. `progress` is polled with the homing and returns ``(done, error)``: done
    once the work has finished, an error once it has failed. The unit's covers are opened
    alongside the first homing and closed alongside the last (`Unit.endpoint_start_dancing`).
    """

    what: str  #: for the log and errors, e.g. "opening the covers"
    start: Callable[[], str | None]
    progress: Callable[[], tuple[bool, str | None]]


@dataclass(frozen=True)
class AxisReading:
    """One axis as one poll of PWI4 saw it. A PWI4 older than 4.0.13 reports neither velocity, and
    an axis with no setpoint is never judged, so the guard is inert there."""

    setpoint: float | None  #: deg/s
    measured: float | None  #: deg/s
    position: float  #: deg


class SpeedSource(StrEnum):
    """Where a runaway's speed came from; the value is the log token."""

    MeasuredVelocity = "measured-velocity"
    PositionChange = "position-change"


@dataclass(frozen=True)
class RunawayTrip:
    axis: int
    speed_degs_per_second: float
    source: SpeedSource
    at_rest_for_seconds: float  #: how long the setpoint had been at rest

    def reason(self) -> str:
        return (
            f"runaway: axis{self.axis} moved at {self.speed_degs_per_second:.2f} deg/s ({self.source}) "
            f"with its setpoint at rest for {self.at_rest_for_seconds:.1f}s; disconnected"
        )

    def verdict(self) -> str:
        return (
            f"{RUNAWAY_KEY}=axis{self.axis} speed={self.speed_degs_per_second:.2f}deg/s "
            f"source={self.source} at-rest-for={self.at_rest_for_seconds:.1f}s"
        )


class RunawayDetector:
    """An axis that keeps moving after it was commanded to stop (MAST_unit#435).

    After a home on mast01 (Nov 2026) axis1 swung about its setpoint at up to 28 deg/s while
    PWI4 reported setpoint velocity 0, `is_slewing` False and RMS error 0: only the measured
    velocity and the position showed it. Fed one poll at a time by `Mount.ontimer`.

    Speed is PWI4's measured velocity when it reports one, else the position change since the
    previous poll. Measured first because it is instantaneous: a short slew finished between
    two polls shows as a position change, not as motion now. The client reports the measured
    velocity whenever it reports the setpoint (both arrived in PWI4 4.0.13), so the position
    path is unreachable on the fleet today; kept PROVISIONALLY, see MAST_unit#435's PR.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._at_rest_since: list[float | None] = [None, None]
        self._previous: list[tuple[float, float] | None] = [None, None]

    def observe(self, now: float, axes: Sequence[AxisReading]) -> RunawayTrip | None:
        trip = None
        for n, axis in enumerate(axes):
            previous, self._previous[n] = self._previous[n], (now, axis.position)
            if axis.setpoint is None or abs(axis.setpoint) >= RUNAWAY_SETPOINT_AT_REST_DEGS_PER_SECOND:
                self._at_rest_since[n] = None
                continue
            since = self._at_rest_since[n]
            if since is None:
                self._at_rest_since[n] = now
                continue
            if trip is not None or now - since < RUNAWAY_PERSISTENCE_SECONDS:
                continue
            if axis.measured is not None:
                speed, source = abs(axis.measured), SpeedSource.MeasuredVelocity
            elif previous is not None and now > previous[0]:
                speed, source = abs(axis.position - previous[1]) / (now - previous[0]), SpeedSource.PositionChange
            else:
                continue
            if speed > RUNAWAY_SPEED_DEGS_PER_SECOND:
                trip = RunawayTrip(axis=n, speed_degs_per_second=speed, source=source, at_rest_for_seconds=now - since)
        return trip


#: How long after a goto `Slewing` may end without PWI4 having been seen slewing. Before it,
#: quiet axes mean "not started yet", not "arrived": the timer's first read after an alt/az
#: goto ended `Slewing` 0.03 s in on mast07 (2026-11-23), before the mount had moved.
SLEW_START_GRACE_SECONDS = 5.0


class Mount(Component, SwitchedOutlet, AscomDispatcher):
    #: Bounds for `goto_alt_az`, enforced by FastAPI/pydantic on the query parameters, so
    #: a bad value is refused before the method runs and the limits appear in the OpenAPI
    #: schema. Referenced unqualified in that signature, which works because they are
    #: defined earlier in this class body and mount.py does not use string annotations.
    #:
    #: Nothing else in this codebase bounds altitude -- not the config, not this class --
    #: so below the floor the only thing between a typo and the mount driving into its
    #: pier or the enclosure is PWI4's axis limits, whose configuration this code cannot
    #: see.
    #:
    #: 15 degrees is a conservative observing floor rather than a mechanical one. If a
    #: pointing model or a horizon test legitimately needs lower, this is the number to
    #: change -- and by then it probably belongs in unit configuration, since the useful
    #: floor depends on the local horizon.
    MIN_ALTITUDE_DEGREES = 15.0
    MAX_ALTITUDE_DEGREES = 90.0

    #: How long to wait for PWI4 to report tracking engaged or disengaged. The wait used to
    #: be unbounded, so a mount that would not engage hung its caller for ever -- including
    #: `spiral_search.start()`, which holds the session lock while it waits.
    TRACKING_TIMEOUT_SECONDS = 30

    _instance = None
    _initialized = False

    @property
    def conf(self):
        """This component's configuration, live.

        Was snapshotted in ``__init__``, which is why a value edited in the database
        reached a running unit only at the next service restart. Within one configuration
        generation this returns the same object every time, so it is a memo lookup, not a
        rebuild -- which is what makes a property affordable here.
        """
        assert self.unit is not None and self.unit.unit_conf is not None
        return self.unit.unit_conf.mount

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @property
    def logger(self) -> Logger:
        return logger

    @property
    def ascom(self) -> win32com.client.Dispatch:  # type: ignore
        return self._ascom

    def __init__(self, unit: "Unit"):  # type: ignore[name]
        if self._initialized:
            return

        self.unit = unit
        assert self.unit and self.unit.unit_conf is not None
        SwitchedOutlet.__init__(self, OutletDomain.UnitOutlets, outlet_name="Mount")
        Component.__init__(self, MountActivities)

        # Powered in every opmode (opmode-design 3, 4a): a `production` unit waits for its
        # `startup` with the mount powered. Connecting -- which energises the axes -- is
        # `startup()`'s, so the mount is not connected until then.
        if not self.is_on():
            self.start_activity(MountActivities.PoweringUp)
            try:
                self.power_on()
            finally:
                self.end_activity(MountActivities.PoweringUp)

        self._was_shut_down: bool = False
        # `_end_finding_home_when_homed` warns once if PWI4 reports no axis velocities.
        self._warned_no_axis_velocities: bool = False
        self.last_axis0_position_degrees: int = -99999
        self.last_axis1_position_degrees: int = -99999
        self.default_guide_rate_degs_per_second = 0.002083  # degs/sec
        self.guide_rate_degs_per_second: float
        self.guide_rate_degs_per_ms: float

        self.pw: pwi4_client.PWI4 = pwi4_client.PWI4()
        self._ascom = win32com.client.Dispatch(self.conf.ascom_driver)
        #
        # Starting with PWI4 version 4.0.99 beta 22 it will be possible to query the ASCOM driver about
        #  the GuideRate for RightAscension and Declination.  The DriverVersion shows 1.0 (disregarding the PWI4
        #  version) so we need to use the default rate.
        #
        self.guide_rate_degs_per_second = self.default_guide_rate_degs_per_second
        self.guide_rate_degs_per_ms = self.guide_rate_degs_per_second / 1000
        self._runaway_detector = RunawayDetector()
        # Set by a runaway trip, cleared only by a home that ends at rest. In memory: a service
        # restart clears it (PROVISIONAL, MAST_unit#435).
        self._runaway: RunawayTrip | None = None
        self._ontimer_failures = FailureStreaks()
        self.timer: RepeatTimer = RepeatTimer(2, function=self._ontimer_guarded)
        self.timer.name = "mount-timer-thread"
        self.timer.start()

        self.errors = []
        self.target: str | tuple | None = None

        self.is_moving: bool = False

        self._initialized = True
        logger.info("initialized")

    def connect(self):
        """
        Connects to the MAST mount controller
        """
        if not self.is_on():
            self.power_on()
        self.connected = True
        return CanonicalResponse_Ok

    def disconnect(self):
        """
        Disconnects from the MAST mount controller
        """
        if self.is_on():
            self.connected = False
        return CanonicalResponse_Ok

    @property
    def connected(self) -> bool:
        st = self.pw.status()
        response = ascom_run(self, "Connected", no_entry_log=True)
        return (
            self.ascom
            and (response.succeeded and response.value)
            and st.mount.is_connected  # type: ignore
            and st.mount.axis0.is_enabled  # type: ignore
            and st.mount.axis1.is_enabled  # type: ignore
        )

    @connected.setter
    def connected(self, value):  # noqa: C901
        self.errors = []
        self._runaway_detector.reset()
        if not self.is_on():
            self.errors.append("not powered")
            return

        st = self.pw.status()
        try:
            if value:
                response = ascom_run(self, "Connected = True")
                if response.failed:
                    self.errors.append("could not ASCOM connect")
                    logger.error(f"failed to ASCOM connect (failure='{response.failure}')")
                if not st.mount.is_connected:  # type: ignore
                    self.pw.mount_connect()
                if not st.mount.axis0.is_enabled:  # type: ignore
                    self.pw.mount_enable(0)
                if not st.mount.axis1.is_enabled:  # type: ignore
                    self.pw.mount_enable(1)
                logger.info(f"connected = {value}, axes enabled")
            else:
                if st.mount.axis0.is_enabled:  # type: ignore
                    self.pw.mount_disable(0)
                if st.mount.axis1.is_enabled:  # type: ignore
                    self.pw.mount_disable(1)
                self.pw.mount_disconnect()
                response = ascom_run(self, "Connected = False")
                if response.failed:
                    self.errors.append(response.failure)
                logger.info(f"connected = {value}, axes disabled, disconnected")
        except Exception:
            logger.exception("mount connect/disconnect failed")

    @endpoint(tier=Tier.INTERFACE, completion=MountActivities.StartingUp)
    def startup(self):
        """
        Performs the MAST startup routine (power ON, fans on and find home)
        """
        if not self.connected:
            self.connect()
        if not self.detected:
            return CanonicalResponse(errors=[f"{function_name()}: mount not detected"])
        self.start_activity(MountActivities.StartingUp)
        self._was_shut_down = False
        self.pw.request("/fans/on")
        self.find_home()
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.INTERFACE, completion=MountActivities.ShuttingDown)
    def shutdown(self):
        """
        Performs the **MAST** mount shutdown routine: fans off, disconnect. The outlet stays on,
        ready for `startup()` again or `powerdown()` -- unless the unit's
        `power_down_on_shutdown` is set, in which case this powers down too (opmode-design 4a).

        `ShuttingDown` is raised for the duration and **ended here**, not from `ontimer`.
        That is the same shape `Focuser.shutdown()` uses, and for the same reason: this is
        the disconnect side, and `ontimer` returns early while disconnected, so a flag left
        for it to finish can never be cleared (MAST_unit#193, #253). The flag matters --
        `is_shutting_down` is part of the `Component` contract, and the sequence below is
        several round-trips of real hardware work, so a concurrent reader of `/unit/status`
        sees which component is going down.

        **No park.** MAST has no defined park position: disconnecting disables both axes and
        the OTA settles on its own balance, and `startup()` re-homes on the way back up, so
        the resting position never has to be remembered. `park()` remains as a deliberate
        operator route, but it is not part of this flow.

        The previous order made `ShuttingDown` impossible to clear, in two independent ways.
        It disconnected first, so `park()`'s own `if self.connected:` no-oped and `Parking`
        never started; and `ontimer`'s early return made the block that ends `Parking` and
        `ShuttingDown` unreachable regardless. `Mount.powerdown()` then spun on an unbounded
        wait, and because `Unit.power_all_off()` walks the components serially with the mount
        second of six, the imager, covers, focuser and stage never powered down at all.
        """
        self.start_activity(MountActivities.ShuttingDown)
        try:
            self.pw.request("/fans/off")
            with suppress(Exception):
                self.stop_tracking()
            if self.connected:
                self.disconnect()
            self._was_shut_down = True
        finally:
            self._end_every_activity()
        # Not when powerdown() is what called us: it powers off itself, after we return.
        if self._power_down_on_shutdown() and not self.is_active(MountActivities.PoweringDown):
            self.powerdown()
        return CanonicalResponse_Ok

    def _power_down_on_shutdown(self) -> bool:
        conf = getattr(getattr(self, "unit", None), "unit_conf", None)
        return bool(getattr(conf, "power_down_on_shutdown", False))

    def _end_every_activity(self) -> None:
        """End every mount activity still raised. Disconnecting is the last moment any of
        them can come down.

        `ontimer` ends `Moving`, `FindingHome`, `StartingUp`, `Parking`, `ShuttingDown`,
        `Slewing` and `Aborting` -- and every one of those sits below its
        `if not self.connected: return`. So a shutdown that interrupts a slew, a find_home
        or an abort strands that flag for the rest of the process lifetime, and the mount
        reports work in progress that stopped when it was powered off (MAST_unit#193, #253).

        Ending `ShuttingDown` alone was not enough, and enumerating the others would rot the
        first time one is added: everything raised goes down, because after this nothing can
        take it down.
        """
        for activity in MountActivities:
            if self.is_active(activity):
                self.end_activity(activity)

    @property
    def is_shutting_down(self) -> bool:
        return self.is_active(MountActivities.ShuttingDown)

    @endpoint(tier=Tier.OPERATION, completion=MountActivities.PoweringDown)
    def powerdown(self):
        """Shut the mount down if it has not been, then make sure the outlet is off.

        No wait: `shutdown()` ends `ShuttingDown` in a `finally`, so by the time it returns
        the flag is down whether it succeeded or raised. The
        `while self.is_shutting_down: time.sleep(1)` this replaces had no deadline at all, so
        a flag that could never clear hung this call for ever -- and with it
        `Unit.power_all_off()`, which walks the components in series (MAST_unit#193).
        """
        self.start_activity(MountActivities.PoweringDown)
        try:
            # shutdown() is synchronous and ends its own flags, so there is nothing to wait on.
            if not self._was_shut_down:
                self.shutdown()
            self.power_off()
        finally:
            self.end_activity(MountActivities.PoweringDown)
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=MountActivities.Parking)
    def park(self):
        """
        Parks the **MAST** mount.

        A deliberate operator route, not part of `shutdown()` -- see there for why MAST
        does not park on the way down.

        Refuses when disconnected rather than answering Ok having done nothing: a park
        needs a connected mount, `Parking` is only ended from `ontimer`, and `ontimer`
        itself returns early while disconnected, so the caller would otherwise be told a
        move had started and then wait on a flag that cannot clear (MAST_unit#193, #253).
        """
        if not self.connected:
            return CanonicalResponse(errors=[f"{function_name()}: mount not connected"])
        self.start_activity(MountActivities.Parking)
        self.stop_tracking()
        self.pw.mount_park()
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=MountActivities.FindingHome)
    def find_home(self):
        """
        Tells the MAST mount to find it's HOME indexes
        """
        if self.connected:
            self.target = "Home"
            self.start_activity(MountActivities.FindingHome)
            self.last_axis0_position_degrees = -99999
            self.last_axis1_position_degrees = -99999
            self.pw.mount_find_home()
        return CanonicalResponse_Ok

    def _ontimer_guarded(self) -> None:
        """The mount timer's function. `RepeatTimer.run` has no try, so one exception out of
        `ontimer` (a PWI4 or ASCOM read failing) would end the poll, and the runaway guard with
        it, for the rest of the process."""
        try:
            self.ontimer()
        except Exception:
            if self._ontimer_failures.begins("ontimer"):
                logger.exception("mount ontimer failed; polling continues, repeats not logged")
            return
        if self._ontimer_failures.ends("ontimer"):
            logger.info("mount ontimer recovered")

    def ontimer(self):
        if self.unit.unit_shutdown_event.is_set():
            self.timer.cancel()
            return

        if not self.connected:
            # NOTHING BELOW RUNS WHILE DISCONNECTED, so no mount activity can be ended
            # here once the mount is down. An operation that disconnects must therefore
            # clear its own flags before returning rather than declaring an activity for
            # `ontimer` to finish -- which is what `shutdown()` was doing wrong, and what
            # made `ShuttingDown` unclearable (MAST_unit#193, #253).
            self._runaway_detector.reset()
            return

        status = self.pw.status()

        if self._trip_if_running_away(status):
            return

        was_moving = self.is_moving
        assert status.mount is not None
        self.is_moving = (
            status.mount.axis0.rms_error_arcsec > 3.0  # type: ignore   # was 1.0, TODO: make it a configurable parameter
            or status.mount.axis1.rms_error_arcsec > 1.0  # type: ignore  # TODO: make it a configurable parameter
        )
        if was_moving and not self.is_moving:
            self.end_activity(MountActivities.Moving)
        elif not was_moving and self.is_moving:
            self.start_activity(
                MountActivities.Moving,
                details=([f"target={self.target}" if self.target else "unsolicited movement"]),
            )

        self._end_finding_home_when_homed(status)

        if self.is_active(MountActivities.Parking) and not self.is_moving:
            self.end_activity(MountActivities.Parking)
            self.target = None
            if self.is_active(MountActivities.ShuttingDown):
                self.end_activity(MountActivities.ShuttingDown)
                self._was_shut_down = True
                self.power_off()

        if status.mount.is_slewing:  # type: ignore
            self._slew_seen = True
        if self.is_active(MountActivities.Slewing) and not self.is_moving and self._slew_may_have_ended():
            self.end_activity(MountActivities.Slewing)
            self.target = None

        self._end_abort_when_at_rest(status)

    def _trip_if_running_away(self, status) -> bool:
        """Take a runaway mount out of motion and out of service; True if it tripped.

        The order is PROVISIONAL (MAST_unit#435). Disconnecting disables both axes, which
        stopped the swing every time it was tried; on 26 Nov `mount/abort` and `/unit/abort` did
        not, as a stop commands the zero setpoint the axis already had. The unit's abort then unwinds
        acquisition, autofocus, guiding and exposures. Last, every mount flag comes down:
        `Mount.abort` raises `Aborting` for this poll to end, and the poll returns early
        from now on (MAST_unit#253).
        """
        axes = (status.mount.axis0, status.mount.axis1)  # type: ignore
        trip = self._runaway_detector.observe(
            time.monotonic(),
            [
                AxisReading(
                    setpoint=axis.setpoint_velocity_degs_per_sec,
                    measured=axis.measured_velocity_degs_per_sec,
                    position=axis.position_degs,
                )
                for axis in axes
            ],
        )
        if trip is None:
            return False

        self._runaway = trip
        logger.warning(f"{DEGRADED_TAG} {trip.verdict()} disconnecting the mount and aborting the unit")
        try:
            try:
                self.disconnect()
            except Exception:  # noqa: BLE001 -- a failed disconnect must not skip the abort
                logger.exception("runaway: disconnecting the mount failed")
            self._report_axes_still_enabled()
            try:
                self.unit.abort()
            except Exception:  # noqa: BLE001 -- nor skip ending the mount's flags
                logger.exception("runaway: aborting the unit failed")
        finally:
            self._end_every_activity()
            self._runaway_detector.reset()
        return True

    def _report_axes_still_enabled(self) -> None:
        """The connected setter logs and swallows a PWI4 failure, so read back what the disconnect did."""
        try:
            st = self.pw.status()
            enabled = [n for n, axis in enumerate((st.mount.axis0, st.mount.axis1)) if axis.is_enabled]  # type: ignore
        except Exception:  # noqa: BLE001 -- the check must not skip ending the mount's flags
            logger.exception("runaway: could not read the axes back after the disconnect")
            return
        if enabled:
            names = ", ".join(f"axis{n}" for n in enabled)
            logger.error(f"runaway: {names} still enabled after the disconnect; it may still be moving")

    def _start_slewing(self) -> None:
        """Raise `Slewing` for a goto about to be sent, and restart the evidence that it began."""
        self._slew_commanded_at = time.monotonic()
        self._slew_seen = False
        self.start_activity(MountActivities.Slewing, details=[f"target={self.target}"])

    def _slew_may_have_ended(self) -> bool:
        """Whether quiet axes can mean the slew is over: PWI4 was seen slewing, or the grace is up."""
        commanded = getattr(self, "_slew_commanded_at", None)
        return (
            getattr(self, "_slew_seen", True)
            or commanded is None
            or time.monotonic() - commanded >= SLEW_START_GRACE_SECONDS
        )

    def axes_report(self) -> str:
        """Each axis's position, its target, how far off it is and its servo error -- for a log line."""
        try:
            axes = self.pw.status().mount.axis  # type: ignore
            return ", ".join(
                f"axis{i} {a.position_degs:.4f} deg (target {a.target_mech_position_degs:.4f}, "
                f'off {a.dist_to_target_arcsec:.1f}", servo error {a.servo_error_arcsec:.1f}")'
                for i, a in enumerate(axes)
            )
        except Exception as ex:  # noqa: BLE001 -- diagnostics only
            return f"axes unknown ({ex!r})"

    def axis_positions(self) -> tuple[float, ...] | None:
        """The axes' positions, degrees, or None if PWI4 cannot say."""
        try:
            return tuple(a.position_degs for a in self.pw.status().mount.axis)  # type: ignore
        except Exception:  # noqa: BLE001 -- diagnostics only
            return None

    def stop_slew(self) -> None:
        """Stop the mount and end `Slewing`: a slew given up on must not stay held by PWI4."""
        try:
            self.pw.mount_stop()
        finally:
            if self.is_active(MountActivities.Slewing):
                self.end_activity(MountActivities.Slewing)
            self.target = None

    def _end_finding_home_when_homed(self, status) -> None:
        """End `FindingHome` (and `StartingUp` with it) once PWI4 has finished the homing
        trajectory and the axes have stopped.

        Homed means, after FINDING_HOME_GRACE_SECONDS: not `is_slewing`, both axes' setpoint
        velocity exactly 0 (PWI4 commands nothing more), and both measured velocities below
        AXIS_AT_REST_DEGS_PER_SECOND (they have actually stopped). Recorded on mast00,
        2026-10-12: homing sweeps each axis out and back at up to 20 deg/s for ~11 s; the
        setpoint passes through zero at each reversal but never rests on it, and there the
        measured velocity lags far behind, so the pair cannot be fooled by a tick landing on a
        reversal. `is_slewing` stays False throughout homing -- ending on it alone (with the
        grace) let FindingHome end 4.5 s early, with an axis still at 20 deg/s.

        Two fallbacks. A PWI4 that does not report the axis velocities (they arrived in
        4.0.13) gets the old rule, `not is_slewing`, with one WARNING. And past
        FINDING_HOME_CEILING_SECONDS the flag ends regardless, with an ERROR naming the
        values, so a setpoint held non-zero cannot keep it up for good.
        """
        if not self.is_active(MountActivities.FindingHome):
            return
        started = self.timings[MountActivities.FindingHome].start_time
        elapsed = (datetime.datetime.now(datetime.UTC) - started).total_seconds()
        if elapsed < FINDING_HOME_GRACE_SECONDS:
            return

        axes = (status.mount.axis0, status.mount.axis1)  # type: ignore
        setpoints = [axis.setpoint_velocity_degs_per_sec for axis in axes]
        measured = [axis.measured_velocity_degs_per_sec for axis in axes]
        slewing = bool(status.mount.is_slewing)  # type: ignore

        at_rest = False
        if None in setpoints or None in measured:
            if not self._warned_no_axis_velocities:
                logger.warning("PWI4 reports no axis velocities; ending FindingHome on `is_slewing` alone")
                self._warned_no_axis_velocities = True
            homed = not slewing
        else:
            homed = at_rest = (
                not slewing
                and all(setpoint == 0.0 for setpoint in setpoints)
                and all(abs(velocity) < AXIS_AT_REST_DEGS_PER_SECOND for velocity in measured)
            )

        if not homed:
            if elapsed < FINDING_HOME_CEILING_SECONDS:
                return
            logger.error(
                f"FindingHome not at rest after {elapsed:.0f}s "
                f"(setpoints={setpoints}, measured={measured}, is_slewing={slewing}); ending it anyway"
            )

        if at_rest:
            # Only a home seen to end at rest clears a runaway trip (PROVISIONAL, MAST_unit#435).
            self._runaway = None
            logger.info(f"{RUNAWAY_KEY}=at-rest home-ended-after={elapsed:.1f}s")

        self.end_activity(MountActivities.FindingHome)
        self.target = None
        if self.is_active(MountActivities.StartingUp):
            self.end_activity(MountActivities.StartingUp)

    def _end_abort_when_at_rest(self, status) -> None:
        """End `Aborting` once the mount is stopped: no commanded slew, no residual motion."""
        if not self.is_active(MountActivities.Aborting):
            return

        if not self.is_moving and not status.mount.is_slewing:  # type: ignore
            self.end_activity(MountActivities.Aborting)

    @property
    def is_tracking(self) -> bool:
        if not self.connected:
            return False
        st = self.pw.status()
        return st.mount.is_tracking  # type: ignore

    def wait_until_settled(
        self,
        mode: SettleMode,
        *,
        channels: tuple[str, ...] = ("ra", "dec"),
        dist_tolerance_arcsec: float = 0.5,
        stable_samples: int = 2,
        start_grace_seconds: float = SETTLE_START_GRACE_SECONDS,
        poll_seconds: float = 1.0,
        timeout_seconds: float = 120.0,
    ) -> bool:
        """
        Block until the mount finishes the most recently commanded motion of the
        given `mode`, then return True; return False on timeout (logged).

        Replaces the ``while self.is_moving: sleep()`` idiom, which only detects
        slew-class moves (axis rms_error > threshold) and cannot see gentle
        gradual offsets or small discrete offsets -- so it must not be used as a
        settle gate after ``mount_offset(...)``.

        SLEW           -> wait for PWI4 mount.is_slewing to clear, then dist settle.
        OFFSET_STEP    -> wait for dist_to_target to spike then settle (discrete
                          add_arcsec / spiral steps).
        OFFSET_GRADUAL -> wait for the COMMANDED `channels`' gradual_offset_progress
                          to reach 1.0, with a start-of-ramp race guard.
                          (dist_to_target can't see a ramp the servo follows.)

        TODO: source dist_tolerance_arcsec / stable_samples from unit_conf.
        """
        op = "wait_until_settled"
        if not self.connected:
            logger.warning(f"{op}: mount not connected; nothing to wait for")
            return True

        logger.info(
            f"{op}: start mode={mode} channels={channels} "
            f'tol={dist_tolerance_arcsec:.3f}" stable_samples={stable_samples} '
            f"grace={start_grace_seconds:.1f}s poll={poll_seconds:.1f}s "
            f"timeout={timeout_seconds:.0f}s"
        )

        deadline = time.monotonic() + timeout_seconds

        if mode is SettleMode.SLEW:
            return self._wait_slew(
                dist_tolerance_arcsec,
                stable_samples,
                start_grace_seconds,
                poll_seconds,
                deadline,
                op,
            )
        if mode is SettleMode.OFFSET_STEP:
            return self._wait_offset_step(
                dist_tolerance_arcsec,
                stable_samples,
                start_grace_seconds,
                poll_seconds,
                deadline,
                op,
            )
        if mode is SettleMode.OFFSET_GRADUAL:
            return self._wait_offset_gradual(
                channels,
                dist_tolerance_arcsec,
                stable_samples,
                start_grace_seconds,
                poll_seconds,
                deadline,
                op,
            )
        raise ValueError(f"{op}: unknown mode {mode!r}")

    def _deadline_passed(self, deadline: float, op: str) -> bool:
        if time.monotonic() >= deadline:
            logger.error(f"{op}: TIMEOUT")
            return True
        return False

    def _wait_slew(
        self,
        dist_tolerance_arcsec: float,
        stable_samples: int,
        start_grace_seconds: float,
        poll_seconds: float,
        deadline: float,
        op: str,
    ) -> bool:
        # Phase A: confirm the slew actually started (guards stale is_slewing=False).
        # Checked at least once, so a caller arriving after the grace has run out
        # (start_grace_seconds=0) still waits out a slew that is in progress.
        grace_end = time.monotonic() + start_grace_seconds
        started = False
        while True:
            if self.pw.status().mount.is_slewing:  # type: ignore
                started = True
                break
            if time.monotonic() >= grace_end:
                break
            time.sleep(poll_seconds)
        # Phase B: wait for the slew to clear.
        if started:
            logger.info(f"{op}(SLEW): slew detected; waiting for it to clear")
            while self.pw.status().mount.is_slewing:  # type: ignore
                if self._deadline_passed(deadline, f"{op}(SLEW)"):
                    return False
                time.sleep(poll_seconds)
            logger.info(f"{op}(SLEW): is_slewing cleared")
        elif start_grace_seconds <= 0:
            logger.info(f"{op}(SLEW): no slew in progress; proceeding to dist settle")
        else:
            logger.warning(
                f"{op}(SLEW): slew not observed within {start_grace_seconds:.1f}s grace; proceeding to dist settle"
            )
        # Phase C: settle on following-distance.
        return self._wait_dist_settle(dist_tolerance_arcsec, stable_samples, poll_seconds, deadline, op)

    def _wait_offset_step(
        self,
        dist_tolerance_arcsec: float,
        stable_samples: int,
        start_grace_seconds: float,
        poll_seconds: float,
        deadline: float,
        op: str,
    ) -> bool:
        # Phase A: confirm the step registered (dist spikes); else grace out
        # so a tiny sub-tolerance step does not hang here.
        grace_end = time.monotonic() + start_grace_seconds
        spiked = False
        while time.monotonic() < grace_end:
            dist = _max_dist_to_target_arcsec(self.pw.status())
            if dist > dist_tolerance_arcsec:
                logger.info(f'{op}(OFFSET_STEP): step registered (dist_to_target={dist:.3f}" > tol)')
                spiked = True
                break
            time.sleep(poll_seconds)
        if not spiked:
            logger.info(
                f"{op}(OFFSET_STEP): no dist spike within "
                f"{start_grace_seconds:.1f}s grace (sub-tolerance step); "
                f"proceeding to settle"
            )
        # Phase B: settle.
        return self._wait_dist_settle(dist_tolerance_arcsec, stable_samples, poll_seconds, deadline, op)

    def _wait_offset_gradual(
        self,
        channels: tuple[str, ...],
        dist_tolerance_arcsec: float,
        stable_samples: int,
        start_grace_seconds: float,
        poll_seconds: float,
        deadline: float,
        op: str,
    ) -> bool:
        chans = [c for c in channels if c in _OFFSET_CHANNELS]
        if not chans:
            logger.warning(f"{op}: no valid gradual channels in {channels!r}; not waiting")
            return True

        st0 = self.pw.status()
        if _offset_channel(st0, chans[0]) is None:
            logger.warning(f"{op}: PWI4 does not report mount.offsets; falling back to dist settle")
            return self._wait_dist_settle(dist_tolerance_arcsec, stable_samples, poll_seconds, deadline, op)

        baseline_total = {c: (getattr(_offset_channel(st0, c), "total", 0.0) or 0.0) for c in chans}

        # Phase A: confirm each commanded channel's ramp has started.
        self._wait_gradual_ramp_start(chans, baseline_total, start_grace_seconds, poll_seconds, op)

        # Phase B: wait for every commanded channel's ramp to complete.
        while True:
            if self._deadline_passed(deadline, f"{op}(OFFSET_GRADUAL)"):
                return False
            st = self.pw.status()
            progresses = {c: getattr(_offset_channel(st, c), "gradual_offset_progress", 1.0) for c in chans}
            logger.debug(
                f"{op}(OFFSET_GRADUAL): progress "
                + ", ".join(f"{c}={(p if p is not None else 1.0):.2f}" for c, p in progresses.items())
            )
            done = all(_gradual_ramp_complete(p) for p in progresses.values())
            if done:
                break
            time.sleep(poll_seconds)
        logger.info(f"{op}(OFFSET_GRADUAL): all ramps complete")

        # Phase C: brief following-distance settle (catches residual servo lag).
        return self._wait_dist_settle(dist_tolerance_arcsec, stable_samples, poll_seconds, deadline, op)

    def _wait_gradual_ramp_start(
        self,
        chans: list[str],
        baseline_total: dict[str, float],
        start_grace_seconds: float,
        poll_seconds: float,
        op: str,
    ) -> None:
        """Wait until each channel's gradual ramp starts (|progress| < 1 or total moved).

        Guards the stale "|progress| == 1" race right after commanding the offset.
        Logs a warning for any channel whose ramp was never observed within grace.
        """
        grace_end = time.monotonic() + start_grace_seconds
        started = {c: False for c in chans}
        while not all(started.values()) and time.monotonic() < grace_end:
            st = self.pw.status()
            for c in chans:
                if started[c]:
                    continue
                ch = _offset_channel(st, c)
                prog = getattr(ch, "gradual_offset_progress", 1.0)
                total = getattr(ch, "total", 0.0) or 0.0
                if not _gradual_ramp_complete(prog) or abs(total - baseline_total[c]) > 1e-6:
                    started[c] = True
                    logger.info(f"{op}(OFFSET_GRADUAL): ramp started on '{c}'")
            time.sleep(poll_seconds)
        not_started = [c for c, ok in started.items() if not ok]
        if not_started:
            logger.warning(
                f"{op}(OFFSET_GRADUAL): ramp not observed on {not_started} "
                f"within {start_grace_seconds:.1f}s grace; proceeding anyway"
            )

    def _wait_dist_settle(
        self,
        tol_arcsec: float,
        stable_samples: int,
        poll_seconds: float,
        deadline: float,
        op: str,
    ) -> bool:
        """Wait until max axis dist_to_target stays < tol for `stable_samples` reads."""
        in_tol = 0
        while in_tol < stable_samples:
            if time.monotonic() >= deadline:
                logger.error(f"{op}: TIMEOUT during dist settle")
                return False
            dist = _max_dist_to_target_arcsec(self.pw.status())
            if dist < tol_arcsec:
                in_tol += 1
            else:
                in_tol = 0
            logger.debug(f"{op}: dist_to_target={dist:.3f} arcsec, in_tol={in_tol}/{stable_samples}")
            time.sleep(poll_seconds)
        logger.info(f"{op}: dist_to_target settled (< {tol_arcsec:.3f} arcsec for {stable_samples} samples)")
        return True

    @endpoint(tier=Tier.INTERFACE, completion=Completion.IMMEDIATE)
    def status(self) -> MountStatus:
        target_verbal = target_as_text(self.target)

        activities = self.activities  # integrate activities we may have not started
        st = None
        if self.connected:
            st = self.pw.status()
            if st.mount.is_tracking:  # type: ignore
                activities |= MountActivities.Tracking
            else:
                activities &= ~MountActivities.Tracking
            if st.mount.is_slewing:  # type: ignore
                activities |= MountActivities.Slewing
            else:
                activities &= ~MountActivities.Slewing
            if self.is_moving:
                activities |= MountActivities.Moving
            else:
                activities &= ~MountActivities.Moving

        component_status = self.component_status()
        component_status.activities = activities

        spiral = (
            SpiralSettings(
                x=st.mount.spiral_offset.x,  # type: ignore
                y=st.mount.spiral_offset.y,  # type: ignore
                x_step_arcsec=st.mount.spiral_offset.x_step_arcsec,  # type: ignore
                y_step_arcsec=st.mount.spiral_offset.y_step_arcsec,  # type: ignore
            )
            if st
            else None
        )

        return MountStatus(
            **self.power_status().model_dump(),
            **self.ascom_status().model_dump(),
            **component_status.model_dump(),
            errors=self.errors,
            target_verbal=target_verbal,
            # tracking/slewing/dec were declared on MountStatus but never passed, so they
            # always reported their defaults -- `tracking: false` while PWI4 said the mount
            # was tracking, and `dec_j2000_degs: null` throughout. The values were already
            # being read a few lines up (to integrate the activity bits) and then dropped,
            # which is why the payload contradicted itself: activities said "Tracking" while
            # the field said false. Nothing outside the unit could tell whether the mount was
            # tracking.
            tracking=st.mount.is_tracking if st else False,  # type: ignore
            slewing=st.mount.is_slewing if st else False,  # type: ignore
            axis0_enabled=st.mount.axis0.is_enabled if st else False,  # type: ignore
            axis1_enabled=st.mount.axis1.is_enabled if st else False,  # type: ignore
            ra_j2000_hours=st.mount.ra_j2000_hours if st else None,  # type: ignore
            dec_j2000_degs=st.mount.dec_j2000_degs if st else None,  # type: ignore
            ha_hours=(st.site.lmst_hours - st.mount.ra_j2000_hours) if st else None,  # type: ignore
            lmst_hours=st.site.lmst_hours if st else None,  # type: ignore
            fans=True,
            spiral=spiral,
            date=time_stamp(),
        )

    def _await_tracking(self, desired: bool) -> bool:
        """Wait for PWI4 to report tracking as `desired`. False if it never does.

        Bounded. Both callers previously spun on `while ... is_tracking` with no deadline,
        so a mount that would not engage hung the caller for ever -- and these are called
        from `spiral_search.start()`, which holds the session lock.
        """
        deadline = time.time() + self.TRACKING_TIMEOUT_SECONDS
        while time.time() < deadline:
            time.sleep(1)
            if self.pw.status().mount.is_tracking == desired:  # type: ignore
                return True
        return False

    @endpoint(tier=Tier.OPERATION, completion=Completion.BLOCKING)
    def start_tracking(self) -> CanonicalResponse:
        """
        Tell the ``mount`` to start tracking
        """
        op = function_name()

        # Deliberately NOT connecting here. Connecting is `startup()`'s job -- it enables
        # both axes and goes on to find home, i.e. it moves the telescope. An operation
        # asking to track must not acquire the device as a side effect; if the mount is not
        # connected mid-session that is a fault worth surfacing, not papering over.
        #
        # This used to `return` bare. Nothing was commanded, nothing logged, and the caller
        # got None: on 2026-08-17 a spiral ran three sessions to completion against a mount
        # that was never told to track, producing trailed frames and a measured shift of
        # (-0.0, 0.01) that passed its own confidence check.
        if not self.connected:
            msg = f"{op}: mount not connected, cannot start tracking"
            logger.error(msg)
            return CanonicalResponse(errors=[msg])

        self.pw.mount_tracking_on()
        if not self._await_tracking(True):
            msg = f"{op}: tracking did not engage within {self.TRACKING_TIMEOUT_SECONDS}s"
            logger.error(msg)
            return CanonicalResponse(errors=[msg])

        logger.info(f"started tracking (from {caller_name()})")
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=Completion.BLOCKING)
    def stop_tracking(self) -> CanonicalResponse:
        """
        Tell the ``mount`` to stop tracking
        """
        op = function_name()

        if not self.connected:
            msg = f"{op}: mount not connected, cannot stop tracking"
            logger.error(msg)
            return CanonicalResponse(errors=[msg])

        self.pw.mount_tracking_off()
        if not self._await_tracking(False):
            msg = f"{op}: tracking did not disengage within {self.TRACKING_TIMEOUT_SECONDS}s"
            logger.error(msg)
            return CanonicalResponse(errors=[msg])

        logger.info(f"stopped tracking (from {caller_name()})")
        return CanonicalResponse_Ok

    def goto_ra_dec_j2000(self, ra: float, dec: float, target_label: str | None = None):
        """Slew to an equatorial J2000 position. Internal API: RAISES on failure.

        Four callers (acquirer, autofocusing, stage_geometry, dance) invoke this directly
        and ignore the return value, so a failure reported by returning would become a
        silent no-op -- an acquisition carrying on believing it had slewed.
        `endpoint_goto_ra_dec_j2000` is what converts a failure into a CanonicalResponse.

        `target_label` replaces the bare (ra, dec) in `self.target` when the caller knows
        something the coordinates do not carry -- `goto_object` uses it to record the name
        asked for and the catalogue that answered. Same reasoning as
        `goto_ra_dec_apparent`, which labels its frame for exactly this reason: an operator
        reading the status view cannot tell from two numbers where they came from, and a
        misresolution is invisible at every layer below this one.
        """
        self.target = target_label if target_label is not None else (ra, dec)
        self._start_slewing()
        try:
            self.pw.mount_goto_ra_dec_j2000(ra, dec)
        except Exception:
            # `ontimer` only ends Slewing after seeing the mount move and stop; a slew
            # PWI4 never accepted never moves, so without this the activity sticks.
            self.end_activity(MountActivities.Slewing)
            self.target = None
            raise

    @endpoint(tier=Tier.OPERATION, completion=MountActivities.Slewing)
    def endpoint_goto_ra_dec_j2000(
        self,
        ra_j2000_hours: Annotated[
            str | float,
            Query(
                pattern=RA_PATTERN,
                description=(
                    "### Right Ascension (J2000), as decimal hours (e.g. `12.5`) or "
                    "sexagesimal (e.g. `12:30:45.123`).\n"
                    "- range: `0 <= RA < 24`"
                ),
            ),
        ],
        dec_j2000_degs: Annotated[
            str | float,
            Query(
                pattern=DEC_PATTERN,
                description=(
                    "### Declination (J2000), as decimal degrees (e.g. `-45.5`) or "
                    "sexagesimal (e.g. `-45:30:00.123`).\n"
                    "- range: `-90 <= DEC <= 90`"
                ),
            ),
        ],
    ) -> CanonicalResponse:
        """
        Slew the ``mount`` to an equatorial J2000 position.<br>
        Both sexagesimal and decimal forms are accepted, as `unit.expose` accepts them.<br>
        Tracking is **not** touched -- unlike `goto_alt_az`, an equatorial target is meant
        to be tracked.<br>
        Returns as soon as PWI4 has accepted the slew; the **Slewing** activity, which
        carries the target, is what says when it finishes.
        """
        return self._goto_equatorial(self.goto_ra_dec_j2000, ra_j2000_hours, dec_j2000_degs, function_name())

    @endpoint(tier=Tier.OPERATION, completion=MountActivities.Slewing)
    def endpoint_goto_object(
        self,
        object_name: Annotated[
            str,
            Query(
                description=(
                    "### Object name to resolve to J2000 coordinates.\n"
                    "- resolved against **TNS** (for `AT`/`SN` designations) and **Sesame** "
                    "(SIMBAD / NED / VizieR)\n"
                    "- **moving targets are refused**: comets, minor planets and solar-system "
                    "bodies have no fixed J2000, only an ephemeris at an instant\n"
                    "- the catalogue that answered is reported in the mount's `target`"
                )
            ),
        ],
        resolve_timeout: Annotated[
            float,
            Query(gt=0, description="Seconds to spend resolving the name before giving up"),
        ] = TOTAL_TIMEOUT_SECONDS,
    ) -> CanonicalResponse:
        """
        Resolve an object name to J2000 coordinates, then slew there.

        Exactly `goto_ra_dec_j2000` once the name is resolved -- same frame, same guards,
        and tracking is likewise left alone.<br>
        **Nothing is slewed if the name does not resolve.** A name that cannot be turned
        into a fixed position is an error, never a best guess: a misresolution is
        indistinguishable from success at every layer below this one -- the mount slews
        normally, guiding locks, and a spectrum is taken of the wrong object.
        """
        op = function_name()
        try:
            resolved = resolve_object_name(object_name, total_timeout=resolve_timeout)
        except ObjectNameError as e:
            # Includes MovingTargetError. Both are the caller's cue to report and move on,
            # and neither is a reason to point the telescope anywhere.
            logger.error(f"{op}: {e}")
            return CanonicalResponse(errors=[f"{op}: {e}"])

        # What the operator will see in the status view for the rest of the slew. The name
        # they asked for, the identifier that matched, and who said so -- an alias match is
        # the case most likely to have resolved to the wrong thing, so it is worth the room.
        label = f"{object_name} = {resolved.canonical_name or object_name} [{resolved.database or resolved.resolver}]"
        logger.info(f"{op}: '{object_name}' resolved to {label}")

        return self._goto_equatorial(
            lambda ra, dec: self.goto_ra_dec_j2000(ra, dec, target_label=label),
            resolved.ra_j2000_hours,
            resolved.dec_j2000_degs,
            op,
        )

    def goto_ra_dec_apparent(self, ra: float, dec: float):
        """Slew to an equatorial position of DATE. Internal API: RAISES on failure.

        Apparent, not J2000: coordinates already reduced for precession, nutation and
        aberration. Confusing the two mispoints by however far the frames have drifted --
        about 22 arcmin by 2026, which is over half of this telescope's field, and the
        two calls take identical-looking arguments. Hence the frame in `target` below.
        """
        # A string, and one that names the frame: a tuple renders as bare RA/Dec, which
        # would be indistinguishable from a J2000 target in the operator's status view.
        self.target = (
            f"apparent [{Angle(ra, unit='hour').to_string(unit='hour', sep=':', precision=3)}, "
            f"{Angle(dec, unit='deg').to_string(unit='deg', sep=':', precision=3)}]"
        )
        self._start_slewing()
        try:
            self.pw.mount_goto_ra_dec_apparent(ra, dec)
        except Exception:
            self.end_activity(MountActivities.Slewing)
            self.target = None
            raise

    @endpoint(tier=Tier.OPERATION, completion=MountActivities.Slewing)
    def endpoint_goto_ra_dec_apparent(
        self,
        ra_apparent_hours: Annotated[
            str | float,
            Query(
                pattern=RA_PATTERN,
                description=(
                    "### Right Ascension **of date**, as decimal hours (e.g. `12.5`) or "
                    "sexagesimal (e.g. `12:30:45.123`).\n"
                    "- range: `0 <= RA < 24`\n"
                    "- **not J2000** -- already reduced for precession, nutation and aberration"
                ),
            ),
        ],
        dec_apparent_degs: Annotated[
            str | float,
            Query(
                pattern=DEC_PATTERN,
                description=(
                    "### Declination **of date**, as decimal degrees (e.g. `-45.5`) or "
                    "sexagesimal (e.g. `-45:30:00.123`).\n"
                    "- range: `-90 <= DEC <= 90`\n"
                    "- **not J2000** -- see above"
                ),
            ),
        ],
    ) -> CanonicalResponse:
        """
        Slew the ``mount`` to an equatorial position **of date** (apparent).<br>
        Use `goto_ra_dec_j2000` for catalog coordinates -- which is nearly always what you
        have, since plans, plate solves and catalogs are all J2000. This verb is for
        coordinates already reduced to date, such as an ephemeris that hands you apparent
        places directly.<br>
        **Passing J2000 numbers here mispoints by roughly 22 arcmin (2026)** -- over half
        this telescope's field -- and nothing can detect it, since both frames are valid
        coordinates.<br>
        Tracking is not touched. Returns as soon as PWI4 has accepted the slew; the
        **Slewing** activity, which names the frame, is what says when it finishes.
        """
        return self._goto_equatorial(self.goto_ra_dec_apparent, ra_apparent_hours, dec_apparent_degs, function_name())

    def _goto_equatorial(self, slew, ra_in, dec_in, op: str) -> CanonicalResponse:
        """Shared body of the two equatorial endpoints: guard, convert, slew, report.

        The frames differ; everything around them does not. `slew` is the internal method,
        which raises -- this is what turns that into a CanonicalResponse for HTTP callers.
        """
        if not self.connected:
            msg = f"{op}: not connected"
            logger.error(msg)
            return CanonicalResponse(errors=[msg])

        # The patterns on the parameters accept the FORM; these enforce the ranges and
        # convert. Both frames share the same bounds -- RA [0, 24), Dec [-90, 90].
        try:
            ra = sexagesimal_hours_to_decimal(ra_in)
            dec = sexagesimal_degrees_to_decimal(dec_in)
        except ValueError as e:
            logger.error(f"{op}: {e}")
            return CanonicalResponse(errors=[f"{op}: {e}"])

        try:
            slew(ra, dec)
        except Exception as e:
            error = f"{op}: {e}"
            logger.exception(error)
            return CanonicalResponse(errors=[error])

        logger.info(f"{op}: slewing to ra={ra}, dec={dec}")
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=MountActivities.Slewing)
    def goto_alt_az(
        self,
        alt_degs: Annotated[
            float,
            Query(
                ge=MIN_ALTITUDE_DEGREES,
                le=MAX_ALTITUDE_DEGREES,
                description=(
                    "#### Altitude above the horizon, in **degrees as a plain decimal**.\n"
                    f"- range: `{MIN_ALTITUDE_DEGREES:g}` to `{MAX_ALTITUDE_DEGREES:g}`\n"
                    "- the lower bound is an observing floor, not a mechanical one"
                ),
            ),
        ],
        az_degs: Annotated[
            float,
            Query(
                ge=0.0,
                lt=360.0,
                description=(
                    "#### Azimuth, in **degrees as a plain decimal**, measured from North through East.\n"
                    "- range: `0` (inclusive) to `360` (exclusive)"
                ),
            ),
        ],
    ) -> CanonicalResponse:
        """
        Slew the ``mount`` to an altitude/azimuth.<br>
        Tracking is **stopped** first: an alt/az target is a fixed direction -- a flat
        panel, a pointing check, a spot on the horizon -- and sidereal tracking would
        drag the mount straight off it.<br>
        Returns as soon as PWI4 has accepted the slew, like the other goto verbs; the
        **Slewing** activity, which carries the target, is what says when it finishes.
        """
        op = function_name()

        # Ranges are enforced by FastAPI/pydantic on the parameters above, so anything
        # arriving here is already a float within bounds. What is left to check is the
        # resource: whether there is a mount to drive at all.
        if not self.connected:
            msg = f"{op}: not connected"
            logger.error(msg)
            return CanonicalResponse(errors=[msg])

        self.stop_tracking()

        # A string, not a tuple: status() renders a tuple target as RA/Dec, so an alt/az
        # pair put there would be displayed as a sky position it is not.
        self.target = f"alt={alt_degs:g}, az={az_degs:g}"
        # Carried on the activity as well as on `target`: the activity is what a client
        # watching /status sees while the slew is in flight, and "Slewing" on its own does
        # not say where to -- which is the first thing anyone asks of a moving telescope.
        self._start_slewing()
        try:
            self.pw.mount_goto_alt_az(alt_degs=alt_degs, az_degs=az_degs)
        except Exception as e:
            # Ended here because nothing else will: `ontimer` only ends Slewing after
            # seeing the mount move and stop, and a slew PWI4 never accepted means it
            # never moves -- so the activity would stay set until something unrelated
            # cleared it, with the unit reporting a slew that is not happening.
            self.end_activity(MountActivities.Slewing)
            self.target = None
            error = f"{op}: {e}"
            logger.exception(error)
            return CanonicalResponse(errors=[error])

        logger.info(f"{op}: slewing to alt={alt_degs:g}, az={az_degs:g}")
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.INTERFACE, completion=MountActivities.Aborting)
    def abort(self):
        """
        Aborts any in-progress mount activities

        Returns
        -------

        """
        for activity in (
            MountActivities.FindingHome,
            MountActivities.StartingUp,
            MountActivities.ShuttingDown,
            MountActivities.Dancing,
            MountActivities.Slewing,
        ):
            if self.is_active(activity):
                self.end_activity(activity)

        self.start_activity(MountActivities.Aborting)
        self.pw.mount_stop()
        self.pw.mount_tracking_off()
        return CanonicalResponse_Ok

    @property
    def operational(self) -> bool:
        st = self.pw.status()
        return all(
            [
                self._runaway is None,
                self.is_on(),
                self.detected,
                self.connected,
                not self.was_shut_down,
                self.ascom,
                st.mount.is_connected,  # type: ignore
                st.mount.axis0.is_enabled,  # type: ignore
                st.mount.axis1.is_enabled,  # type: ignore
            ]
        )

    @property
    def is_slewing(self):
        return self.pw.status().mount.is_slewing  # type: ignore

    @property
    def why_not_operational(self) -> list[str]:
        st = self.pw.status()
        label = f"{self.name}"
        ret = []
        if self._runaway is not None:
            ret.append(f"{label}: {self._runaway.reason()}")
        if not self.is_on():
            ret.append(f"{label}: not powered")
        elif not self.detected:
            ret.append(f"{label}: (via PWI4) not detected")
        elif self.was_shut_down:
            ret.append(f"{label}: shut down")
        else:
            if self.ascom:
                response = ascom_run(self, "Connected")
                if response.succeeded and not response.value:
                    ret.append(f"{label}: (via ASCOM) - not connected")
            else:
                ret.append(f"{label}: (via ASCOM) - no handle")

            if not st.mount.is_connected:  # type: ignore
                ret.append(f"{label}: (via PWI4) - not connected")
            else:
                if not st.mount.axis0.is_enabled:  # type: ignore
                    ret.append(f"{label}: (via PWI4) - axis0 not enabled")
                if not st.mount.axis1.is_enabled:  # type: ignore
                    ret.append(f"{label}: (via PWI4) - axis1 not enabled")
        return ret

    @property
    def name(self) -> str:
        return "mount"

    @property
    def detected(self) -> bool:
        st = self.pw.status()
        return st.mount.is_connected  # type: ignore

    @property
    def was_shut_down(self) -> bool:
        return self._was_shut_down

    @endpoint(tier=Tier.OPERATION, completion=Completion.BLOCKING)
    def dance(self, style: str = DEFAULT_STYLE):
        """Dance `style` (see `dance.STYLES`) and return when done or aborted. Does not home the mount."""
        try:
            path = dance_path(style)
        except ValueError as e:
            return CanonicalResponse(errors=[str(e)])
        self.start_activity(MountActivities.Dancing)
        try:
            error = self.dance_alt_az(path, lambda: self.is_active(MountActivities.Dancing))
        finally:
            self.end_activity(MountActivities.Dancing)
        return CanonicalResponse(errors=[error]) if error else CanonicalResponse_Ok

    def dance_alt_az(
        self,
        path: Sequence[Step],
        keep_going: Callable[[], bool],
        *,
        rest_seconds: float = DANCE_REST_SECONDS,
        slew_timeout_seconds: float = DANCE_SLEW_TIMEOUT_SECONDS,
        start_grace_seconds: float = DANCE_SLEW_START_GRACE_SECONDS,
        home_timeout_seconds: float = DANCE_HOME_TIMEOUT_SECONDS,
        poll_seconds: float = DANCE_POLL_SECONDS,
        alongside_first_homing: AlongsideHoming | None = None,
        alongside_last_homing: AlongsideHoming | None = None,
    ) -> str | None:
        """Home, walk `path` (a slew and a rest per step), and home again, for as long as `keep_going()` says so.

        `alongside_first_homing` / `alongside_last_homing` run while the respective homing does,
        and that homing is not over until they have finished too (`AlongsideHoming`).

        Returns None when the dance was danced or `keep_going` ended it, else the reason it
        stopped: a homing that did not finish, a goto the mount refused, or a slew still running
        after `slew_timeout_seconds`. A slew or homing given up on is stopped (`stop_slew`), so
        PWI4 does not go on holding it. The closing homing is only for a dance danced to the end:
        a dance that is stopped or fails leaves the mount where it stopped, tracking off (an
        alt/az goto turns it off). Checks `keep_going` between steps and during each homing,
        slew and rest, so a stop is heard within a poll.

        Each step logs where the axes went from and to, and a timeout says how far each axis
        is from its target: on mast07 (2026-11-23) two stalls were each axis1 ~0.14 deg short on
        the way down, with PWI4 commanding nothing more -- found by hand, not in the log.
        """
        op = function_name()
        error = self._home_for_dance("before", keep_going, home_timeout_seconds, poll_seconds, alongside_first_homing)
        if error:
            return error
        for number, (alt, az) in enumerate(path, 1):
            if not keep_going():
                return None
            error = self._dance_step(
                op,
                number,
                len(path),
                alt,
                az,
                keep_going,
                slew_timeout_seconds=slew_timeout_seconds,
                start_grace_seconds=start_grace_seconds,
                rest_seconds=rest_seconds,
                poll_seconds=poll_seconds,
            )
            if error:
                return error
        if not keep_going():
            return None
        error = self._home_for_dance("after", keep_going, home_timeout_seconds, poll_seconds, alongside_last_homing)
        if error:
            return error
        logger.info(f"{op}: done dancing")
        return None

    def _dance_step(
        self,
        op: str,
        number: int,
        total: int,
        alt: float,
        az: float,
        keep_going: Callable[[], bool],
        *,
        slew_timeout_seconds: float = DANCE_SLEW_TIMEOUT_SECONDS,
        start_grace_seconds: float = DANCE_SLEW_START_GRACE_SECONDS,
        rest_seconds: float = DANCE_REST_SECONDS,
        poll_seconds: float = DANCE_POLL_SECONDS,
    ) -> str | None:
        """One dance step: goto `(alt, az)`, wait the slew out, then rest. Returns None when the step
        was taken or `keep_going` ended it mid-step (the caller's next `keep_going` check stops the
        dance), else the reason it failed: a goto the mount refused, or a slew still running after
        `slew_timeout_seconds` (which is then stopped). `op` names the caller in the log and error text,
        so it reads the same whether the single-unit loop (`dance_alt_az`) or a `sync_dancing_step`
        drives the step. Checks `keep_going` during the slew and the rest, so a stop is heard within a
        poll. The atom shared by the single-unit dance and control's synchronized dancing (Phase 0)."""
        logger.info(f"{op}: step {number}/{total}: alt={alt:g} az={az:g}")
        before = self.axis_positions()
        response = self.goto_alt_az(alt, az)
        if response.failed:
            return f"{op}: step {number} (alt={alt:g}, az={az:g}) refused: {'; '.join(response.errors or [])}"
        # The slew has to be seen to start before is_slewing=False means it ended.
        grace_end = time.monotonic() + start_grace_seconds
        while not self.is_slewing and time.monotonic() < grace_end and keep_going():
            time.sleep(min(poll_seconds, 0.5))
        deadline = time.monotonic() + slew_timeout_seconds
        while self.is_slewing and keep_going():
            if time.monotonic() >= deadline:
                report = self.axes_report()
                self.stop_slew()
                return (
                    f"{op}: step {number} (alt={alt:g}, az={az:g}) still slewing after "
                    f"{slew_timeout_seconds:.0f} s, mount stopped: {report}"
                )
            time.sleep(poll_seconds)
        after = self.axis_positions()
        if before and after:
            moves = ", ".join(f"axis{i} {b:.4f} -> {a:.4f}" for i, (b, a) in enumerate(zip(before, after, strict=False)))
            logger.info(f"{op}: step {number} done: {moves}; {self.axes_report()}")
        rest_end = time.monotonic() + rest_seconds
        while time.monotonic() < rest_end and keep_going():
            time.sleep(min(poll_seconds, 0.5))
        return None

    def _home_for_dance(
        self,
        when: str,
        keep_going: Callable[[], bool],
        timeout_seconds: float = DANCE_HOME_TIMEOUT_SECONDS,
        poll_seconds: float = DANCE_POLL_SECONDS,
        alongside: AlongsideHoming | None = None,
    ) -> str | None:
        """Home the mount `when` ("before"/"after") the dance, with `alongside` if given; None once
        both are done or the dance was stopped, else why not. The homing half of a dance, called by
        `dance_alt_az` and, on its own, by the unit's `sync_dancing_start`/`sync_dancing_end`.

        Waits on `FindingHome`, which `find_home` raises and `ontimer` ends once PWI4 has
        finished and the axes are at rest -- the homing's own completion signal, not
        `is_slewing`, which stays False throughout a homing. `alongside` is started once the
        mount has been told to home, so the two run together.
        """
        op = function_name()
        if not keep_going():
            return None
        if not self.connected:
            return f"{op}: cannot home {when} the dance: mount not connected"
        logger.info(f"{op}: homing {when} the dance" + (f", {alongside.what}" if alongside else ""))
        self.find_home()
        if alongside is not None:
            error = alongside.start()
            if error:
                return f"{op}: {alongside.what} {when} the dance: {error}"
        deadline = time.monotonic() + timeout_seconds
        while keep_going():
            homing = self.is_active(MountActivities.FindingHome)
            done, error = alongside.progress() if alongside is not None else (True, None)
            if error and alongside is not None:
                return f"{op}: {alongside.what} {when} the dance: {error}"
            if not homing and done:
                logger.info(f"{op}: homed {when} the dance" + (f", {alongside.what} done" if alongside else ""))
                return None
            if time.monotonic() >= deadline:
                pending = [
                    name
                    for name, waiting in (("homing", homing), (alongside.what if alongside else "", not done))
                    if waiting
                ]
                report = self.axes_report()
                if homing:
                    self.stop_slew()
                    self.end_activity(MountActivities.FindingHome)
                return f"{op}: {' and '.join(pending)} {when} the dance not done after {timeout_seconds:.0f} s" + (
                    f", mount stopped: {report}" if homing else ""
                )
            time.sleep(poll_seconds)
        return None

    @property
    def api_router(self) -> APIRouter:
        """
        Returns a FastAPI router with all the mount API endpoints."""
        base_path = Const.BASE_UNIT_PATH + "/mount"

        router = APIRouter()
        register_component_endpoints(router, self, base_path)
        add_api_route(router, base_path + "/start_tracking", endpoint=self.start_tracking, methods=["PUT"])
        add_api_route(router, base_path + "/stop_tracking", endpoint=self.stop_tracking, methods=["PUT"])
        add_api_route(router, base_path + "/park", endpoint=self.park, methods=["PUT"])
        add_api_route(router, base_path + "/powerdown", endpoint=self.powerdown, methods=["PUT"])
        add_api_route(router, base_path + "/find_home", endpoint=self.find_home, methods=["PUT"])
        # PUT per invariant 5 (#48). `/goto` and the divergent `goto()` it pointed at
        # were retired in #37: the equatorial and horizontal slews are separate verbs.
        add_api_route(
            router,
            base_path + "/goto_ra_dec_j2000",
            methods=["PUT"],
            endpoint=self.endpoint_goto_ra_dec_j2000,
        )
        add_api_route(
            router,
            base_path + "/goto_ra_dec_apparent",
            methods=["PUT"],
            endpoint=self.endpoint_goto_ra_dec_apparent,
        )
        # PUT for the same reason as its siblings: it slews. That the name resolution in
        # front of it is a read changes nothing -- what the route DOES is move the mount.
        add_api_route(
            router,
            base_path + "/goto_object",
            methods=["PUT"],
            endpoint=self.endpoint_goto_object,
        )
        # PUT, not GET: invariant 5 of the endpoint contract (#48, decided 2026-07-20) --
        # state-changing routes are PUT so a caching proxy, a link prefetch or a Swagger
        # "try it out" cannot fire a slew. The sibling verbs are still GET pending that
        # sweep; a new route has no reason to be added to the pile.
        add_api_route(router, base_path + "/goto_alt_az", methods=["PUT"], endpoint=self.goto_alt_az)
        add_api_route(router, base_path + "/dance", endpoint=self.dance, methods=["PUT"])

        return router
