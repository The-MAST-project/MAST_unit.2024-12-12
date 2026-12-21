import datetime
import functools
import inspect
import io
import ipaddress
import logging
import os
import socket
import threading
import time
from collections.abc import Callable
from enum import Enum, IntFlag
from itertools import chain
from threading import Thread
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import numpy as np
from astropy.io import fits
from fastapi import Query
from fastapi.routing import APIRouter
from PIL import Image
from starlette.websockets import WebSocket, WebSocketDisconnect

from acquirer import Acquirer
from autofocusing import Autofocuser, AutofocusResult
from calibration.calibrator import Calibrator
from common import asi
from common.activities import (
    CoverActivities,
    FocuserActivities,
    ImagerActivities,
    MountActivities,
    StageActivities,
    UnitActivities,
)
from common.api import ControllerApi
from common.canonical import CanonicalResponse, CanonicalResponse_Ok
from common.config import Config
from common.config.calibration import FocusOnStarSettings
from common.config.rois import FcuVersion
from common.config.unit import UnitConfig
from common.const import Const
from common.dance import DEFAULT_STYLE, Step, dance_path
from common.dlipowerswitch import PowerSwitchFactory, SwitchedOutlet
from common.endpoints import Completion, Tier, add_api_route, endpoint
from common.filer import Filer, MoveGuardian
from common.interfaces.components import Component
from common.interfaces.imager import ImagerTypes
from common.mast_logging import DailyFileHandler, get_logger
from common.models.latest import LATEST_FILE, LatestExposure, LatestExposureFrame, LatestRecords, LatestSkyQuality
from common.models.plans import PlanStage
from common.opmode import OpmodeBase, OpState

if TYPE_CHECKING:  # `guiding` imports `unit` back, so this stays type-only
    from guiding import Guider
from common.models.statuses import (
    CoversState,
    FullUnitStatus,
    ImagerRoi,
    ImagerSettings,
    StatusType,
    operational_but_for_cooling,
)
from common.parsers import (
    DEC_PATTERN,
    RA_PATTERN,
    parse_target,
    sexagesimal_degrees_to_decimal,
    sexagesimal_hours_to_decimal,
)
from common.paths import PathMaker
from common.rois import UnitRoi
from common.utils import RepeatTimer, function_name, time_stamp
from covers import Covers
from expose_params import MAX_OFFSET_ARCSEC, MAX_OFFSET_DEGREES, resolve_exposure_roi, resolve_offsets
from flux_metering import correlate
from flux_metering.session import FluxMeteringParams, FluxMeteringSession
from focus_on_star.session import FocusOnStarParams, FocusOnStarSession
from focuser import Focuser
from imagers import Imager
from mount import AlongsideHoming, Mount, SettleMode
from plan_products import announce_plan_products
from PlaneWave import pwi4_client
from solving import Solver
from spiral_search import SpiralSearch, guiding_roi
from stage import Stage

logger = get_logger(__name__)
filer = Filer(logger)

AUTOFOCUS_STOP_TIMEOUT_SECONDS = 30.0

#: How long `ontimer` waits, after `do_shutdown` has finished dispatching, for the components
#: to end their `ShuttingDown` before it ends what they still report and ends the unit's.
#: Above the slowest of them: the covers close asynchronously against their own
#: `MOVE_TIMEOUT_SECONDS` of 60 (MAST_unit#259).
SHUTDOWN_SETTLE_TIMEOUT_SECONDS = 70.0

#: How long `do_shutdown` waits for its abort to settle before shutting the components down
#: anyway. Bounded, unlike the other lifecycle waits (opmode-design 11), because shutdown is
#: the make-safe path: a run that ignores its abort must not keep the covers open. Long
#: enough for a run to finish the exposure it is inside, which is how the exposure and
#: flux-metering runs unwind.
ABORT_SETTLE_TIMEOUT_SECONDS = 120.0

#: How long `do_shutdown` waits for an in-flight `do_startup` to finish calling the
#: components' startup() before shutting them down anyway. Those calls start motions rather
#: than wait for them, so this is seconds in practice; bounded for the same make-safe reason
#: as the abort wait.
STARTUP_DISPATCH_TIMEOUT_SECONDS = 60.0

#: The unit's own in-flight work: what an abort is meant to stop. `Aborting` ends when none
#: of these is active and no component reports its own `Aborting`. Lifecycle flags
#: (StartingUp, ShuttingDown, PoweringDown) are deliberately not here.
_ABORTABLE_WORK = (
    UnitActivities.AutofocusingPWI4,
    UnitActivities.Autofocusing,
    UnitActivities.AutofocusAnalysis,
    UnitActivities.Calibrating,
    UnitActivities.CalibratingFocus,
    UnitActivities.CalibratingOpticalCenter,
    UnitActivities.CalibratingStage,
    UnitActivities.PreGuiding,
    UnitActivities.Guiding,
    UnitActivities.Acquiring,
    UnitActivities.Positioning,
    UnitActivities.Solving,
    UnitActivities.Correcting,
    UnitActivities.Dancing,
    UnitActivities.Exposing,
    UnitActivities.FluxMetering,
    UnitActivities.FocusingOnStar,
    UnitActivities.SyncDancing,
)


def configured_imager() -> ImagerTypes | None:
    unit_conf = Config().get_unit()
    if not unit_conf:
        return None
    t = unit_conf.imager.imager_type
    if t.startswith("ascom"):
        t = "ascom"
    return ImagerTypes(t)


# def get_imager_type(
#     imager_type: ImagerTypes = Query(default=configured_imager()),
# ) -> ImagerTypes:
#     t = imager_type
#     if not t:
#         t = configured_imager()
#         assert t is not None, "No imager type configured"
#     return t


class GuideDirections(Enum):
    guide_north = 0
    guide_south = 1
    guide_east = 2
    guide_west = 3


class ComponentUnavailableError(Exception):
    """An operation asked for a component that did not build."""


_T = TypeVar("_T")


def _start_exposure_or_raise(imager, settings: ImagerSettings) -> None:
    """Start one exposure, raising if the backend refused it.

    The response was discarded in `_expose_repeatedly` while every other caller checked
    it (`solving.py`, `spiral_search.py`, `flux_metering/session.py`). A refused start
    then walked the loop into `wait_for_image_saved` and on to `move_ram_to_shared` for
    a file that was never written -- the `move: path does not exist, ignoring` line in
    the logs. `do_expose` already wraps the loop in try/except/finally, so raising here
    needs no new machinery.

    Module-level rather than a method: it needs no `self`, and `_expose_repeatedly` is
    borrowed by a duck-typed stand-in in tests/test_expose_cancellation.py.
    """
    response = imager.start_exposure(settings)
    if response is not None and response.failed:
        raise RuntimeError(f"{function_name()}: the imager refused the exposure: {response.errors}")


#: The `error` of a frame an abort cut short.
ABORTED_FRAME = "aborted"


def _take_frame(
    imager, settings: ImagerSettings, image_path: str, cancelled: threading.Event, latest: LatestExposure | None
) -> LatestExposureFrame:
    """Expose one frame of an `expose` run, and record in `latest` what became of it.

    Every attempted frame gets an entry, appended whole: a refused start or a failed wait is
    recorded before it is re-raised to end the run. Module-level for the reason
    `_start_exposure_or_raise` is.
    """
    name = os.path.basename(image_path)
    with MoveGuardian().protect(image_path):
        try:
            _start_exposure_or_raise(imager, settings)
            imager.wait_for_image_saved()
        except Exception as ex:
            if latest is not None:
                latest.frames.append(LatestExposureFrame(name=name, error=str(ex)))
            raise
        frame = LatestExposureFrame(name=name, error=ABORTED_FRAME) if cancelled.is_set() else _saved_frame(image_path)
    if latest is not None:
        latest.frames.append(frame)
    return frame


def _saved_frame(path: str) -> LatestExposureFrame:
    """What `status.latest.exposure` reports for a frame the imager says it saved.

    No file is the failure: PHD2 reports a failed frame (`SingleFrameComplete` with
    `Success=false`, or the save timeout) by returning from `wait_for_image_saved` with
    nothing written. PHD2 writes `DATE-OBS` with no zone, in UTC; it is reported aware, as
    `started` is. `EXPTIME` is the ASCOM and ZWO backends' key for `EXPOSURE`.
    """
    name = os.path.basename(path)
    try:
        header = fits.getheader(path)
    except OSError as ex:
        return LatestExposureFrame(name=name, error=f"no frame was saved: {ex}")
    date_obs = header.get("DATE-OBS")
    if date_obs is not None:
        stamp = datetime.datetime.fromisoformat(str(date_obs))
        stamp = stamp.replace(tzinfo=datetime.UTC) if stamp.tzinfo is None else stamp.astimezone(datetime.UTC)
        date_obs = stamp.isoformat()
    exposure = header.get("EXPOSURE", header.get("EXPTIME"))
    return LatestExposureFrame(
        name=name, date_obs=date_obs, exposure_seconds=float(exposure) if exposure is not None else None
    )


def _expose_record_name(latest: LatestExposure) -> str:
    """``expose-<UTC start>.json``: an exposure series without a subfolder shares the night's
    Exposures/ folder with every other, so its record is named for its run."""
    stamp = (latest.started or "").replace(":", "").replace("-", "").split(".")[0].split("+")[0]
    return f"expose-{stamp}.json"


def _flag_name(flag: UnitActivities) -> str:
    """A single activity member's name -- every flag in the abort/busy tuples has one."""
    return flag.name or str(flag)


def _move_covers(covers: Covers, direction: str) -> str | None:
    """Start the covers opening or closing (`direction`); why they could not, or None."""
    try:
        response = covers.open() if direction == "open" else covers.close()
    except Exception as e:  # noqa: BLE001 -- reported to the dance, which says what it was doing
        return f"{e!r}"
    return None if response.succeeded else "; ".join(response.errors or ["refused"])


def _covers_progress(covers: Covers, target: CoversState, motion: CoverActivities) -> tuple[bool, str | None]:
    """``(done, error)`` for a covers move towards `target` (`AlongsideHoming.progress`).

    Done when the covers read exactly `target`. Failed when `motion` has ended without
    getting there: the covers' `ontimer` ends it when they stop short (MAST_unit#164).
    """
    state = covers.state
    if state == target:
        return True, None
    if not covers.is_active(motion):
        return False, f"the covers stopped {state.name}, not {target.name}"
    return False, None


def _opening_covers(covers: Covers) -> AlongsideHoming:
    """Open the covers alongside a homing (`AlongsideHoming`): used by the dance's first homing."""
    return AlongsideHoming(
        "opening the covers",
        start=lambda: _move_covers(covers, "open"),
        progress=lambda: _covers_progress(covers, CoversState.Open, CoverActivities.Opening),
    )


def _closing_covers(covers: Covers) -> AlongsideHoming:
    """Close the covers alongside a homing (`AlongsideHoming`): used by the dance's last homing."""
    return AlongsideHoming(
        "closing the covers",
        start=lambda: _move_covers(covers, "close"),
        progress=lambda: _covers_progress(covers, CoversState.Closed, CoverActivities.Closing),
    )


class Unit(Component, OpmodeBase):
    MAX_UNITS = 20
    MAX_AUTOFOCUS_TRIES = 3

    _instance = None
    _initialized = False
    unit_shutdown_event: threading.Event = threading.Event()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            # logger.info(f"Unit.__new__: allocated instance 0x{id(cls._instance):x}")
        return cls._instance

    def __init__(self):
        from guiding import Guider

        if self._initialized:
            return
        # logger.info(f"Unit.__init__: initiating instance 0x{id(self):x}")

        Component.__init__(self, UnitActivities)
        OpmodeBase.__init__(self)

        self._connected: bool = False

        # Cancellation for the exposure run, and nothing else. It is deliberately private
        # and deliberately NOT a second public state: `UnitActivities.Exposing` stays the
        # one thing a client watches, and keeps meaning "a run is in flight" -- cleared
        # only once `do_expose` has really unwound. If abort cleared that flag instead
        # (the protocol `abort` describes), the guard in `expose` would open while the old
        # thread was still between its wait and its `finally`, and a prompt second run
        # would overwrite `current_exposure_series` and hand the old thread a ValueError.
        #
        # Three read sites, all in `_expose_repeatedly`, so it can be lifted out whole:
        # #81's asyncio dispatch would replace it with real task cancellation, and a
        # general per-operation handle would subsume it. Do not grow it into a mode.
        self._expose_cancelled: threading.Event = threading.Event()

        self.was_tracking_before_guiding: bool = False

        # A control-coordinated synchronized dance is stateful across its staged calls (start ->
        # steps -> end): `_sync_dancing` is True between start and end, `_sync_dance_covers` is the
        # covers to close at the end if start opened them, and `_sync_dance_step` counts steps for
        # the log. Each stage raises `UnitActivities.SyncDancing` (what control barriers on) and
        # clears it when done; the flag is DOWN between stages, so this session -- not the flag --
        # is what says a dance is in progress (sync_dancing_design.md 7).
        self._sync_dancing: bool = False
        self._sync_dance_covers: Covers | None = None
        self._sync_dance_step: int = 0

        # Handlers live on the root logger now, not on this one -- look there.
        file_handlers = [h for h in logging.getLogger().handlers if isinstance(h, DailyFileHandler)]
        if file_handlers:
            logger.info(f"logging to '{file_handlers[0].path}'")

        self._init_errors: list[str] = []

        # Probe the configuration at startup so a missing or unparseable one is recorded
        # in _init_errors here, where the unit reports why it came up degraded, rather
        # than surfacing later from whichever component happened to read it first. The
        # value is deliberately discarded: `unit_conf` is a property now (see below).
        try:
            if Config().get_unit() is None:
                msg = "unit configuration could not be loaded (no config in database or TOML)"
                logger.error(msg)
                self._init_errors.append(msg)
        except Exception as ex:
            msg = f"unit configuration failed to load: {ex}"
            logger.exception(msg)
            self._init_errors.append(msg)
        self.autofocus_try: int = 0

        self.hostname = socket.gethostname()

        def _try_init(name: str, factory):
            try:
                return factory()
            except Exception as ex:
                msg = f"component '{name}' failed to initialize: {ex}"
                logger.exception(msg)
                self._init_errors.append(msg)
                return None

        self.power_switch = _try_init("power_switch", PowerSwitchFactory.get_instance)
        self.mount: Mount | None = _try_init("mount", lambda: Mount(self))
        self.imager: Imager | None = _try_init("imager", lambda: Imager(self))
        self.covers: Covers | None = _try_init("covers", lambda: Covers(self))
        self.stage: Stage | None = _try_init("stage", lambda: Stage(self))
        self.focuser: Focuser | None = _try_init("focuser", lambda: Focuser(self))
        self.pw: pwi4_client.PWI4 | None = _try_init("pw", pwi4_client.PWI4)
        self.autofocuser: Autofocuser | None = _try_init("autofocuser", lambda: Autofocuser(self))
        self.calibrator: Calibrator | None = _try_init("calibrator", lambda: Calibrator(self))
        self.solver: Solver | None = _try_init("solver", lambda: Solver(self))
        self.acquirer: Acquirer | None = _try_init("acquirer", lambda: Acquirer(self))
        self.guider: Guider | None = _try_init("guider", lambda: Guider(self))
        #: The plan this unit works for, under `UnitActivities.ExecutingPlan` (claim_plan).
        self.plan_id: str | None = None
        #: The latest exposure series' record, `FullUnitStatus.latest.exposure`.
        self.latest_exposure: LatestExposure | None = None

        self.components: list[Component] = [
            c
            for c in [
                self.power_switch,
                self.mount,
                self.imager,
                self.covers,
                self.focuser,
                self.stage,
            ]
            if c is not None
        ]

        self.timer: RepeatTimer = RepeatTimer(2, function=self.ontimer)
        self.timer.name = "unit-timer-thread"
        self.timer.start()

        self.reference_image: np.ndarray | None = None
        self.autofocus_result: AutofocusResult | None = None

        self._was_shut_down = False
        # True from `startup()` until `do_startup` has called every component's startup().
        # `ontimer` may not end StartingUp before then: between two components no
        # component flag is up, and that gap is not "done" (see ontimer).
        self._startup_dispatching = False
        # The same for `do_shutdown` and ShuttingDown.
        self._shutdown_dispatching = False
        # When `do_shutdown` finished dispatching (monotonic); the settle bound counts from it.
        self._shutdown_dispatched_at: float | None = None
        # The idle clock (`_track_idleness`): when the unit last became idle / busy (monotonic),
        # and PHD2's live guiding state, cached each tick because asking is a socket round trip.
        self._idle_since: float | None = None
        self._active_since: float | None = None
        self._guiding_live: bool = False
        # The most recent lifecycle command, "startup" or "shutdown". Only it completes into an
        # opstate (STARTED_UP / SHUT_DOWN), so a shutdown received mid-startup is not overwritten
        # by the startup finishing after it.
        self._last_lifecycle_command: str | None = None

        self.connected_clients: list[WebSocket] = []
        # self.imager.register_visualizer('image-to-dashboard', self.push_image_to_dashboards)

        self.controller_api = _try_init("controller_api", ControllerApi)

        self.errors: list[str] = list(self._init_errors)

        self.spiral = SpiralSearch(self)
        self.flux_metering = FluxMeteringSession(self)
        self.focus_on_star = FocusOnStarSession(self)

        self._initialized = True
        logger.info("unit: initialized")

    @property
    def unit_conf(self) -> UnitConfig | None:
        """This unit's configuration, as it is now.

        Was an attribute snapshotted in `__init__`, which is why a value edited in the
        database used to reach a running unit only at the next service restart.

        Within one configuration generation this returns the *same object* every time, so
        reading it is a memo lookup and an operation that binds it once at entry holds a
        stable, self-consistent view for its whole duration. That is the contract long
        operations rely on -- bind at entry, do not re-read per step -- and it is why this
        can be a property at all rather than a periodic rebuild.

        Do not mutate what this returns: it is shared with every other reader in the
        process, and a later generation would silently discard the edit. Use
        `Config().update_unit()`, which hands a private copy to its mutator.
        """
        return Config().get_unit()

    @property
    def autofocus_max_tolerance(self) -> float:
        """The configured autofocus tolerance, live. 0.0 when there is no configuration."""
        conf = self.unit_conf
        return conf.autofocus.max_tolerance if conf is not None else 0.0

    @property
    def fcu_version(self) -> FcuVersion:
        assert self.stage and self.stage.fcu_version
        return FcuVersion(self.stage.fcu_version)

    def do_startup(self):
        # StartingUp is raised by startup(), before this thread exists.
        try:
            [comp.startup() for comp in self.components]
        finally:
            self._startup_dispatching = False

    @endpoint(tier=Tier.CONTRACT, completion=UnitActivities.StartingUp)
    def endpoint_startup(self):
        return self.startup()

    def startup(self):
        """
        Starts the **MAST** ``unit`` subsystem.  Makes it ``operational``.
        """
        # The opstate becomes STARTED_UP when the sequence completes (`ontimer`, where
        # StartingUp ends), not here; this only records that a startup is now the latest command.
        self._last_lifecycle_command = "startup"
        # A startup is an explicit "I want this unit": idleness counts afresh from when it ends.
        self._idle_since = self._active_since = None
        if self.is_active(UnitActivities.StartingUp):
            return
        # Already up and fit to work: nothing to do, so a caller -- MAST_control, or an
        # autostartup route -- may send `startup` without asking first. Up but sick, it runs
        # again: re-starting the components is how a unit recovers from one that failed.
        if self._started_up_and_fit():
            logger.info("startup: already started up and operational; nothing to do")
            return CanonicalResponse_Ok

        self._was_shut_down = False
        # Raised here rather than in the thread, so a second call arriving before the thread
        # runs sees it and does not start another.
        self.start_activity(UnitActivities.StartingUp)
        self._startup_dispatching = True
        Thread(name="unit-startup-thread", target=self.do_startup).start()
        return CanonicalResponse_Ok

    def _started_up_and_fit(self) -> bool:
        """STARTED_UP, no lifecycle change under way, and operational -- or only cooling."""
        return (
            self.opstate == OpState.STARTED_UP
            and not self._lifecycle_leaving()
            and operational_but_for_cooling(self.operational, self.why_not_operational)
        )

    def _lifecycle_leaving(self) -> bool:
        """A shutdown or powerdown is under way: the unit is on its way down, not up."""
        return self.is_active(UnitActivities.ShuttingDown) or self.is_active(UnitActivities.PoweringDown)

    def _autostartup(self, route: str) -> list[str] | None:
        """Bring the unit up for `route`: None once it is fit to work, else the errors to answer.

        Refused while it is shutting or powering down. Otherwise it starts the unit up -- or
        joins a startup already running -- and waits up to `seconds_to_autostartup` (read live)
        for the sequence to complete. Past that it answers with `why_not_operational` and leaves
        the startup running, so a retry joins it. Up, it must be operational or only cooling,
        the rule MAST_control applies (`operational_but_for_cooling`) -- in production only.
        """
        op = f"autostartup({route})"
        if self._lifecycle_leaving():
            return [f"{op}: the unit is shutting down; not starting it up"]

        if self.opstate != OpState.STARTED_UP or self.is_active(UnitActivities.StartingUp):
            conf = self.unit_conf
            seconds = conf.seconds_to_autostartup if conf is not None else 120
            started = time.monotonic()
            if not self.is_active(UnitActivities.StartingUp):
                logger.info(f"{op}: opstate is {self.opstate}; starting the unit up")
                self.startup()
            else:
                logger.info(f"{op}: joining the startup already running")
            while self.opstate != OpState.STARTED_UP or self.is_active(UnitActivities.StartingUp):
                if self._lifecycle_leaving() or self._last_lifecycle_command != "startup":
                    return [f"{op}: a shutdown arrived while starting up"]
                if time.monotonic() - started >= seconds:
                    return [
                        f"{op}: not started up after {seconds} s (startup left running)",
                        *self.why_not_operational,
                    ]
                time.sleep(0.5)
            logger.info(f"{op}: started up in {time.monotonic() - started:.1f} s")

        # Production only: there MAST_control reads the status and decides whether to call, and the
        # unit refuses what it should not have been sent. In development nothing marshals the
        # requests, and a developer must reach an endpoint although some aspect of being
        # operational is of no concern to them.
        if self.is_production and not operational_but_for_cooling(self.operational, self.why_not_operational):
            return [f"{op}: started up but not operational", *(self.why_not_operational or ["no reason given"])]
        return None

    def _autostarted(self, handler: Callable) -> Callable:
        """`handler`, starting the unit up first: the `autostarter` for `autostartup=True` routes.

        Sync only -- the wait sleeps, which in FastAPI's threadpool holds one worker and no
        event loop. `functools.wraps` carries the signature and the declaration through.
        """
        if inspect.iscoroutinefunction(handler):
            raise TypeError(f"{handler.__qualname__}: autostartup needs a sync handler; the wait would block the event loop")
        route = handler.__name__

        @functools.wraps(handler)
        def wrapper(*args, **kwargs):
            errors = self._autostartup(route)
            if errors:
                return CanonicalResponse(errors=errors)
            return handler(*args, **kwargs)

        return wrapper

    def do_shutdown(self):
        # ShuttingDown is raised by shutdown(), before this thread exists.
        if not self.is_active(UnitActivities.ShuttingDown):
            self.start_activity(UnitActivities.ShuttingDown)  # a direct call, as the tests make

        # Dispatch only: `ontimer` ends ShuttingDown once this has returned and every component
        # has ended its own. The `finally` is what lets it -- an exception here must not leave
        # ShuttingDown raised, since `end_lifespan` and `do_powerdown` wait on it unbounded.
        self._shutdown_dispatching = True
        try:
            # Here, not on the request thread: a repeat `shutdown` must not reconnect what a
            # running one is disconnecting, and a connect that raises must not cost the
            # shutdown. Needed at all because the covers do nothing when disconnected.
            self._connect_the_disconnected()

            # A startup still calling the components' startup() would undo this shutdown
            # behind its back -- covers.startup() opens the covers it just closed.
            self._await_startup_dispatched()

            # Stop all in-flight work first, and wait for it, so nothing is still exposing or
            # guiding while the covers close (opmode-design 5.3). This replaces a guider-only
            # abort that ran *after* the components had been shut down.
            self.abort()
            self._await_abort_settled()

            # Each on its own: one that raises must not keep the next -- the covers -- from
            # closing. Not the power switch: `ontimer` shuts it down once the others are down.
            for comp in self._components_but_power_switch:
                self._shutdown_component(comp)
        finally:
            # Before the flag drops, so `ontimer` never sees dispatch done without the instant.
            self._shutdown_dispatched_at = time.monotonic()
            self._shutdown_dispatching = False
        # No process teardown here. Cancelling the timers and setting the shutdown event
        # used to live on these lines, and broke start -> shut -> start: the unit timer is
        # the only thing that ends StartingUp, so the next startup could never complete
        # (opmode-design 5.2). Teardown is end_lifespan's, at process exit.

    def _connect_the_disconnected(self) -> None:
        """Connect each component that reports disconnected; leave the connected ones alone.

        Not `self.connect()`, which sets `connected = True` on every component whatever its
        state. Most setters are not idempotent: PHD2's drops and reopens its JSON-RPC
        connection, and the stage's reopened an already-open device and lost it, leaving its
        `Aborting` unendable (mast00, 2026-10-12). The power switch has nothing to connect.
        """
        for comp in self._components_but_power_switch:
            try:
                if not comp.connected:
                    # Every concrete component has a setter; `Component` declares a getter only.
                    comp.connected = True  # type: ignore[misc]
            except Exception:
                logger.exception(f"shutdown: could not connect {getattr(comp, 'name', type(comp).__name__)}; carrying on")

    @staticmethod
    def _shutdown_component(comp) -> None:
        try:
            comp.shutdown()
        except Exception:
            logger.exception(f"shutdown: {getattr(comp, 'name', type(comp).__name__)} failed; carrying on")

    def _await_startup_dispatched(self) -> None:
        """Wait, bounded, for an in-flight `do_startup` to finish calling the components."""
        deadline = time.monotonic() + STARTUP_DISPATCH_TIMEOUT_SECONDS
        while self._startup_dispatching and time.monotonic() < deadline:
            time.sleep(0.5)
        if self._startup_dispatching:
            logger.error(f"startup still dispatching after {STARTUP_DISPATCH_TIMEOUT_SECONDS:.0f}s; shutting down anyway")

    @property
    def _components_but_power_switch(self) -> list[Component]:
        return [comp for comp in self.components if comp is not self.power_switch]

    def _end_shutting_down_when_done(self) -> None:
        """`ontimer`'s half of shutdown: once `do_shutdown` has dispatched and no component
        still reports its own `ShuttingDown`, shut the power switch down and end the unit's.

        The dispatch condition is what makes this safe in `ontimer`: the components are shut
        down one after another, so mid-dispatch there are ticks with no component flag up.
        Reading that as "done" cleared the flag 0.75 s into a shutdown whose covers took 27.5 s
        more to close (mast03, 2026-09-22, MAST_unit#259).

        Bounded by SHUTDOWN_SETTLE_TIMEOUT_SECONDS: past it, whatever a component still
        reports is ended, named, so the unit does not hang `end_lifespan` and `do_powerdown`
        on work that will never finish (MAST_unit#253).

        The bound counts from the end of dispatch, not from the start of ShuttingDown. Counted
        from the start, a 120 s abort wait spent it all, and the covers' flags were swept 6 s
        into their close -- the unit reported the shutdown done with the mirror still moving
        (mast00, 2026-10-12).
        """
        if not self.is_active(UnitActivities.ShuttingDown) or self._shutdown_dispatching:
            return

        still = [
            comp
            for comp in self._components_but_power_switch
            if (flag := self._shutting_down_flag(comp)) is not None and comp.is_active(flag)
        ]
        if still:
            dispatched_at = self._shutdown_dispatched_at
            if dispatched_at is not None and time.monotonic() - dispatched_at < SHUTDOWN_SETTLE_TIMEOUT_SECONDS:
                return
            self._end_stuck_component_activities()

        if self.power_switch is not None:
            self._shutdown_component(self.power_switch)
        self._was_shut_down = True
        self.end_activity(UnitActivities.ShuttingDown)
        # The shutdown sequence has completed. Into SHUT_DOWN only if it is still the latest
        # lifecycle command -- a startup received meanwhile completes into STARTED_UP instead.
        if self._last_lifecycle_command == "shutdown":
            self._set_opstate(OpState.SHUT_DOWN)

    def _end_stuck_component_activities(self) -> None:
        """End, naming them, whatever activities the components still report."""
        for comp in self.components:
            activities: IntFlag | None = getattr(comp, "activities", None)
            if activities is None:
                continue
            stuck = [activity for activity in type(activities) if comp.is_active(activity)]
            if not stuck:
                continue
            logger.error(
                f"{comp.name}: still reporting {[a.name for a in stuck]} "
                f"{SHUTDOWN_SETTLE_TIMEOUT_SECONDS:.0f}s into shutdown; "
                f"ending them here, so the unit does not report work that will never finish"
            )
            for activity in stuck:
                comp.end_activity(activity)

    def _await_abort_settled(self) -> None:
        """Wait, bounded, for `Aborting` to end; carry on with the shutdown if it does not."""
        deadline = time.monotonic() + ABORT_SETTLE_TIMEOUT_SECONDS
        while self.is_active(UnitActivities.Aborting) and time.monotonic() < deadline:
            time.sleep(0.5)
        if self.is_active(UnitActivities.Aborting):
            logger.error(
                f"abort not settled after {ABORT_SETTLE_TIMEOUT_SECONDS:.0f}s; still running: "
                f"{self._unsettled_by_abort()}; shutting down anyway"
            )

    def _unsettled_by_abort(self) -> list[str]:
        """What an abort has not yet stopped: the unit's work flags, and component `Aborting`s."""
        remaining = [_flag_name(flag) for flag in _ABORTABLE_WORK if self.is_active(flag)]
        for comp in self.components:
            flag = self._component_flag(comp, "Aborting")
            if flag is not None and comp.is_active(flag):
                remaining.append(f"{getattr(comp, 'name', type(comp).__name__)}.Aborting")
        return remaining

    @staticmethod
    def _component_flag(comp, member: str):
        """A component's own activity member by name, or None if it has no such member."""
        activities = getattr(comp, "activities", None)
        if activities is None:
            return None
        return getattr(type(activities), member, None)

    @staticmethod
    def _shutting_down_flag(comp):
        """A component's own `ShuttingDown` member, or None if it has no activities at all.

        Read off the component's enum rather than matched by name against a list here, so a
        new component is waited for without this method knowing about it.
        """
        activities = getattr(comp, "activities", None)
        if activities is None:
            return None
        return getattr(type(activities), "ShuttingDown", None)

    @property
    def is_shutting_down(self) -> bool:
        return self.is_active(UnitActivities.ShuttingDown)

    @endpoint(tier=Tier.CONTRACT, completion=UnitActivities.PoweringDown)
    def endpoint_powerdown(self):
        return self.powerdown()

    def powerdown(self):
        """
        Powers down the unit's components: shuts down if not already, then turns off their
        power sockets. Not the computer's own outlet -- a process cannot acknowledge switching
        itself off, so waking and killing the machine is the controller's (opmode-design 6).

        Runs on a thread and returns at once; watch `PoweringDown` clear. Waiting for the
        shutdown on the request thread used to hold the HTTP caller and a uvicorn worker for
        as long as it took (opmode-design 5.4).
        """
        if self.is_active(UnitActivities.PoweringDown):
            return CanonicalResponse_Ok
        self.start_activity(UnitActivities.PoweringDown)
        Thread(name="unit-powerdown-thread", target=self.do_powerdown).start()
        return CanonicalResponse_Ok

    def do_powerdown(self):
        try:
            if not self._was_shut_down:
                self.shutdown()
            # Unbounded by design (opmode-design 11): this is a thread, not a request.
            while self.is_shutting_down:
                time.sleep(0.5)
            self.power_all_off()
        finally:
            self.end_activity(UnitActivities.PoweringDown)

    @endpoint(tier=Tier.CONTRACT, completion=UnitActivities.ShuttingDown)
    def endpoint_shutdown(self):
        return self.shutdown()

    def shutdown(self):
        """
        Shuts down the **MAST** ``unit`` subsystem.  Makes it ``idle``.

        Accepted in every opstate -- it is how a supervisor makes a machine safe, including
        one it never started -- and idempotent (opmode-design 4).
        """
        # The opstate becomes SHUT_DOWN when the sequence completes (`_end_shutting_down_when_done`),
        # not here; this only records that a shutdown is now the latest command.
        self._last_lifecycle_command = "shutdown"
        if self.is_active(UnitActivities.ShuttingDown):
            return CanonicalResponse_Ok

        # Raised here rather than in the thread, so a caller that waits on is_shutting_down
        # right after this returns -- powerdown, end_lifespan -- cannot miss it.
        self.start_activity(UnitActivities.ShuttingDown)
        # Before the thread, for the same reason: `ontimer` must not see ShuttingDown without it.
        self._shutdown_dispatching = True
        Thread(name="shutdown-thread", target=self.do_shutdown).start()
        return CanonicalResponse_Ok

    @property
    def connected(self):
        return all(comp.connected for comp in self.components)

    @connected.setter
    def connected(self, value: bool):
        """
        Should connect/disconnect anything that needs connecting/disconnecting
        """
        if self.mount:
            self.mount.connected = value
        if self.imager:
            self.imager.connected = value
        if self.covers:
            self.covers.connected = value
        if self.stage:
            self.stage.connected = value
        if self.focuser:
            self.focuser.connected = value

    def connect(self):
        """
        Connects the **MAST** ``unit`` subsystems to all its ancillaries.
        """
        self.connected = True
        return CanonicalResponse_Ok

    def disconnect(self):
        """
        Disconnects the **MAST** ``unit`` subsystems from all its ancillaries.
        """
        self.connected = False
        return CanonicalResponse_Ok

    def power_all_on(self):
        """
        Turn **ON** all power sockets
        """
        for c in self.components:
            if isinstance(c, SwitchedOutlet):
                c.power_on()

    def power_all_off(self):
        """
        Turn **OFF** all power sockets
        """
        for c in self.components:
            c.powerdown()

    @endpoint(tier=Tier.CONTRACT, completion=Completion.IMMEDIATE)
    def endpoint_status(self) -> Any:
        # Enveloped at registration; `status()` stays a bare FullUnitStatus, which
        # MAST_common#70 requires -- its fields are typed as the component status models.
        #
        # `serialize_ip_addresses` is kept as-is, deliberately: it is a no-op on a Pydantic
        # model (it handles dict / list / IPv4Address and falls through on everything else),
        # so it almost certainly does nothing here. Removing it is a separate question from
        # moving the envelope, and this pass changes no behaviour.
        return serialize_ip_addresses(self.status())

    def status(self) -> FullUnitStatus:
        """The unit's own state plus every component's, with one component's failure contained.

        `status` is what a caller reaches for when something is **already** wrong, so a sick
        component is the moment the rest of the picture matters most. Reading the nine live
        values inline meant any one of them raising cost the caller the whole response -- no
        mount, no covers, no activity flags -- which is how a crossed PHD2 reply took the unit's
        entire status down on 2026-09-08 while every other component answered normally (#222).

        Same shape as `abort`, and for the same reason: attempt each independently, collect
        what failed, and report it rather than swallow it.
        """
        op = function_name()
        failures: list[str] = []

        def report(what: str, read: Callable, default: Any = None) -> Any:
            try:
                return read()
            except Exception as ex:  # noqa: BLE001 -- one sick component must not cost the rest
                logger.exception(f"{op}: reading {what} failed")
                failures.append(f"{what}: unavailable ({ex})")
                return default

        autofocus = (
            {
                "success": self.autofocus_result.success,
                "best_position": self.autofocus_result.best_position,
                "tolerance": self.autofocus_result.tolerance,
                "time_stamp": self.autofocus_result.time_stamp,
            }
            if self.autofocus_result
            else None
        )

        all_corrections: list = []

        # if self.acquirer and self.acquirer.latest_acquisition:
        #     corrections_list = (
        #         self.acquirer.latest_acquisition.corrections
        #         if (self.acquirer.latest_acquisition and self.acquirer.latest_acquisition.corrections)
        #         else []
        #     )

        #     for phase in list(get_args(Const.CorrectionPhase)):
        #         if isinstance(corrections_list, dict):
        #             if phase not in corrections_list:
        #                 corrections_list[phase] = Corrections(phase=phase)
        #             correction = corrections_list[phase]
        #             if isinstance(correction, list):
        #                 all_corrections.extend(correction)
        #             else:
        #                 all_corrections.append(correction)

        ret = FullUnitStatus(
            **self.component_status().model_dump(),
            opmode=self.opmode,
            opstate=self.opstate,
            **self._idleness_status(),
            id=id(self),
            powered=True,
            # `is_guiding` reaches PHD2 over the RPC and `is_autofocusing` reads the unit's
            # connection state, so these two are live reads like the seven below them, not
            # attribute lookups.
            guiding=report("guider.is_guiding", lambda: self.guider.is_guiding if self.guider else False, default=False),
            autofocusing=(
                report(
                    "autofocuser.is_autofocusing",
                    lambda: self.autofocuser.is_autofocusing if self.autofocuser else False,
                    default=False,
                )
                if self.autofocuser
                else False
            ),
            power_switch=report("power_switch.status", self.power_switch.status) if self.power_switch else None,
            mount=report("mount.status", self.mount.status) if self.mount else None,
            imager=report("imager.status", self.imager.status) if self.imager else None,  # type: ignore
            covers=report("covers.status", self.covers.status) if self.covers else None,
            focuser=report("focuser.status", self.focuser.status) if self.focuser else None,
            stage=report("stage.status", self.stage.status) if self.stage else None,
            guider=report("guider.status", self.guider.status) if self.guider else None,  # type: ignore
            # Through `report` like its neighbours: `has_run` is a plain attribute, but
            # `status()` walks the step list and a sick run must not cost the whole status.
            # None until a run has happened, so the field costs nothing on a unit that never
            # meters flux -- and stays populated afterwards, so the last run's dx/dy and its
            # flux curve are readable from the unit's own status rather than only from the
            # products on the share.
            flux_metering=(
                report("flux_metering.status", self.flux_metering.status) if self.flux_metering.has_run else None
            ),
            # Each kind's latest run (focus_on_star, acquisition, exposure); None until one has run.
            # Through `report`, like every other live read here -- and before `errors`, which is
            # built when its argument is evaluated: a read after it would fail unreported.
            latest=report("latest", self._latest_records),
            plan_id=self.plan_owner,
            # solver= self.solver.status(),
            # A new list: `self.errors` is the unit's own standing errors, and a read that
            # failed on this request must not be appended to it.
            errors=self.errors + failures,
            autofocus=autofocus,
            corrections=all_corrections,
            date=time_stamp(),
        )
        ret.type = StatusType.FULL  # Should already be set in the constructor, but WAS NOT, so setting it explicitly here.

        return ret

    @staticmethod
    def quit():
        """
        Quits the application
        """
        from app import app_quit

        app_quit(reason="quit()")

    @endpoint(tier=Tier.CONTRACT, completion=UnitActivities.Aborting)
    def endpoint_abort(self):
        return self.abort()

    def abort(self):
        """
        Aborts any in-progress activity.

        **Fires every sub-abort and returns; it does not wait for any of them.** Two
        reasons. Waiting let one slow subsystem prevent the rest from being aborted at
        all: this used to block up to 30s on autofocus and RETURN AN ERROR if the flag had
        not cleared, so a stuck autofocus meant the guider, the components and any running
        acquisition were never told to stop. And abort is the verb the fleet reaches for
        when something is already wrong -- it has to answer promptly, and it has to reach
        everything.

        The cancellation protocol throughout is "clear the activity flag": the long
        operations poll their own flags and unwind themselves. So firing and returning is
        not a shortcut, it is how the protocol works. A caller that needs to know an
        operation really stopped watches its flag clear in `status`, the same mechanism
        every `completion=<flag>` endpoint already publishes.

        **The exposure run is an exception, and on purpose.** It is cancelled through
        `_expose_cancelled` rather than by clearing `UnitActivities.Exposing`, so that flag
        goes on meaning "a run is in flight" until the thread has closed its exposure series
        and stopped tracking. Clearing it here would open `expose`'s one-run-at-a-time guard
        while the old thread was still unwinding, and a second run arriving in that window
        overwrites the series the first is about to close (#212).

        **The acquisition is the other**, for the same reason: `stop_acquisition_and_guiding`
        sets the run's own `Acquisition.cancelled`, and the run clears `Acquiring`, `Guiding`
        and `Positioning` once it has unwound. Cleared here, they were read as the cancel of a
        start admitted in the gap (mast03, 2026-12-16), and the start is now refused until then.

        Each sub-abort is attempted independently, and a failure in one is collected
        rather than allowed to skip the others.

        An open spiral session is closed, as abandoned and without a final frame; one whose
        step is in flight is closed when that step lets go. A spiral session has no activity
        flag, so `status.latest.spiral` is where its end shows.

        **`UnitActivities.Aborting` says when it has all stopped.** Raised here, ended by
        `ontimer` once none of `_ABORTABLE_WORK` is active and no component reports its own
        `Aborting`. That is what `shutdown` waits on (opmode-design 5.3), and what a caller of
        the endpoint watches; this method itself still returns at once.
        """
        errors: list[str] = []
        if not self.is_active(UnitActivities.Aborting):
            self.start_activity(UnitActivities.Aborting)

        # Before the sub-aborts, so the run cannot start another frame in the gap. The
        # imager's own abort, fired below with the rest of the components, is what releases
        # a thread already parked waiting for a readout that is no longer coming.
        if self.is_active(UnitActivities.Exposing):
            self._expose_cancelled.set()
        # The dance polls its flag, so clearing it stops the dance; and `Aborting` cannot end
        # while it is raised (it is in `_ABORTABLE_WORK`). Same for a synchronized dance: clear the
        # stage flag and end the session; the component aborts below stop the covers mid-motion.
        self.end_activity(UnitActivities.Dancing)
        self.end_activity(UnitActivities.SyncDancing)
        self._sync_dancing = False
        self._sync_dance_covers = None

        def attempt(what: str, action):
            try:
                action()
            except Exception as ex:  # noqa: BLE001 -- one failed sub-abort must not skip the rest
                logger.exception(f"{function_name()}: aborting {what} failed")
                errors.append(f"{what}: {ex}")

        if self.autofocuser is not None and (
            self.is_active(UnitActivities.AutofocusingPWI4) or self.is_active(UnitActivities.Autofocusing)
        ):
            attempt("autofocus", self.autofocuser.stop_autofocus)

        # Acquisition and guiding stop the same way, so abort reuses the verb that already
        # knows how rather than restating it -- notably the `was_tracking_before_guiding`
        # rule, which decides whether tracking is left running and is easy to get wrong.
        if self.guider is not None and (self.is_active(UnitActivities.Acquiring) or self.is_active(UnitActivities.Guiding)):
            attempt("acquisition/guiding", self.guider.stop_acquisition_and_guiding)

        # Asked to stop, not waited for: the run finishes the exposure it is inside and then
        # unwinds -- resetting the spiral offset so the mount is left where acquisition put
        # it rather than on an arbitrary cell. Blocking here would hold `abort` for a whole
        # exposure, and `abort` is the one verb that has to answer promptly.
        if self.flux_metering.is_active:
            self.flux_metering.abort()

        # Clears `FocusingOnStar`; the run notices at its next wait and unwinds -- the imager
        # abort below releases a frame in progress.
        if self.is_active(UnitActivities.FocusingOnStar):
            attempt("focus_on_star", self.focus_on_star.abort)

        # Closed rather than left to its hour: an imaging session holds the imager against
        # `/expose`, and the mount's abort below turns its tracking off. Never waits on a
        # step in flight; the imager abort below releases its frame.
        if self.spiral.is_active:
            attempt("spiral session", self.spiral.abort)

        if self.guider:
            attempt("guider", self.guider.abort)
        for comp in self.components:
            attempt(f"component {type(comp).__name__}", comp.abort)

        # Last, after every specific activity was asked to stop: the unit no longer works for
        # the plan, and takes requests from anyone again (plans/control_acquisition_design.md 6.6).
        self.release_plan()

        if errors:
            return CanonicalResponse(errors=errors)
        return CanonicalResponse_Ok

    def _latest_records(self) -> LatestRecords:
        """Each kind's latest run, for `FullUnitStatus.latest` (common.models.latest)."""
        return LatestRecords(
            focus_on_star=self.focus_on_star.latest,
            acquisition=self.acquirer.latest if self.acquirer is not None else None,
            exposure=self.latest_exposure,
            guiding=self.guider.latest_guiding if self.guider is not None else None,
            spiral=self.spiral.latest,
            sky_quality=self._latest_sky_quality(),
        )

    def _latest_sky_quality(self) -> LatestSkyQuality | None:
        while_guiding = self.guider.sky_quality_while_guiding if self.guider is not None else None
        measured = self.focus_on_star.sky_quality
        if while_guiding is None and measured is None:
            return None
        return LatestSkyQuality(while_guiding=while_guiding, measured=measured)

    # ------------------------------------------------------------------- the plan token
    # Design: mast-claude-config plans/control_acquisition_design.md 6.6.

    @property
    def plan_owner(self) -> str | None:
        """The plan the unit works for, or None. What `common.plan_token`'s middleware asks."""
        return self.plan_id if self.is_active(UnitActivities.ExecutingPlan) else None

    def claim_plan(self, plan_id: str | None) -> None:
        """Work for ``plan_id`` from now on: raise `ExecutingPlan` and keep the token, until an
        abort releases it. Called by an endpoint once it has accepted a request carrying the
        token. A request carrying another plan's never gets this far: the middleware refuses it."""
        if plan_id is None:
            return
        self.plan_id = plan_id
        if not self.is_active(UnitActivities.ExecutingPlan):
            self.start_activity(UnitActivities.ExecutingPlan, details=[plan_id])

    def release_plan(self) -> None:
        if self.is_active(UnitActivities.ExecutingPlan):
            self.end_activity(UnitActivities.ExecutingPlan)
        self.plan_id = None

    # ------------------------------------------------------------------- idleness
    # Design: mast-claude-config plans/unit_idleness_design.md (rev. 2026-10-13).

    #: Components whose activities make the unit busy, by the key `why_busy` reports them under.
    _BUSY_OWNERS = ("mount", "covers", "focuser", "stage", "imager")

    @property
    def why_busy(self) -> dict[str, list[str]]:
        """What keeps the unit busy, by owner -- `{}` when idle.

        The unit's own activities, every component's (the imager's wrapper and backend
        together), and guiding: PHD2's live state (`_guiding_live`, cached by `ontimer`) or the
        unit's `Guiding` flag, either one. Not `ImagerActivities.CoolingDown`: the camera
        cooling to its set point is preparation, not work done for anyone. Not tracking,
        which is a state, not an activity. Keyed by owner because flag names repeat across
        enums; the integers are never unioned.
        """
        busy: dict[str, list[str]] = {}

        unit_flags = list(self.activities_verbal or [])
        if self._guiding_live and "Guiding" not in unit_flags:
            unit_flags.append("Guiding")
        if unit_flags:
            busy["unit"] = unit_flags

        for owner in self._BUSY_OWNERS:
            component = getattr(self, owner, None)
            if component is None:
                continue
            names = list(component.activities_verbal or [])
            if owner == "imager":
                backend = getattr(component, "_backend", None)
                names += [n for n in (getattr(backend, "activities_verbal", None) or []) if n not in names]
                names = [n for n in names if n != ImagerActivities.CoolingDown.name]
            if names:
                busy[owner] = names
        return busy

    @property
    def is_busy(self) -> bool:
        return bool(self.why_busy)

    def is_idle(self) -> bool:
        """Not busy (see `why_busy`). Overrides `Activities.is_idle`, which reads only the
        unit's own flags -- a direct mount slew or a covers move raises none of those."""
        return not self.is_busy

    def _refresh_guiding_live(self) -> None:
        """Cache PHD2's guiding state for `why_busy`. A failed read keeps the previous value:
        guessing "not guiding" could shut down a unit the spectrograph is integrating on."""
        guider = getattr(self, "guider", None)
        if guider is None:
            self._guiding_live = False
            return
        try:
            self._guiding_live = bool(guider.is_guiding)
        except Exception:  # noqa: BLE001 -- keep the last answer; retried next tick
            logger.debug("idleness: could not read guider.is_guiding; keeping the last answer", exc_info=True)

    def _track_idleness(self) -> None:
        """`ontimer`'s idle clock, and the auto-shutdown.

        Runs only while STARTED_UP: in INITIALIZED there is nothing to shut down, and in
        SHUT_DOWN it already is -- both marks are cleared. Each tick stamps `_idle_since` on
        busy -> idle and `_active_since` on idle -> busy. Idle for
        `minutes_to_autoshutdown_on_idle` (read live; 0 disables) shuts the unit down -- a
        `shutdown`, never a `powerdown`. It cannot fire twice: while that shutdown runs the unit
        is busy (ShuttingDown), and once it completes the opstate is SHUT_DOWN.
        """
        if self.opstate != OpState.STARTED_UP:
            self._idle_since = self._active_since = None
            return

        self._refresh_guiding_live()
        now = time.monotonic()

        if self.is_busy:
            if self._active_since is None:
                self._active_since = now
            self._idle_since = None
            return

        if self._idle_since is None:
            self._idle_since = now
        self._active_since = None

        conf = self.unit_conf
        minutes = getattr(conf, "minutes_to_autoshutdown_on_idle", 0) if conf is not None else 0
        if minutes and now - self._idle_since >= minutes * 60:
            logger.info(
                f"auto-shutdown: idle for {(now - self._idle_since) / 60:.0f} min "
                f"(minutes_to_autoshutdown_on_idle={minutes})"
            )
            self.shutdown()

    def _idleness_status(self) -> dict:
        """The three FullUnitStatus idleness fields. All None outside STARTED_UP (unknown);
        `idle_seconds` None while busy, `active_seconds` None while idle."""
        unknown = {"idle_seconds": None, "active_seconds": None, "why_busy": None}
        if self.opstate != OpState.STARTED_UP:
            return unknown
        now = time.monotonic()
        try:
            busy = self.why_busy
        except Exception:  # noqa: BLE001 -- a sick component must not cost the whole status (#222)
            logger.exception("idleness: could not compute why_busy; reporting it unknown")
            return unknown
        return {
            "idle_seconds": None if busy or self._idle_since is None else round(now - self._idle_since, 1),
            "active_seconds": None if not busy or self._active_since is None else round(now - self._active_since, 1),
            "why_busy": busy,
        }

    def ontimer(self):  # noqa: C901
        if self.unit_shutdown_event.is_set():
            self.timer.cancel()
            return

        """
        Used in order to end activities that were started elsewhere in the code.
        """
        # UnitActivities.StartingUp: ended once every component's startup() has been called
        # and none still reports its own StartingUp. The first condition is not redundant:
        # do_startup calls them one after another, a component connects (seconds) before it
        # raises its flag, and the imager raises none -- so mid-dispatch there are ticks
        # with no component flag up. On 2026-10-11 that ended StartingUp after 1.9 s of a
        # 34 s startup, before the covers, focuser and stage had begun.
        if (
            self.is_active(UnitActivities.StartingUp)
            and not self._startup_dispatching
            and not (
                (self.mount and self.mount.is_active(MountActivities.StartingUp))
                or (self.imager and self.imager.is_active(ImagerActivities.StartingUp))
                or (self.stage and self.stage.is_active(StageActivities.StartingUp))
                or (self.focuser and self.focuser.is_active(FocuserActivities.StartingUp))
                or (self.covers and self.covers.is_active(CoverActivities.StartingUp))
            )
        ):
            self.end_activity(UnitActivities.StartingUp)
            # The startup sequence has completed. Into STARTED_UP only if no shutdown has been
            # received since -- that one completes into SHUT_DOWN instead.
            if self._last_lifecycle_command == "startup":
                self._set_opstate(OpState.STARTED_UP)

        # UnitActivities.Aborting: raised by abort(), ended once everything it reached stopped.
        if self.is_active(UnitActivities.Aborting) and not self._unsettled_by_abort():
            self.end_activity(UnitActivities.Aborting)

        self._end_shutting_down_when_done()

        self._track_idleness()

        # UnitActivities.AutofocusingPWI4
        if self.pw is not None and self.autofocuser is not None and self.is_active(UnitActivities.AutofocusingPWI4):
            autofocus_status = self.pw.status().autofocus
            if not autofocus_status:
                logger.error("Empty PWI4 autofocus status")
            elif not autofocus_status.is_running:  # type: ignore # it's done
                logger.info("PWI4 autofocus ended, getting status.")
                self.autofocus_result = AutofocusResult()
                self.autofocus_result.success = autofocus_status.success  # type: ignore
                if self.autofocus_result.success:
                    self.autofocus_result.best_position = autofocus_status.best_position  # type: ignore
                    self.autofocus_result.tolerance = autofocus_status.tolerance  # type: ignore

                    best_position = autofocus_status.best_position  # type: ignore
                    assert self.unit_conf is not None

                    def _save_known_as_good_position(conf: UnitConfig) -> None:
                        conf.focuser.known_as_good_position = best_position

                    # Only the write is guarded. This `try` used to wrap the retry
                    # decision below as well, which was harmless while `set_unit` logged
                    # and returned on failure -- but it now raises (a lost focus position
                    # is worth reporting), and refuses outright while the configuration is
                    # degraded. Leaving the retry inside would mean a unit that cannot
                    # reach its controller also silently stops retrying autofocus.
                    try:
                        # update_unit, not set_unit: it mutates a private copy. Editing
                        # what unit_conf returns would change the model every other
                        # component in this process is reading, and a later configuration
                        # generation would silently revert it.
                        Config().update_unit(_save_known_as_good_position)
                        logger.info(f"autofocus: saved {best_position=} in the configuration for unit {self.hostname}.")
                    except Exception as e:
                        logger.exception(
                            "failed to save unit_conf for ['focuser']['know_as_good_position']",
                            exc_info=e,
                        )

                    if autofocus_status.tolerance > self.autofocus_max_tolerance:  # type: ignore
                        if self.autofocus_try < Unit.MAX_AUTOFOCUS_TRIES:
                            self.autofocus_try += 1
                            logger.info(
                                f"autofocus: latest {autofocus_status.tolerance=} greater than"  # type: ignore
                                + f"{self.autofocus_max_tolerance=}, starting autofocus "
                                + f"try #{self.autofocus_try}"
                            )
                            self.autofocuser.start_pwi4_autofocus()
                        else:
                            logger.info(
                                f"autofocus: failed to reach {self.autofocus_max_tolerance=} "
                                + f"in {Unit.MAX_AUTOFOCUS_TRIES=}"
                            )
                    else:
                        self.autofocus_try = 0
                else:
                    logger.error("PlaneWave autofocus failed")
                    self.autofocus_result.best_position = None
                    self.autofocus_result.tolerance = None
                self.autofocus_result.time_stamp = datetime.datetime.now(tz=datetime.UTC).isoformat()

                self.end_activity(UnitActivities.AutofocusingPWI4)
            else:
                logger.info(f"PlaneWave autofocus in progress {self.autofocus_try=}")

    def end_lifespan(self):
        """Shut down, wait for it to finish, then tear the process's timers down.

        The wait is unbounded by design (opmode-design 11): the unit does not cut its own
        shutdown short; the process manager's kill timeout is the backstop.
        """
        logger.info("unit end lifespan")
        self.shutdown()
        while self.is_shutting_down:
            time.sleep(0.5)
        self._teardown()

    def _teardown(self) -> None:
        """Stop the unit's timer and, through the event, every component's. Process exit only."""
        self.timer.cancel()
        self.unit_shutdown_event.set()

    def start_lifespan(self):
        """The one place the opmode is acted on (opmode-design 4a).

        INITIALIZED in both modes -- constructed, not yet started. `development` then starts at
        once, as a unit always has, and becomes STARTED_UP when that completes; `production`
        waits for the `startup` endpoint. (INITIALIZED used to be production's alone, while
        development went straight to RUNNING on receipt -- with the opstate now set on
        completion, development would otherwise sit visibly in INITIALIZING during its first
        startup.) Construction has already happened, in `main()`.
        """
        logger.info(f"unit start lifespan, opmode={self.opmode} (from {self.opmode_source})")
        self._set_opstate(OpState.INITIALIZED)
        if self.is_development:
            self.startup()

    @property
    def _operational_components(self) -> list[Component]:
        """The components this unit's own readiness depends on.

        A list, not a set: `why_not_operational` publishes these in order, and a set's
        order changes from one process to the next.
        """
        components = list(self.components)
        if self.unit_conf and self.unit_conf.name.lower() == "mastw":
            components = [c for c in components if c is not self.covers]
        return components

    @property
    def operational(self) -> bool:
        if self._init_errors:
            return False
        return all(c.operational for c in self._operational_components)

    @property
    def why_not_operational(self) -> list[str]:
        # `operational` returns early on an init error; this deliberately does not. A unit
        # that failed to build a component is not operational whatever the rest report, but
        # that error is only one reason among them -- returning it alone hides the others.
        reasons = list(self._init_errors)
        return reasons + list(chain.from_iterable(c.why_not_operational for c in self._operational_components))

    def _required(self, name: str, component: _T | None) -> _T:
        """`component`, or raise saying which one is missing and why.

        `_try_init` leaves a component that failed to build as None, deliberately: a unit
        still serves the components it does have. But an operation that cannot proceed
        without one used to dereference it anyway, and the first symptom was
        `AttributeError: 'NoneType' object has no attribute ...` several frames from the
        cause, with nothing naming the component.

        Asking through here names it, and carries `why_not_operational` so the answer to
        "why is it missing" arrives with the failure instead of having to be looked up.
        The `required_*` properties below are the typed front doors; they exist per
        component so a caller gets `Mount` rather than `Mount | None` and the type checker
        can follow it.
        """
        if component is None:
            why = "; ".join(self.why_not_operational) or "no reason recorded"
            raise ComponentUnavailableError(f"{name} is unavailable ({why})")
        return component

    @property
    def required_unit_conf(self) -> UnitConfig:
        """This unit's configuration, or raise rather than return None.

        `unit_conf` is None when `Config` is degraded -- Mongo unreachable and no usable
        boot cache. An operation that needs configuration cannot proceed then, and saying
        so names the cause; dereferencing None reports a missing attribute instead.
        """
        return self._required("unit_conf (configuration)", self.unit_conf)

    @property
    def required_mount(self) -> Mount:
        return self._required("mount", self.mount)

    @property
    def required_imager(self) -> Imager:
        return self._required("imager", self.imager)

    @property
    def required_focuser(self) -> Focuser:
        return self._required("focuser", self.focuser)

    @property
    def required_stage(self) -> Stage:
        return self._required("stage", self.stage)

    @property
    def required_covers(self) -> Covers:
        return self._required("covers", self.covers)

    @property
    def required_pw(self) -> pwi4_client.PWI4:
        return self._required("pw (PWI4 client)", self.pw)

    @property
    def required_guider(self) -> "Guider":
        return self._required("guider", self.guider)

    @property
    def required_acquirer(self) -> Acquirer:
        return self._required("acquirer", self.acquirer)

    @property
    def required_solver(self) -> Solver:
        return self._required("solver", self.solver)

    @property
    def required_autofocuser(self) -> Autofocuser:
        return self._required("autofocuser", self.autofocuser)

    @property
    def name(self) -> str:
        return "unit"

    @property
    def detected(self) -> bool:
        # return all([comp.detected for comp in self.components])
        return True

    @property
    def was_shut_down(self) -> bool:
        return self._was_shut_down

    async def unit_visual_ws(self, websocket: WebSocket):
        logger.info(f"accepting on {websocket=} ...")
        await websocket.accept()
        self.connected_clients.append(websocket)
        logger.info(f"added {websocket} to self.connected_clients")
        try:
            while True:
                _ = await websocket.receive_text()
        except WebSocketDisconnect:
            self.connected_clients.remove(websocket)
            logger.info(f"removed {websocket} from self.connected_clients")

    async def push_image_to_dashboards(self, image: np.ndarray):
        transposed_image = np.transpose(image.astype(np.uint16))
        image_pil = Image.fromarray(transposed_image)
        with io.BytesIO() as output:
            image_pil.save(output, format="PNG")
            png_data = output.getvalue()

        for websocket in self.connected_clients:
            try:
                logger.info(f"pushing to {websocket.url=} ...")
                await websocket.send_bytes(png_data)
                # loop = asyncio.get_event_loop()
                # loop.run_until_complete(websocket.send(png_data))
            except Exception:
                logger.exception("websocket.send error")

    @endpoint(tier=Tier.OPERATION, completion=UnitActivities.Exposing, autostartup=True)
    def expose(
        self,
        ra_j2000_hours: Annotated[
            str | float | None,
            Query(
                pattern=RA_PATTERN,
                description=(
                    "### Right Ascension (J2000) in either:\n"
                    "- decimal hours (e.g., `12.5`) or\n"
                    "- sexagesimal format (e.g., `12:30:45.123`). \n"
                    "- Decimal range: `0 <= RA < 24`.\n"
                    "If not supplied, taken from telescope"
                ),
            ),
        ] = None,
        dec_j2000_degs: Annotated[
            str | float | None,
            Query(
                pattern=DEC_PATTERN,
                description=(
                    "### Declination (J2000) in either:\n"
                    "- decimal degrees (e.g., `-45.5`) or\n"
                    "- sexagesimal format (e.g., `-45:30:00.123`). \n"
                    "- Decimal range: `-90 <= DEC <= 90`.\n"
                    "If not supplied, taken from telescope"
                ),
            ),
        ] = None,
        subfolder: str | None = None,
        exposure_seconds: float = 3,
        repeats: int = 1,
        cadence_seconds: Annotated[
            float,
            Query(
                description=(
                    "#### Seconds from one exposure **start** to the next.\n"
                    "- omitted or `0` - no pacing; each exposure follows the one before\n"
                    "- otherwise the run is paced to this period, measured start to start\n"
                    "- an exposure that overruns the period does **not** shorten the next "
                    "one or skip it: the cadence is best-effort, and the run simply falls "
                    "behind"
                ),
            ),
        ] = 0,
        # DEPRECATED 2026-09-08, audit 2026-11-08 -- delete this parameter and its refusal
        # below once nothing is still sending it. It is here because FastAPI ignores a query
        # parameter it does not know: without it a stale Swagger URL or a saved call would
        # be answered `Ok`, run with no pacing whatsoever, and say nothing about why.
        seconds_between_exposures: Annotated[
            float | None,
            Query(
                deprecated=True,
                description="**Renamed to `cadence_seconds`.** Supplying this is refused; it is not read.",
            ),
        ] = None,
        fiber_x: int | None = None,
        fiber_y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        # An IntEnum, not ASI_294MM_SUPPORTED_BINNINGS_LITERAL. This is a QUERY parameter,
        # so its value arrives as a string, and pydantic will not coerce "1" into
        # Literal[1, 2] -- every request that supplied a binning was rejected before this
        # method ran, with `Input should be 1 or 2` against an input of '1'. The parameter
        # was therefore unusable: omittable, never settable, so bin 2 was unreachable over
        # HTTP. Members are ints, so everything downstream (ImagerSettings.binning is still
        # the literal) takes it unchanged.
        binning: asi.Asi294mmBinning = asi.Asi294mmBinning.one,
        gain: int = asi.ASI_294MM_DEFAULT_GAIN,
        ra_offsets: Annotated[
            str | list[str] | list[float] | None,
            Query(
                description=(
                    "#### Optional RA offsets applied between exposures.\n"
                    "**Arcseconds of RA, as plain decimals.**\n"
                    "- passed to PWI4's mount offset as they are: arcseconds of right ascension, "
                    "not an angle on the sky, so the field moves `cos(dec)` times the value\n"
                    "- omitted or empty - no RA offsetting\n"
                    "- one value - used after every repeat (e.g. `1.5`)\n"
                    "- exactly `repeats` values - one each (e.g. `1.5 -2 0`)\n"
                    f"- each value must be within **±{MAX_OFFSET_ARCSEC:g} arcsec "
                    f"(±{MAX_OFFSET_DEGREES}°)**; to move further, slew with "
                    "`ra_j2000_hours`/`dec_j2000_degs`"
                ),
            ),
        ] = None,
        dec_offsets: Annotated[
            str | list[str] | list[float] | None,
            Query(
                description=(
                    "#### Optional DEC offsets applied between exposures.\n"
                    "**Arcseconds, as plain decimals.**\n"
                    "- omitted or empty - no DEC offsetting\n"
                    "- one value - used after every repeat (e.g. `1.5`)\n"
                    "- exactly `repeats` values - one each (e.g. `1.5 -2 0`)\n"
                    f"- each value must be within **±{MAX_OFFSET_ARCSEC:g} arcsec "
                    f"(±{MAX_OFFSET_DEGREES}°)**; to move further, slew with "
                    "`ra_j2000_hours`/`dec_j2000_degs`"
                ),
            ),
        ] = None,
    ) -> CanonicalResponse:
        """Expose, optionally after a slew, leaving the mount's tracking as it was found.

        If the mount was already tracking, `expose` neither re-commands nor stops it: the
        caller that started tracking owns it. Otherwise `expose` starts tracking for the run
        and stops it afterwards, also when the run fails.

        Answers before it exposes. `status.latest.exposure` describes the run from the first
        status read after the answer; the `subfolder` sent ends its `local_products_path`.
        Its `frames` lists every frame attempted, in order: `name` (on the share, under
        `shared_products_path`), `date_obs` and `exposure_seconds` from the frame's header,
        and `error` for a frame that failed or was aborted. A frame PHD2 failed to save is
        reported there, not counted in `completed`, and the run goes on.

        - PHD2, not guiding: `[date_obs, date_obs + exposure_seconds]` is the frame's real
          window, in the unit's clock
        - PHD2 while guiding: PHD2 saves the guide frame it already has, so `date_obs` can
          predate the request and `exposure_seconds` is the guide exposure
        - ASCOM and ZWO backends: `DATE-OBS` is stamped at save time, after the exposure

        Beside an open spiral session: refused while one opened with frames is open (it holds
        the imager; end it with `spiral_end_path` or `unit/abort`) and while a session's step
        is moving the mount. With a session opened with `frames=false` it runs, but refuses
        coordinates and offsets, which would move the mount outside PWI4's spiral.
        """

        if seconds_between_exposures is not None:
            return CanonicalResponse(
                errors=[
                    "expose: seconds_between_exposures was renamed to cadence_seconds, and is "
                    "seconds from one exposure start to the next"
                ]
            )

        if self.imager is None:
            return CanonicalResponse(errors=["imager is not initialized"])

        # Ahead of the slew: a second call must not move the mount out from under a run in
        # flight, and one flag bit cannot represent two runs -- the first to finish would
        # clear it while the second is still exposing.
        if self.is_active(UnitActivities.Exposing):
            return CanonicalResponse(errors=["expose: an exposure run is already in flight"])

        # Both or neither. A coordinate on its own used to be accepted and then quietly
        # dropped: the slew below requires BOTH to be floats, so supplying only RA meant
        # no slew, no error, and a caller believing it had pointed somewhere it had not.
        if (ra_j2000_hours is None) != (dec_j2000_degs is None):
            given, missing = (
                ("ra_j2000_hours", "dec_j2000_degs") if dec_j2000_degs is None else ("dec_j2000_degs", "ra_j2000_hours")
            )
            return CanonicalResponse(
                errors=[
                    (
                        f"expose: {given} was supplied without {missing}; "
                        "supply both to slew, or neither to expose where the telescope is pointing"
                    )
                ]
            )

        # One call, whatever the form -- see the note in acquirer.py. This endpoint's
        # pattern was the colon-only copy, so the space-separated form was rejected
        # here while acquirer accepted it; both now share RA_PATTERN/DEC_PATTERN.
        if ra_j2000_hours:
            try:
                ra_j2000_hours = sexagesimal_hours_to_decimal(ra_j2000_hours)
            except ValueError as e:
                return CanonicalResponse(errors=[f"expose: bad ra_j2000_hours '{ra_j2000_hours}' -- {e}"])

        if dec_j2000_degs:
            try:
                dec_j2000_degs = sexagesimal_degrees_to_decimal(dec_j2000_degs)
            except ValueError as e:
                return CanonicalResponse(errors=[f"expose: bad dec_j2000_degs '{dec_j2000_degs}' -- {e}"])

        # Every parameter is checked before the mount is commanded: these are pure, and a
        # rejected offset list must not leave the telescope somewhere new.
        try:
            ra_offsets = resolve_offsets(ra_offsets, repeats, "ra_offsets")
            dec_offsets = resolve_offsets(dec_offsets, repeats, "dec_offsets")
        except ValueError as e:
            return CanonicalResponse(errors=[f"expose: {e}"])

        try:
            fiber_x, fiber_y, width, height = resolve_exposure_roi(
                fiber_x, fiber_y, width, height, self.imager.camera_x_size, self.imager.camera_y_size
            )
        except ValueError as e:
            return CanonicalResponse(errors=[f"expose: {e}"])

        # Held from here until `Exposing` is raised, which every spiral verb refuses on: a
        # step cannot slip in between, and an imaging session's series is never overwritten
        # (MAST_unit#232, #385).
        moves_mount = ra_j2000_hours is not None or ra_offsets is not None or dec_offsets is not None
        with self.spiral.held_for_expose(moves_mount) as refusal:
            if refusal is not None:
                return CanonicalResponse(errors=[f"expose: {refusal}"])
            assert self.mount is not None
            # Read before the slew: PWI4 engages tracking at the end of an equatorial goto, so
            # afterwards the mount always looks like someone else's.
            mount_was_tracking = self.mount.is_tracking
            if (ra_j2000_hours is not None and isinstance(ra_j2000_hours, float)) and (
                dec_j2000_degs is not None and isinstance(dec_j2000_degs, float)
            ):
                logger.info(f"slewing mount to ra={ra_j2000_hours}, dec={dec_j2000_degs}")
                self.mount.goto_ra_dec_j2000(ra=ra_j2000_hours, dec=dec_j2000_degs)
                self.mount.wait_until_settled(SettleMode.SLEW)

            # Raised here, not in the thread body: Thread.start() returns once the thread has
            # begun bootstrapping, not once the target runs, so a caller that polls the instant
            # it sees this Ok would find the unit idle and read the run as already over.
            # do_expose's outermost `finally` is what ends it.
            self._expose_cancelled.clear()
            # The record before the run, so the first status read after this Ok describes it.
            default_folder = PathMaker().make_exposures_folder()
            self.latest_exposure = LatestExposure(exposure_seconds=exposure_seconds, repeats=repeats).begin(
                os.path.join(default_folder, subfolder) if subfolder else default_folder, self.plan_owner
            )
            self._latest_exposure_file = LATEST_FILE if subfolder else None
            self.start_activity(UnitActivities.Exposing, details=[f"{repeats} x {exposure_seconds}s"])
            Thread(
                name="expose-thread",
                target=self.do_expose,
                args=[
                    subfolder,
                    exposure_seconds,
                    repeats,
                    ra_offsets,
                    dec_offsets,
                    cadence_seconds,
                    fiber_x,
                    fiber_y,
                    width,
                    height,
                    binning,
                    gain,
                    mount_was_tracking,
                    self.latest_exposure,
                ],
            ).start()
        return CanonicalResponse_Ok

    def do_expose(
        self,
        subfolder: str | None = None,
        exposure_seconds: float = 3,
        repeats: int = 1,
        ra_offsets: list[float] | None = None,
        dec_offsets: list[float] | None = None,
        cadence_seconds: float = 0,
        fiber_x: int = 6000,
        fiber_y: int = 2500,
        width: int = 1500,
        height: int = 1300,
        binning: asi.ASI_294MM_SUPPORTED_BINNINGS_LITERAL = 1,
        gain: int = asi.ASI_294MM_DEFAULT_GAIN,
        mount_was_tracking: bool = False,
        latest: LatestExposure | None = None,
    ) -> CanonicalResponse:

        assert self.mount is not None
        assert self.imager is not None

        op = function_name()
        seconds = exposure_seconds
        failure: str | None = None

        try:
            if not mount_was_tracking:
                self.mount.start_tracking()
            exposure_series = self.imager.start_exposure_series(purpose="unit.do_exposure")
            try:
                self._expose_repeatedly(
                    repeats,
                    seconds,
                    subfolder,
                    gain,
                    binning,
                    fiber_x,
                    fiber_y,
                    width,
                    height,
                    ra_offsets,
                    dec_offsets,
                    cadence_seconds,
                    latest,
                )
            except Exception as ex:
                # This runs in `expose-thread`, where an exception would otherwise vanish
                # entirely -- the endpoint has already returned "ok" to the caller. Logging
                # is the only trace there is; the finally below is what keeps the exposure
                # series from dangling and stops the tracking this run started.
                logger.exception(f"{op}: exposure run failed")
                failure = f"the exposure run failed: {ex!r}"
                return CanonicalResponse(errors=[f"{op}: exposure run failed, see the log"])
            finally:
                self.imager.end_exposure_series(exposure_series)
                if not mount_was_tracking:
                    self.mount.stop_tracking()
            return CanonicalResponse_Ok
        finally:
            # Outside the inner try, because start_tracking() and start_exposure_series()
            # are outside it too: either can raise, and the flag `expose` raised would then
            # be stranded set for the life of the process, with the run visibly never over.
            self.end_activity(UnitActivities.Exposing)
            if latest is not None:
                if failure is None and self._expose_cancelled.is_set():
                    failure = "aborted"
                if failure is None and latest.completed < (latest.repeats or 0):
                    failure = f"{latest.completed} of {latest.repeats} frames"
                latest.finish(failure is None, [failure] if failure else None)
                # Its own folder (a subfolder) gets latest.json; the night's shared Exposures/
                # folder gets one file per run, named after its start.
                latest.write(getattr(self, "_latest_exposure_file", None) or _expose_record_name(latest))

    def _expose_repeatedly(
        self,
        repeats: int,
        seconds: float,
        subfolder: str | None,
        gain: int,
        binning: asi.ASI_294MM_SUPPORTED_BINNINGS_LITERAL,
        fiber_x: int,
        fiber_y: int,
        width: int,
        height: int,
        ra_offsets: list[float] | None,
        dec_offsets: list[float] | None,
        cadence_seconds: float,
        latest: LatestExposure | None = None,
    ) -> None:
        assert self.mount is not None
        assert self.imager is not None
        op = function_name()
        for repeat in range(repeats):
            if self._expose_cancelled.is_set():
                logger.info(f"{op}: cancelled before exposure #{repeat} (of {repeats})")
                return

            next_start = None
            if cadence_seconds != 0.0:
                next_start = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(seconds=cadence_seconds)

            unit_roi = UnitRoi(fiber_x, fiber_y, width, height)
            default_folder = PathMaker().make_exposures_folder()
            base_folder = os.path.join(default_folder, subfolder) if subfolder else default_folder
            imager_settings = ImagerSettings(
                seconds=seconds,
                base_folder=base_folder,
                gain=gain,
                binning=binning,
                roi=ImagerRoi.from_other(roi=unit_roi),
                tags={"roi": None},
                save=True,
            )
            self.imager.latest_settings = imager_settings

            logger.info(f"{op}: starting exposure #{repeat} (of {repeats})")
            # image_path is already set: ImagerSettings.model_post_init calls
            # make_file_name() when base_folder is given, so the name exists before the
            # exposure starts -- which is what lets the file be protected while it is
            # being written. protect() also marks it a product, so a release_folder on
            # the containing folder cannot discard it.
            image_path = imager_settings.image_path
            if image_path is None:
                _start_exposure_or_raise(self.imager, imager_settings)
            else:
                frame = _take_frame(self.imager, imager_settings, image_path, self._expose_cancelled, latest)
                # An aborted exposure is released without a readout, so there is no file
                # here to move and `move_ram_to_shared` would be the next exception.
                if frame.error == ABORTED_FRAME:
                    logger.info(f"{op}: cancelled during exposure #{repeat} (of {repeats}); no frame to move")
                    return
                if frame.error is not None:
                    logger.error(f"{op}: exposure #{repeat} (of {repeats}): {frame.error}")
                else:
                    filer.move_ram_to_shared(image_path)

            if next_start is not None:
                # total_seconds(), not `.seconds`, which is the seconds-of-day component of
                # a timedelta and drops the sub-second remainder.
                period = (next_start - datetime.datetime.now(tz=datetime.UTC)).total_seconds()
                if period > 0:
                    logger.info(f"{op}: holding the {cadence_seconds}s cadence, {period:.1f}s to the next start ...")
                    if self._expose_cancelled.wait(timeout=period):
                        logger.info(f"{op}: cancelled while holding the cadence")
                        return
                else:
                    logger.info(
                        f"{op}: exposure #{repeat} overran the {cadence_seconds}s cadence "
                        f"by {-period:.1f}s; starting the next one now"
                    )

            if ra_offsets is not None or dec_offsets is not None:
                if ra_offsets is not None and dec_offsets is not None:
                    logger.info(f"offsetting mount ra={ra_offsets[repeat]}, dec={dec_offsets[repeat]}")
                    self.mount.pw.mount_offset(
                        ra_add_arcsec=ra_offsets[repeat],
                        dec_add_arcsec=dec_offsets[repeat],
                    )
                elif ra_offsets is not None:
                    logger.info(f"offsetting mount ra={ra_offsets[repeat]}")
                    self.mount.pw.mount_offset(ra_add_arcsec=ra_offsets[repeat])
                elif dec_offsets is not None:
                    logger.info(f"offsetting mount dec={dec_offsets[repeat]}")
                    self.mount.pw.mount_offset(dec_add_arcsec=dec_offsets[repeat])
                self.mount.wait_until_settled(SettleMode.OFFSET_STEP)
        # Closing the series and stopping tracking belong to do_expose's `finally`, so
        # that they happen whether or not this returns normally. They must NOT be here.

    @endpoint(tier=Tier.OPERATION, autostartup=True)
    def endpoint_test_stage_repeatability(
        self,
        start_position: int | str = 50000,
        end_position: int | str = 300000,
        step: int | str = 25000,
        exposure_seconds: int | str = 5,
        binning: int | str = 1,
        gain: int | str = asi.ASI_294MM_DEFAULT_GAIN,
    ) -> CanonicalResponse:
        Thread(
            name="test-stage-repeatability",
            target=self.do_test_stage_repeatability,
            args=[start_position, end_position, step, exposure_seconds, binning, gain],
        ).start()
        return CanonicalResponse_Ok

    def do_test_stage_repeatability(  # noqa: C901
        self,
        start_position: int | str = 50000,
        end_position: int | str = 300000,
        step: int | str = 25000,
        exposure_seconds: int | str = 5,
        binning: asi.ASI_294MM_SUPPORTED_BINNINGS_LITERAL = 1,
        gain: int | str = asi.ASI_294MM_DEFAULT_GAIN,
    ) -> CanonicalResponse:

        assert self.imager is not None
        assert self.stage is not None

        op = function_name()

        if isinstance(start_position, str):
            start_position = int(start_position)
        if isinstance(end_position, str):
            end_position = int(end_position)
        if isinstance(step, str):
            step = int(step)
        if isinstance(exposure_seconds, str):
            exposure_seconds = int(exposure_seconds)
        if isinstance(gain, str):
            gain = int(gain)

        reference_position = start_position

        repeatablility_exposure_series = self.imager.start_exposure_series("unit.do_test_stage_repeatability")

        for position in range(start_position + step, end_position, step):
            logger.info(f"{op}: moving stage to {reference_position=}")
            self.stage.move_absolute(reference_position)
            while self.stage.is_active(StageActivities.Moving):
                time.sleep(0.5)

            # expose at reference
            exposure_settings = ImagerSettings(
                seconds=exposure_seconds,
                base_folder=PathMaker().make_exposures_folder(),
                gain=gain,
                binning=binning,
                roi=None,
                tags={
                    "stage-repeatability": None,
                    "reference-for": position,
                },
                save=True,
            )

            self.imager.start_exposure(exposure_settings)
            if exposure_settings.image_path is not None:
                self.imager.wait_for_image_saved()
                logger.info(f"{op}: reference image was saved")
                filer.move_ram_to_shared(exposure_settings.image_path)

            # expose at shifted position
            logger.info(f"{op}: moving stage to shifted {position=}")
            self.stage.move_absolute(position)
            while self.stage.is_active(StageActivities.Moving):
                time.sleep(0.5)

            exposure_settings = ImagerSettings(
                seconds=exposure_seconds,
                base_folder=PathMaker().make_exposures_folder(),
                gain=gain,
                binning=binning,
                roi=None,
                tags={
                    "stage-repeatability": None,
                    "position": position,
                },
                save=True,
            )
            self.imager.start_exposure(exposure_settings)
            if exposure_settings.image_path is not None:
                self.imager.wait_for_image_saved()
                logger.info(f"{op}: image at {position=} was saved")
                filer.move_ram_to_shared(exposure_settings.image_path)

        self.imager.end_exposure_series(repeatablility_exposure_series)

        logger.info(f"{op}: done.")
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=UnitActivities.Dancing, autostartup=False)
    def endpoint_start_dancing(self, style: str = DEFAULT_STYLE, covers: bool = False):
        """Start the unit dancing `style` (see `dance.STYLES`) and return at once; `Dancing` clears when it is over.

        The mount homes, walks the steps with half a second's rest at each, and homes again
        (`Mount.dance_alt_az`). With `covers`, the mirror covers are opened while the mount first
        homes -- the first step waits for both -- and closed while it homes at the end; a dance
        that ends early (stopped, or failed) closes them too. Without it the covers are left as
        they are. Does not start the unit up. Refused while anything else is at work.
        `stop_dancing` or `abort` ends it: the dance hears the flag clear within a poll.
        """
        op = function_name()
        try:
            path = dance_path(style)
        except ValueError as e:
            return CanonicalResponse(errors=[f"{op}: {e}"])
        if self.is_active(UnitActivities.Dancing):
            return CanonicalResponse(errors=[f"{op}: already dancing"])
        in_the_way = (*_ABORTABLE_WORK, UnitActivities.Aborting)
        busy = [_flag_name(flag) for flag in in_the_way if flag is not UnitActivities.Dancing and self.is_active(flag)]
        if busy:
            return CanonicalResponse(errors=[f"{op}: not while the unit is busy: {', '.join(busy)}"])
        try:
            mount = self.required_mount
            the_covers = self.required_covers if covers else None
        except Exception as e:  # noqa: BLE001 -- _required says which component is missing
            return CanonicalResponse(errors=[f"{op}: {e}"])
        if the_covers is not None and not the_covers.connected:
            return CanonicalResponse(errors=[f"{op}: covers not connected"])
        logger.info(f"{op}: dancing the {style} ({len(path)} steps)" + (", with the covers" if covers else ""))
        self.start_activity(UnitActivities.Dancing, details=[style, "covers"] if covers else [style])
        Thread(name="dance", target=self.do_dance, args=(mount, path, style, the_covers)).start()
        return CanonicalResponse_Ok

    def do_dance(self, mount: Mount, path: list[Step], style: str, covers: Covers | None = None) -> None:
        """The dance thread: walk `path` while `Dancing` is raised, and always lower it.

        With `covers`, they are opened alongside the first homing and closed alongside the
        last; if the dance ends before the last homing began, they are closed here instead.
        """
        op = function_name()
        closing_began = False

        opening = closing = None
        if covers is not None:

            def began_closing() -> str | None:
                nonlocal closing_began
                closing_began = True
                return _move_covers(covers, "close")

            opening = AlongsideHoming(
                "opening the covers",
                start=lambda: _move_covers(covers, "open"),
                progress=lambda: _covers_progress(covers, CoversState.Open, CoverActivities.Opening),
            )
            closing = AlongsideHoming(
                "closing the covers",
                start=began_closing,
                progress=lambda: _covers_progress(covers, CoversState.Closed, CoverActivities.Closing),
            )
        try:
            error = mount.dance_alt_az(
                path,
                lambda: self.is_active(UnitActivities.Dancing),
                alongside_first_homing=opening,
                alongside_last_homing=closing,
            )
            if error:
                logger.error(error)
                self.errors.append(error)
        except Exception as e:  # noqa: BLE001 -- a thread: nobody else would see it
            logger.exception(f"{op}: the {style} failed")
            self.errors.append(f"{op}: the {style} failed: {e!r}")
        finally:
            if covers is not None and not closing_began:
                logger.info(f"{op}: the {style} ended early; closing the covers")
                if covers.is_active(CoverActivities.Opening):
                    covers.end_activity(CoverActivities.Opening)
                error = _move_covers(covers, "close")
                if error:
                    logger.error(f"{op}: closing the covers after the {style}: {error}")
                    self.errors.append(f"{op}: closing the covers after the {style}: {error}")
            self.end_activity(UnitActivities.Dancing)

    @endpoint(tier=Tier.OPERATION, completion=Completion.IMMEDIATE)
    async def endpoint_stop_dancing(self):
        """Stop dancing: clear `Dancing` (the dance hears it) and stop the mount where it is."""
        logger.info("unit.dance: stopping dancing ...")
        was_dancing = self.is_active(UnitActivities.Dancing)
        self.end_activity(UnitActivities.Dancing)
        if was_dancing and self.mount is not None:
            self.mount.abort()
        return CanonicalResponse_Ok

    # --- synchronized dancing: the staged API control sequences (sync_dancing_design.md 3) -------
    # Each stage raises `SyncDancing` before the endpoint answers and clears it when the stage is
    # done on its thread -- so control, which drives one stage across every unit, barriers on the
    # flag. The `_sync_dancing` session (not the flag, which is down between stages) is what says a
    # dance is in progress. The stages are built on the Phase 0 primitives `Mount._home_for_dance`
    # (start/end homings, covers alongside) and `Mount._dance_step` (one goto).

    def _sync_stage_running(self) -> bool:
        """`keep_going` for a sync-dance stage: the stage runs while `SyncDancing` is raised, so a
        stop or abort (which clears it) is heard within a poll by the mount primitive."""
        return self.is_active(UnitActivities.SyncDancing)

    def _require_in_sync_dance(self, op: str) -> CanonicalResponse | None:
        """None if a step/end may run now, else why not: no `sync_dancing_start`, or a stage still
        in flight. Control sequences the stages, so this is insurance against a stray or early call."""
        if not self._sync_dancing:
            return CanonicalResponse(errors=[f"{op}: not in a synchronized dance; call sync_dancing_start first"])
        if self.is_active(UnitActivities.SyncDancing):
            return CanonicalResponse(errors=[f"{op}: the previous sync-dance stage is still in progress"])
        return None

    def _run_sync_stage(self, stage: str, work: Callable[[], str | None]) -> None:
        """Raise `SyncDancing` and run one stage's `work` on a thread (`do_sync_dance_stage`),
        lowering the flag when it finishes. The flag is up by the time the endpoint returns (control's
        barrier); the thread does the work and clears it."""
        self.start_activity(UnitActivities.SyncDancing, details=[stage])
        Thread(name=f"sync_dancing_{stage}", target=self.do_sync_dance_stage, args=(stage, work)).start()

    def do_sync_dance_stage(self, stage: str, work: Callable[[], str | None]) -> None:
        """One synchronized-dance stage, on its thread: run `work`, record any error, and always lower
        `SyncDancing` so control's barrier clears. The `do_`-named thread entry point for the staged
        dance; an error is recorded, never raised onto the thread."""
        op = f"sync_dancing_{stage}"
        try:
            error = work()
            if error:
                logger.error(error)
                self.errors.append(error)
        except Exception as e:  # noqa: BLE001 -- a thread: nobody else would see it
            logger.exception(f"{op} failed")
            self.errors.append(f"{op} failed: {e!r}")
        finally:
            self.end_activity(UnitActivities.SyncDancing)

    @endpoint(tier=Tier.OPERATION, completion=UnitActivities.SyncDancing, autostartup=False)
    def endpoint_sync_dancing_start(self, covers: bool = True):
        """Begin a control-coordinated synchronized dance: home the mount -- opening the covers
        alongside the homing with `covers` -- and return at once with `SyncDancing` raised; it clears
        when the homing is done, which is control's barrier. `sync_dancing_step` (one per alt/az) then
        `sync_dancing_end` follow. Refused while the unit is otherwise busy, or already dancing. Does
        not start the unit up."""
        op = function_name()
        if self._sync_dancing:
            return CanonicalResponse(errors=[f"{op}: already in a synchronized dance"])
        in_the_way = (*_ABORTABLE_WORK, UnitActivities.Aborting)
        busy = [_flag_name(flag) for flag in in_the_way if flag is not UnitActivities.SyncDancing and self.is_active(flag)]
        if busy:
            return CanonicalResponse(errors=[f"{op}: not while the unit is busy: {', '.join(busy)}"])
        try:
            mount = self.required_mount
            the_covers = self.required_covers if covers else None
        except Exception as e:  # noqa: BLE001 -- _required says which component is missing
            return CanonicalResponse(errors=[f"{op}: {e}"])
        if the_covers is not None and not the_covers.connected:
            return CanonicalResponse(errors=[f"{op}: covers not connected"])
        logger.info(f"{op}: starting a synchronized dance" + (", with the covers" if the_covers is not None else ""))
        self._sync_dancing = True
        self._sync_dance_covers = the_covers
        self._sync_dance_step = 0
        opening = _opening_covers(the_covers) if the_covers is not None else None
        self._run_sync_stage(
            "start",
            lambda: mount._home_for_dance("before", self._sync_stage_running, alongside=opening),
        )
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=UnitActivities.SyncDancing, autostartup=False)
    def endpoint_sync_dancing_step(self, alt: float, az: float):
        """One step of a synchronized dance: slew to `(alt, az)` and return at once with `SyncDancing`
        raised; it clears when the slew is done (control's barrier). Must follow `sync_dancing_start`.
        Does not start the unit up."""
        op = function_name()
        refusal = self._require_in_sync_dance(op)
        if refusal is not None:
            return refusal
        try:
            mount = self.required_mount
        except Exception as e:  # noqa: BLE001
            return CanonicalResponse(errors=[f"{op}: {e}"])
        self._sync_dance_step += 1
        number = self._sync_dance_step
        self._run_sync_stage(
            "step",
            lambda: mount._dance_step(op, number, number, float(alt), float(az), self._sync_stage_running),
        )
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=UnitActivities.SyncDancing, autostartup=False)
    def endpoint_sync_dancing_end(self, covers: bool = True):
        """End a synchronized dance: home the mount -- closing the covers alongside the homing with
        `covers`, if `sync_dancing_start` opened them -- and return at once with `SyncDancing` raised;
        it clears when the homing is done, and the session closes. Must follow `sync_dancing_start`."""
        op = function_name()
        refusal = self._require_in_sync_dance(op)
        if refusal is not None:
            return refusal
        try:
            mount = self.required_mount
        except Exception as e:  # noqa: BLE001
            return CanonicalResponse(errors=[f"{op}: {e}"])
        the_covers = self._sync_dance_covers if covers else None
        closing = _closing_covers(the_covers) if the_covers is not None else None
        logger.info(f"{op}: ending the synchronized dance" + (", closing the covers" if the_covers is not None else ""))

        def work() -> str | None:
            try:
                return mount._home_for_dance("after", self._sync_stage_running, alongside=closing)
            finally:  # the session is over whether the homing finished or was stopped/failed
                self._sync_dancing = False
                self._sync_dance_covers = None

        self._run_sync_stage("end", work)
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=Completion.IMMEDIATE)
    async def endpoint_stop_sync_dancing(self):
        """Stop a synchronized dance where it is: clear `SyncDancing` (the running stage hears it),
        stop the mount, close the covers if the dance opened them, and end the session. Control's
        `abort_sync_dancing` lands here; a dance taken to its end uses `sync_dancing_end` instead."""
        op = function_name()
        logger.info(f"{op}: stopping the synchronized dance ...")
        was_dancing = self._sync_dancing
        covers = self._sync_dance_covers
        self.end_activity(UnitActivities.SyncDancing)
        self._sync_dancing = False
        self._sync_dance_covers = None
        if was_dancing and self.mount is not None:
            self.mount.abort()
        if was_dancing and covers is not None:
            error = _move_covers(covers, "close")
            if error:
                logger.error(f"{op}: closing the covers: {error}")
                self.errors.append(f"{op}: closing the covers: {error}")
        return CanonicalResponse_Ok

    # async def set_sky_and_spec_pixel_values(self,
    #     sky_x: int, sky_y: int, spec_x: int, spec_y: int
    # ):

    #     cfg = Config().get_unit()
    #     assert self.fcu_version is not None
    #     roi_cfg = cfg.acquisition.rois[FcuVersion(self.fcu_version)]

    #     roi_cfg.sky_x = sky_x
    #     roi_cfg.sky_y = sky_y
    #     cfg.guiding.rois.fiber_x = spec_x
    #     cfg.guiding.rois.fiber_y = spec_y

    #     Config().set_unit(unit_name=cfg.name, unit_conf=cfg)

    #     return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, factory=True, autostartup=True)
    def _spiral_new_path_endpoint(self):
        """Build the `spiral_new_path` endpoint with the configured ROI as its defaults.

        The defaults have to be bound HERE rather than written into a method signature:
        a signature default is evaluated at import, long before `Config()` has loaded,
        which is why `get_imager_type` further up is commented out. Routes are registered
        after the Unit is constructed, so by this point the configuration is real, and
        binding the values into a closure's signature is what puts actual numbers in the
        OpenAPI schema -- the operator sees the unit's own fibre position pre-filled in
        Swagger instead of a placeholder.
        """
        roi = guiding_roi()
        configured_x = int(roi.fiber_x) if roi is not None and roi.fiber_x is not None else None
        configured_y = int(roi.fiber_y) if roi is not None and roi.fiber_y is not None else None

        def endpoint_spiral_new_path(
            x_step_arcsec: float,
            y_step_arcsec: float,
            exposure_seconds: float = 3.0,
            save_intermediate_exposures: bool = False,
            center_x: Annotated[int | None, Query(description="Default from configuration DB")] = configured_x,
            center_y: Annotated[int | None, Query(description="Default from configuration DB")] = configured_y,
            usable_fraction: Annotated[
                float, Query(description="Usable fraction of the frame, around (center_x, center_y) to avoid coma")
            ] = 0.66,
            frames: bool = True,
        ):
            """
            Opens a spiral search session and takes the **reference** frame.<br>
            Tracking is started; `spiral_end_path()` stops it again.<br>
            **NOTE**: an abandoned session closes itself after an hour with no step, without a
            measurement.

            Returns `folder` (on the unit) and `reference_image`. The session is reported in
            `status.latest.spiral`: its settings, steps taken, the folder on the share
            (`shared_products_path`, null while the share is demoted and frames stay on the
            unit), and, once closed, whether a shift was measured. A session the hour's
            timeout closed shows there as failed. The move is queued, so a frame appears on
            the share some time after it is taken.

            - **x_step_arcsec**, **y_step_arcsec**: the spiral's steps along RA and Dec, both as
              angles **on the sky**, so the cells are square at any declination. The RA step
              given to PWI4 is `x_step_arcsec / cos(dec)`, sized for the mount's declination
              now; both are in `status.latest.spiral`, and in the response of a session that
              takes frames. Refused within 5.7 deg of the pole, where that
              step exceeds ten times `x_step_arcsec`.
            - **exposure_seconds**: exposure for every frame in the session (binning is always 1)
            - **save_intermediate_exposures**: when false (default) only the reference and final
              frames are kept; every step is logged either way
            - **center_x**, **center_y**: centre of the area cross-correlated at the end. Both
              must be given to take effect. Falls back to the fibre position from
              `guiding.rois[fcu_v2]`, then to the centre of the frame.
            - **usable_fraction**: fraction of each sensor axis correlated, about that centre.
              The optics have pronounced coma, so the outer field smears the correlation
              peak, and the edges are the most vignetted. Always supplied (default 0.66), so
              it always wins -- `resolve_margins`' fallbacks to the `guiding.rois[fcu_v2]`
              margins and then to the built-in defaults are reachable only from internal
              callers. That is deliberate: the configured margins are **0** on mast00, which
              correlates the whole sensor and costs ~15 s per measurement (MAST_unit#137).

            Whichever source was used for each is reported back in the result.

            - **frames**: false opens a session that only moves the mount, for a caller that
              takes the frames itself with `expose` at each cell. It takes no reference, step
              or final frame and measures nothing; `exposure_seconds`, the centre and
              `usable_fraction` are unused, and `save_intermediate_exposures` must be false.
              `spiral_end_path` then leaves tracking as it was before `spiral_new_path`.

            Refused while an `expose` run is in flight, and while a flux-metering run drives
            PWI4's spiral.
            """
            return self.spiral.start(
                x_step_arcsec=x_step_arcsec,
                y_step_arcsec=y_step_arcsec,
                exposure_seconds=exposure_seconds,
                save_intermediate_exposures=save_intermediate_exposures,
                center_x=center_x,
                center_y=center_y,
                usable_fraction=usable_fraction,
                frames=frames,
            )

        return endpoint_spiral_new_path

    @endpoint(tier=Tier.OPERATION, autostartup=True)
    def endpoint_spiral_next_step(self):
        """
        Takes the next step in the currently defined spiral path.

        Returns where the mount now is, e.g.
        ```
        {
            "step#": 9,
            "cell": [2, 1],
            "ring": 2,
            "offset": "+20.0arcsec RA, +10.0arcsec Dec, on the sky (~86 px)",
            "revisit": "back at step#4",
            "image": "//mast-ns-control/mast-share/MAST/mast01/2026-10-19/Spirals/0003/step-0009.fits",
        }
        ```

        - **step#** counts presses and only ever increases, so it says how far into the
          session you are, not where you are
        - **cell** is PWI4's spiral grid position, in steps rather than arcsec. It is what
          identifies a POSITION: the same cell is the same patch of sky
        - **revisit** names the earlier step occupying this cell, if any -- which is how
          you confirm you are back at the position you judged brightest
        - **image** is where this step's frame lands on the share; null when the session
          does not save intermediate exposures. When the exposure failed, or the frame will
          not reach the share (the share is demoted), it is null and **image_error** says
          why; the session carries on. Always null in a session opened with `frames=false`.

        When PWI4 does not report a spiral offset, only `step#`, `image` and an `error` come back.
        Refused while an `expose` run is in flight: the step would move the mount under its frame.
        """
        return self.spiral.step(forward=True)

    @endpoint(tier=Tier.OPERATION, autostartup=True)
    def endpoint_spiral_previous_step(self):
        """
        Goes back one step in the currently defined spiral path.

        Returns the same description as `spiral_next_step`. Note the step counter keeps
        increasing when you go back -- it counts presses, not position.
        """
        return self.spiral.step(forward=False)

    @endpoint(tier=Tier.OPERATION, completion=UnitActivities.FluxMetering, autostartup=True)
    def endpoint_acquire_and_find_max_flux(
        self,
        seconds: Annotated[
            float,
            Query(
                gt=0,
                description=(
                    "Imager exposure, for the acquisition and for each spiral step. **The ThorCam "
                    "exposure follows this**, converted to microseconds, so that both frames "
                    "integrate over the same window. The CS165MU accepts 64 us to 26,843,418 us "
                    "(~26.8 s); the camera's own range is checked when it is configured, and a "
                    "value outside it fails the run rather than being silently clamped."
                ),
            ),
        ] = 5.0,
        ra_j2000_hours: Annotated[
            str | float | None,
            Query(
                pattern=RA_PATTERN,
                description=(
                    "### Right Ascension (J2000) in either:\n"
                    "- decimal hours (e.g., `12.5`) or\n"
                    "- sexagesimal format (e.g., `12:30:45.123`). \n"
                    "- Decimal range: `0 <= RA < 24`.\n"
                    "If not supplied, taken from telescope"
                ),
            ),
        ] = None,
        dec_j2000_degs: Annotated[
            str | float | None,
            Query(
                pattern=DEC_PATTERN,
                description=(
                    "### Declination (J2000) in either:\n"
                    "- decimal degrees (e.g., `-45.5`) or\n"
                    "- sexagesimal format (e.g., `-45:30:00.123`). \n"
                    "- Decimal range: `-90 <= DEC <= 90`.\n"
                    "If not supplied, taken from telescope"
                ),
            ),
        ] = None,
        gain: Annotated[
            int | None,
            Query(ge=asi.ControlDict[asi.Control.Gain].min_value, le=asi.ControlDict[asi.Control.Gain].max_value),
        ] = asi.ASI_294MM_DEFAULT_GAIN,
        number_of_frames: Annotated[
            int,
            Query(
                ge=1,
                description=(
                    "Imager+ThorCam pairs per spiral step. The step's flux is their **median**, "
                    "and the frame the correlation would use is the one paired with the sample "
                    "nearest it. Prefer an ODD number: the median is then a sample, so that pair "
                    "is chosen exactly rather than by proximity to an interpolated value. "
                    "Run time and stored frames both scale with this."
                ),
            ),
        ] = 3,
        skip_acquisition: Annotated[
            bool,
            Query(
                description=(
                    "**Engineering only.** Skip the acquisition and spiral from wherever the mount "
                    "is now, so the walk, the products and the correlation can be exercised in "
                    "daylight or a closed enclosure with no star to solve on. A run started this "
                    "way is **not a calibration** -- the star is not on the assumed fibre, so its "
                    "`dx, dy` measures nothing. It is recorded in `result.json`."
                )
            ),
        ] = False,
        x_step_arcsec: Annotated[float, Query(gt=0, description="Spiral step along RA, arcsec on the sky")] = 0.5,
        y_step_arcsec: Annotated[float, Query(gt=0, description="Spiral step along Dec, arcsec on the sky")] = 0.5,
        max_rings: Annotated[int, Query(ge=1, description="Ceiling on the search; what normally ends it")] = 6,
        patience_rings: Annotated[int, Query(ge=1, description="Complete rings without improvement before stopping")] = 1,
        max_radius_arcsec: Annotated[float, Query(gt=0, description="Runaway guard, arcsec on the sky")] = 10.0,
        flux_gain: Annotated[
            int,
            Query(
                ge=0,
                description=(
                    "ThorCam gain. The CS165MU accepts **0 to 480**; 0 is the floor and the "
                    "default, which also makes it the only lever against saturation that is "
                    "*not* available -- shortening `seconds` is."
                ),
            ),
        ] = 0,
        flux_black_level: Annotated[
            int,
            Query(
                ge=0,
                description=(
                    "ThorCam black-level pedestal, subtracted from every pixel when the flux is "
                    "summed. The CS165MU accepts **0 to 511**. A constant, so it shifts every "
                    "step's flux equally and cannot move the arg-max."
                ),
            ),
        ] = 3,
        usable_fraction: Annotated[
            float,
            Query(gt=0, le=1, description="Usable fraction of the frame around the fibre, avoiding coma"),
        ] = 0.66,
    ):
        """
        Acquires the target, then spirals to find the pointing at which most light reaches
        the **spectrograph fibre**, and measures how far that is from where acquisition put
        the star.<br>
        <br>
        The answer is `dx, dy` in detector pixels: the error in the configured fibre
        position, since acquisition aims the star at `fiber_x`, `fiber_y` by using it as the
        plate-solve reference pixel. `fiber_true = fiber_assumed + (dx, dy)`.<br>
        <br>
        At each spiral step the mount settles, an imager frame and a ThorCam frame are taken
        **in parallel**, and the fibre flux is recorded. The search stops when a complete
        ring adds no improvement — a ring, not a step, because a spiral circles the origin
        and flux rises and falls on every one of them.<br>
        <br>
        The ThorCam exposure follows `seconds`, so a long `seconds` averages over
        scintillation but is also the only lever against saturation, gain already being at
        its floor. **Saturation never stops a run**; the result's `argmax_saturated` says
        whether the answer is usable.<br>
        <br>
        Takes 20–40 minutes and writes several GB. Answers at once; watch
        `find_max_flux_status`, and `unit/abort` stops it. Nothing is written to the
        configuration database — `dx, dy` land in `result.json` only.
        """
        # Parsed here, before anything is spent: a bad coordinate must refuse the request
        # rather than fail inside a run that has already claimed the mount.
        try:
            ra_decimal, dec_decimal = parse_target(ra_j2000_hours, dec_j2000_degs)
        except ValueError as ex:
            return CanonicalResponse(errors=[f"{function_name()}: {ex}"])

        params = FluxMeteringParams(
            seconds=seconds,
            ra_j2000_hours=ra_decimal,
            dec_j2000_degs=dec_decimal,
            gain=gain,
            number_of_frames=number_of_frames,
            skip_acquisition=skip_acquisition,
            x_step_arcsec=x_step_arcsec,
            y_step_arcsec=y_step_arcsec,
            max_rings=max_rings,
            patience_rings=patience_rings,
            max_radius_arcsec=max_radius_arcsec,
            flux_gain=flux_gain,
            flux_black_level=flux_black_level,
            usable_fraction=usable_fraction,
        )

        # Refuse BEFORE touching the stage. `start()` checks this too, but it is called
        # after the move below, so without this a request that is going to be refused --
        # a run already in progress, the unit guiding, no acquirer -- would already have
        # commanded the folding mirror. Same reason `parse_target` is hoisted above:
        # nothing may be spent until the request is known to be servable.
        refusal = self.flux_metering.require_can_start()
        if refusal is not None:
            return CanonicalResponse(errors=[f"{function_name()}: {refusal}"])

        # The folding mirror is put in by `do_acquire_and_find_max_flux`, on the run's own
        # thread. It is a 21-22 second traverse, and this route is documented to answer at
        # once; waiting here would hold a FastAPI worker for the whole move and turn an
        # immediate route into a slow one for every caller. `find_max_flux_status` reports
        # `positioning` while it happens.
        outcome = self.flux_metering.start(params)
        if isinstance(outcome, str):
            return CanonicalResponse(errors=[f"{function_name()}: {outcome}"])
        # The run is dispatched and `UnitActivities.FluxMetering` -- this endpoint's
        # declared completion flag -- is already raised, so a caller answered Ok can watch
        # it immediately.
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=Completion.IMMEDIATE)
    def endpoint_find_max_flux_status(self):
        """
        Progress of the current (or last) `acquire_and_find_max_flux` run: phase, spiral
        index and cell, the best flux so far and where it was, frames taken, saturated
        frames, and how the run ended.<br>
        <br>
        Deliberately separate from `unit/status`: adding progress fields to the shared
        status model would put them in front of every `FullUnitStatus` consumer.
        """
        return self.flux_metering.status()

    @endpoint(tier=Tier.OPERATION, completion=UnitActivities.FocusingOnStar, autostartup=True)
    def endpoint_focus_on_star(
        self,
        zenith: Annotated[
            bool,
            Query(description="Search around the zenith. Set false to use `ra_j2000_hours`/`dec_j2000_degs`."),
        ] = True,
        ra_j2000_hours: Annotated[
            str | float | None,
            Query(
                pattern=RA_PATTERN,
                description=(
                    "### Right Ascension (J2000) in either:\n"
                    "- decimal hours (e.g., `12.5`) or\n"
                    "- sexagesimal format (e.g., `12:30:45.123`). \n"
                    "- Decimal range: `0 <= RA < 24`.\n"
                    "Only with `zenith=false`. If neither RA nor Dec is supplied, taken from telescope"
                ),
            ),
        ] = None,
        dec_j2000_degs: Annotated[
            str | float | None,
            Query(
                pattern=DEC_PATTERN,
                description=(
                    "### Declination (J2000) in either:\n"
                    "- decimal degrees (e.g., `-45.5`) or\n"
                    "- sexagesimal format (e.g., `-45:30:00.123`). \n"
                    "- Decimal range: `-90 <= DEC <= 90`.\n"
                    "Only with `zenith=false`. If neither RA nor Dec is supplied, taken from telescope"
                ),
            ),
        ] = None,
        fov_percent: Annotated[
            float | None,
            Query(
                gt=0,
                le=100,
                description=(
                    "Width and height of the measured box, as a **linear** percentage of the frame's, "
                    "centred on the fibre pixel (10 -> about 829 x 564 px). Default from the configuration."
                ),
            ),
        ] = None,
        star_magnitude: Annotated[
            float | None,
            Query(
                description=(
                    "Gaia **G** magnitude limit: the star chosen is the brightest one **no brighter** than "
                    "this. Default from the configuration."
                ),
            ),
        ] = None,
        steps: Annotated[
            int | None,
            Query(ge=3, description="Focus images in the sweep; must be odd. Default from the configuration."),
        ] = None,
        ticks_per_step: Annotated[
            int | None,
            Query(gt=0, description="Focuser ticks between images. Default from the configuration."),
        ] = None,
        # Internal: set by MAST_control's plan execution, so the unit labels the products
        # folder with a `plan_id` file and says where it is (plans/control_acquisition_design.md
        # 5.10, 6.5). Accepted, but kept out of the OpenAPI schema: not for an operator.
        plan_id: Annotated[str | None, Query(include_in_schema=False)] = None,
    ):
        """
        Refines focus on **one isolated star at the fibre pixel**, after `/calibrate/focuser`
        has brought the unit near focus.<br>
        <br>
        The routine **chooses the star**: from the GAIA DR3 catalog, near the sky position, the
        brightest star no brighter than `star_magnitude` with no brighter star within the
        configured isolation radius. It is acquired onto the fibre pixel the way acquisition's
        `spec` phase does it -- but the stage is not moved to SPEC and guiding does not start.
        A probe frame at the fixed exposure checks it: if the star saturates, a fainter limit is
        estimated from it and one replacement star is chosen and acquired. Then `steps` frames,
        `ticks_per_step` apart and centred on the current focuser position, measure **that star
        alone**: its half-flux diameter for the fit, its FWHM logged beside it.<br>
        <br>
        Solved: the focuser is left at best focus. Not solved: it is returned to where it was.
        Nothing is written to the configuration database. Answers at once; watch
        `focus_on_star_status`, and `unit/abort` stops it.
        """
        try:
            ra_decimal, dec_decimal = parse_target(ra_j2000_hours, dec_j2000_degs)
        except ValueError as ex:
            return CanonicalResponse(errors=[f"{function_name()}: {ex}"])

        cal = self.unit_conf.calibration if self.unit_conf is not None else None
        defaults = cal.settings.focus_on_star if cal is not None else FocusOnStarSettings()
        params = FocusOnStarParams(
            zenith=zenith,
            ra_j2000_hours=ra_decimal,
            dec_j2000_degs=dec_decimal,
            fov_percent=defaults.fov_percent if fov_percent is None else fov_percent,
            star_magnitude=defaults.star_magnitude if star_magnitude is None else star_magnitude,
            steps=defaults.steps if steps is None else steps,
            ticks_per_step=defaults.ticks_per_step if ticks_per_step is None else ticks_per_step,
        )
        outcome = self.focus_on_star.start(params)
        if isinstance(outcome, str):
            return CanonicalResponse(errors=[f"{function_name()}: {outcome}"])
        # Accepted: the unit works for the plan from here. The run folder exists once `start`
        # has answered; None for an imager with no files.
        outcome.plan_id = plan_id
        self.claim_plan(plan_id)
        announce_plan_products(plan_id, PlanStage.Autofocus, outcome.local_products_path)
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, completion=Completion.IMMEDIATE)
    def endpoint_focus_on_star_status(self):
        """
        Progress of the current (or last) `focus_on_star` run: phase, the star chosen, the
        measured box, the focuser positions, the V-curve analysis and how the run ended.
        """
        return self.focus_on_star.status()

    @endpoint(tier=Tier.OPERATION, completion=Completion.IMMEDIATE)
    def endpoint_flux_metering_runs(self):
        """
        Every flux-metering run on this machine's share, newest night first, with the
        `date` and `seq` that `spiral_correlate_steps` takes.<br>
        <br>
        This exists because OpenAPI cannot offer them as a drop-down. A drop-down comes
        from an `Enum` whose members are fixed when the module is imported, so it would be
        stale from the first run after the service started -- wrong exactly when it is
        being used -- and `seq` depends on `date` in a way OpenAPI cannot express at all.
        Served as data instead, which is also current.<br>
        <br>
        Runs with no `result.json` are listed with `complete: false` rather than hidden, so
        a caller sees them and is told why they are refused instead of wondering where
        they went.
        """
        return correlate.list_runs()

    @endpoint(tier=Tier.OPERATION, completion=Completion.IMMEDIATE)
    def endpoint_flux_metering_run_steps(
        self,
        date: Annotated[
            str,
            Query(
                pattern=correlate.DATE_PATTERN,
                description="Observing-night folder, `YYYY-MM-DD`, from `flux_metering_runs`.",
            ),
        ],
        seq: Annotated[
            str,
            Query(
                pattern=correlate.SEQ_PATTERN,
                description="Run sequence number, from `flux_metering_runs`.",
            ),
        ],
    ):
        """
        The steps of one run: index, cell, ring, commanded offset, flux, imager frame, and
        which one was the arg-max.<br>
        <br>
        The flux and the cell are the point. Choosing between bare step numbers is
        guesswork; seeing that step 7 was the arg-max at cell (0, 1) is not.
        """
        try:
            return correlate.list_run_steps(date, seq)
        except correlate.CorrelationError as e:
            return CanonicalResponse(errors=[str(e)])

    @endpoint(tier=Tier.OPERATION, completion=Completion.IMMEDIATE)
    def endpoint_spiral_correlate_steps(
        self,
        date: Annotated[
            str,
            Query(
                pattern=correlate.DATE_PATTERN,
                description="Observing-night folder, `YYYY-MM-DD`, from `flux_metering_runs`.",
            ),
        ],
        seq: Annotated[
            str,
            Query(
                pattern=correlate.SEQ_PATTERN,
                description="Run sequence number, from `flux_metering_runs`.",
            ),
        ],
        step_a: Annotated[int, Query(ge=0, description="The step to measure FROM.")],
        step_b: Annotated[int, Query(ge=0, description="The step to measure TO.")],
    ):
        """
        Cross-correlate the imager frames of two steps of one **finished** run, and write
        the answer beside that run's own products as
        `correlate-<step_a>-<step_b>.json`.<br>
        <br>
        A run correlates exactly one pair -- its reference frame against its arg-max --
        once, at the end. This is the only way to ask what lies between any other two
        steps, and the only way to ask it at all of a run already on the share, since the
        sky has moved.<br>
        <br>
        **Everything is taken from the run's own `result.json`**: the usable fraction, the
        fibre position, the plate scale and the declination. Nothing comes from the live
        configuration or from where the mount points now -- the declination the run used
        was read from the mount at the time, so an hour later it belongs to unrelated sky.
        There are deliberately no overrides: a re-correlation is faithful to the run it
        describes, or it is refused.<br>
        <br>
        **Refused**, with the reason, when the run has no `result.json`, records no
        terminal state, was aborted, when either step is not in the run or recorded no
        imager frame, or when a frame is missing from the folder.<br>
        <br>
        `commanded_offset_px` is the DIFFERENCE between the two steps' commanded offsets,
        and is what says whether the measurement means anything: it should equal `(dx, dy)`
        in magnitude and sign. It is `null` for runs written before the plate scale and
        declination were recorded -- those cannot be recomputed, and no check beats a
        quietly wrong one.
        """
        try:
            correlation = correlate.correlate_steps(date, seq, step_a, step_b)
            written = correlate.write_correlation(correlation)
        except correlate.CorrelationError as e:
            return CanonicalResponse(errors=[str(e)])
        except Exception as e:  # noqa: BLE001 -- a bad frame must not 500 the unit
            logger.exception(f"{function_name()}: correlation failed")
            return CanonicalResponse(errors=[f"could not correlate: {e}"])
        return {"written_to": written, **correlation.model_dump()}

    @endpoint(tier=Tier.OPERATION)
    def endpoint_spiral_end_path(self):
        """
        Ends the spiral session: takes the **final** frame, cross-correlates it against the
        reference, stops tracking, and returns the measured shift in pixels.

        **Be at the position you judged brightest when you call this.** The shift is
        measured from the reference frame to wherever the mount is standing now, and
        nothing here can check that you chose the right spot -- the correlation reports how
        far the sky moved, not whether it was the position you wanted.

        The same result is written as `result.json` beside the two frames.

        A session opened with `frames=false` takes no final frame and measures nothing: this
        closes it, writes `result.json` with its steps, and leaves tracking as it was before
        `spiral_new_path`. Refused while an `expose` run is in flight.
        """
        return self.spiral.end()

    @property
    def api_router(self) -> APIRouter:
        """
        Returns the FastApi router for the unit
        """

        router = APIRouter()

        base_path = Const.BASE_UNIT_PATH

        add_api_route(router, base_path + "/startup", endpoint=self.endpoint_startup, methods=["PUT"])
        add_api_route(router, base_path + "/shutdown", endpoint=self.endpoint_shutdown, methods=["PUT"])
        add_api_route(router, base_path + "/powerdown", endpoint=self.endpoint_powerdown, methods=["PUT"])
        # PUT-only, like every other state-changing route here. GET was accepted alongside
        # it while MAST_common's shared plan client migrated; that client now sends PUT
        # (models/plans.py), so the shim is gone (#48).
        #
        # The two halves must ship together, or common first. A unit carrying this change
        # answers 405 to a client still sending GET, and it does so on the fleet's abort
        # path -- the last verb that should fail quietly.
        add_api_route(router, base_path + "/abort", endpoint=self.endpoint_abort, methods=["PUT"])
        add_api_route(router, base_path + "/status", endpoint=self.endpoint_status)
        if self.autofocuser:
            add_api_route(
                router,
                base_path + "/start_autofocus",
                endpoint=self.autofocuser.start_autofocus,
                methods=["PUT"],
                autostarter=self._autostarted,
            )
            add_api_route(
                router,
                base_path + "/stop_autofocus",
                endpoint=self.autofocuser.endpoint_stop_autofocus,
                methods=["PUT"],
            )
        if self.acquirer:
            add_api_route(
                router,
                base_path + "/start_acquisition_and_guiding",
                endpoint=self.acquirer.endpoint_start_acquisition_and_guiding,
                methods=["PUT"],
                autostarter=self._autostarted,
            )
        if self.guider:
            add_api_route(
                router,
                base_path + "/start_guiding",
                endpoint=self.guider.endpoint_start_guiding,
                methods=["PUT"],
                autostarter=self._autostarted,
            )
            add_api_route(
                router,
                base_path + "/stop_acquisition_and_guiding",
                endpoint=self.guider.endpoint_stop_acquisition_and_guiding,
                methods=["PUT"],
            )
        add_api_route(router, base_path + "/expose", endpoint=self.expose, methods=["PUT"], autostarter=self._autostarted)
        add_api_route(
            router,
            base_path + "/test_stage_repeatability",
            endpoint=self.endpoint_test_stage_repeatability,
            methods=["PUT"],
            autostarter=self._autostarted,
        )
        add_api_route(
            router,
            base_path + "/start_dancing",
            endpoint=self.endpoint_start_dancing,
            methods=["PUT"],
        )
        add_api_route(
            router,
            base_path + "/stop_dancing",
            endpoint=self.endpoint_stop_dancing,
            methods=["PUT"],
        )
        add_api_route(
            router,
            base_path + "/sync_dancing_start",
            endpoint=self.endpoint_sync_dancing_start,
            methods=["PUT"],
        )
        add_api_route(
            router,
            base_path + "/sync_dancing_step",
            endpoint=self.endpoint_sync_dancing_step,
            methods=["PUT"],
        )
        add_api_route(
            router,
            base_path + "/sync_dancing_end",
            endpoint=self.endpoint_sync_dancing_end,
            methods=["PUT"],
        )
        add_api_route(
            router,
            base_path + "/stop_sync_dancing",
            endpoint=self.endpoint_stop_sync_dancing,
            methods=["PUT"],
        )
        # add_api_route(router,
        #     base_path + "/calculate_sky_pixel",
        #     #     endpoint=self.set_sky_and_spec_pixel_values,
        # , methods=["PUT"])

        add_api_route(
            router,
            base_path + "/spiral_new_path",
            endpoint=self._spiral_new_path_endpoint(),
            methods=["PUT"],
            autostarter=self._autostarted,
        )
        add_api_route(
            router,
            base_path + "/spiral_next_step",
            endpoint=self.endpoint_spiral_next_step,
            methods=["PUT"],
            autostarter=self._autostarted,
        )
        add_api_route(
            router,
            base_path + "/spiral_previous_step",
            endpoint=self.endpoint_spiral_previous_step,
            methods=["PUT"],
            autostarter=self._autostarted,
        )
        add_api_route(router, base_path + "/spiral_end_path", endpoint=self.endpoint_spiral_end_path, methods=["PUT"])

        add_api_route(
            router,
            base_path + "/acquire_and_find_max_flux",
            endpoint=self.endpoint_acquire_and_find_max_flux,
            methods=["PUT"],
            autostarter=self._autostarted,
        )
        add_api_route(
            router,
            base_path + "/find_max_flux_status",
            endpoint=self.endpoint_find_max_flux_status,
            methods=["GET"],
        )
        add_api_route(
            router,
            base_path + "/flux_metering_runs",
            endpoint=self.endpoint_flux_metering_runs,
            methods=["GET"],
        )
        add_api_route(
            router,
            base_path + "/flux_metering_run_steps",
            endpoint=self.endpoint_flux_metering_run_steps,
            methods=["GET"],
        )
        # PUT, not GET: it writes `correlate-<a>-<b>.json` into the run folder, and
        # invariant 5 puts every state-changing route behind PUT so a prefetch or a
        # Swagger "try it out" cannot fire one by accident.
        add_api_route(
            router,
            base_path + "/spiral_correlate_steps",
            endpoint=self.endpoint_spiral_correlate_steps,
            methods=["PUT"],
        )

        add_api_route(
            router,
            base_path + "/focus_on_star",
            endpoint=self.endpoint_focus_on_star,
            methods=["PUT"],
            autostarter=self._autostarted,
        )
        add_api_route(
            router,
            base_path + "/focus_on_star_status",
            endpoint=self.endpoint_focus_on_star_status,
            methods=["GET"],
        )

        return router


def serialize_ip_addresses(data: Any) -> Any:
    if isinstance(data, dict):
        return {key: serialize_ip_addresses(value) for key, value in data.items()}
    elif isinstance(data, list):
        return [serialize_ip_addresses(item) for item in data]
    elif isinstance(data, ipaddress.IPv4Address):
        return str(data)
    else:
        return data
