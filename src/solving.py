import datetime
import json
import os.path
from pathlib import Path
from typing import TYPE_CHECKING, Any

import astropy.units as u
from astropy.coordinates import Angle

from acquisition import Acquisition, ApproachMode
from common.activities import UnitActivities
from common.asi import ASI_294MM_HEIGHT, ASI_294MM_WIDTH
from common.config import Config
from common.const import Const
from common.corrections import Correction, Corrections
from common.filer import Filer, MoveGuardian
from common.interfaces.guiding import GuiderTypes
from common.interfaces.solving import SolverId, SolverInterface, SolvingResult, SolvingTolerance
from common.mast_logging import get_logger
from common.models.statuses import ImagerSettings
from common.safety import safety_get_sensor
from common.utils import Coord, boxed_log, function_name, isoformat_zulu
from mount import SettleMode
from sky_offsets import plain_ra_tolerance_arcsec, target_offset_plain_arcsec, within_tolerance

logger = get_logger(__name__)
filer = Filer(logger)


class SolverError(Exception):
    """The solver could not be set up, or could not do something it needs to do."""


class Solver(SolverInterface):
    if TYPE_CHECKING:
        from unit import Unit

    _instance = None
    _initialized = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, unit: "Unit"):
        if self._initialized:
            return

        self.unit = unit
        self.latest_result: SolvingResult | None = None

        from solvers.astrometry_dot_net import AstrometryDotNet
        from solvers.mastrometry import MastrometryDotNet
        from solvers.planewave_cli import PlaneWaveCli
        from solvers.planewave_shm import PlaneWaveShm

        self._backend: SolverInterface | None = None

        unit_config = unit.unit_conf or Config().get_unit()
        assert unit_config is not None, f"{function_name()}: unit_config is None"

        solving_config = unit_config.solving
        assert solving_config is not None, f"{function_name()}: solving_config is None"

        if solving_config.method not in solving_config.valid_methods:
            raise SolverError(
                f"invalid solving method '{solving_config.method}', must be one of {solving_config.valid_methods}"
            )

        match solving_config.method:
            case "AstrometryDotNet":
                self._backend = AstrometryDotNet()
            case "MastrometryDotNet":
                self._backend = MastrometryDotNet()
            case "PlaneWaveCli":
                self._backend = PlaneWaveCli()
            case "PlanewaveShm":
                self._backend = PlaneWaveShm()

        if not self._backend:
            raise SolverError(f"could not figure out solving backend '{solving_config.method=}'")

        self._initialized = True

    def log_and_store_error(self, message: str):
        logger.error(message)
        self.unit.errors.append(message)

    def solve(self, imager_settings: ImagerSettings, target: Coord, phase: Const.SolvingPhase) -> SolvingResult | None:
        op = function_name()

        assert self._backend is not None, "solve: self._backend is None"

        if self.unit.is_active(UnitActivities.Solving):
            imager_settings.make_file_name()
            # The ZWO/mast stack solves in memory: expose without a FITS and hand the array to the solver,
            # keeping only the -stars.jpg (no frame FITS to save, ship or discard) -- the same array route
            # the guider's validation uses. The sky phase (if it ran) keeps the file route: its ROI centre
            # is the sky patch, not the fibre, so the whole-frame-at-fibre array route would not fit it.
            if (
                self.unit.unit_conf.guider.method == GuiderTypes.Mast.value
                and getattr(self._backend, "solves_in_memory", False)
                and phase != "sky"
            ):
                return self._solve_in_memory_exposure(imager_settings, target, phase)
            if self._backend.name == "mastrometry.net":
                assert imager_settings.image_path is not None, f"{op}: imager_settings.image_path is None"
                imager_settings.image_path = imager_settings.image_path.replace(
                    f"binning={imager_settings.binning}",
                    "binning=1x1",
                )

                if imager_settings.roi is not None:
                    imager_settings.image_path = imager_settings.image_path.replace(
                        f"binned_roi={imager_settings.roi.binned(imager_settings.binning)}",
                        f"binned_roi={ASI_294MM_WIDTH}x{ASI_294MM_HEIGHT}",
                    )

            #
            # Start exposure
            #
            assert self.unit.imager is not None

            #
            # Try to fetch wind-speed from safety system
            #
            wind_speed = safety_get_sensor(
                weather_station_name="davis",
                sensor_name="wind_speed",
                timeout=0.5,
                max_age=datetime.timedelta(minutes=1),
            )

            msg = f"{op}: starting {imager_settings.seconds=} acquisition exposure"
            if wind_speed is not None:
                msg += f" (wind_speed={wind_speed:.1f} km/h)"
            logger.info(msg)

            response = self.unit.imager.start_exposure(imager_settings)
            if response and response.failed:
                self.log_and_store_error(f"{op}: could not start acquisition exposure: {response=}")

                return SolvingResult(
                    succeeded=False,
                    errors=[f"could not start exposure ({[response.errors]})"],
                )

            self.unit.imager.wait_for_image_saved()

            # wait_for_image_saved also returns when the exposure produced nothing -- aborted
            # (unit/abort, a cancelled parent activity) or failed in the camera. The backend
            # would then open a path that was never written, and the FileNotFoundError escaped
            # to the caller: an abort mid-exposure ended focus_on_star as "failed" (mast00,
            # 2026-10-18). A failed result lets solve_and_correct see the cancellation on its
            # next try instead. Only for a frame meant for disk: planewave_shm reads memory.
            if imager_settings.save and imager_settings.image_path and not os.path.exists(imager_settings.image_path):
                if not self.unit.is_active(UnitActivities.Solving):
                    why = "the exposure was aborted"
                else:
                    why = "the exposure produced no image"
                logger.warning(f"{op}: {why}, not solving: '{imager_settings.image_path}' does not exist")
                return SolvingResult(succeeded=False, errors=[why])

            if getattr(self._backend, "selects_sources", False):
                shadow = self._shadow_for(imager_settings.image_path, phase)
                selecting: Any = self._backend  # MastrometryDotNet: SolverInterface.solve has no `shadow`/`input_binning`
                # The frame was captured at `imager_settings.binning` (2 for the ZWO/mast stack, where the
                # acquisition images full-frame binned 2 so its solve lands on the guider's grid). Tell the
                # solver, or it downsamples the already-binned frame a second time and the scale no longer fits.
                return selecting.solve(
                    unit=self.unit,
                    settings=imager_settings,
                    target=target,
                    phase=phase,
                    shadow=shadow,
                    input_binning=imager_settings.binning,
                    # On the mast stack the acquisition solves often and only the star map is wanted; keep
                    # just the -stars.jpg (not the tens-of-MB solved FITS). Other stacks keep everything.
                    star_map_only=(self.unit.unit_conf.guider.method == GuiderTypes.Mast.value),
                )
            return self._backend.solve(unit=self.unit, settings=imager_settings, target=target, phase=phase)

    def _solve_in_memory_exposure(self, imager_settings, target: Coord, phase: Const.SolvingPhase):
        """The ZWO/mast acquisition solve, in memory: expose **without** a FITS and hand the array to the
        array route (as the guider's validation does), so only the -stars.jpg is kept. `make_file_name` has
        already run, so its path gives the folder the jpg lands in and the descriptive stem it is named by;
        the frame itself is never written."""
        op = function_name()
        imager_settings.save = False
        assert self.unit.imager is not None
        response = self.unit.imager.start_exposure(imager_settings)
        if response and response.failed:
            self.log_and_store_error(f"{op}: could not start acquisition exposure: {response=}")
            return SolvingResult(succeeded=False, errors=[f"could not start exposure ({[response.errors]})"])
        self.unit.imager.wait_for_image_ready()
        frame = self.unit.imager.image_array
        if frame is None:  # aborted, or the camera produced nothing -- as the file route treats a missing file
            why = "the exposure was aborted" if not self.unit.is_active(UnitActivities.Solving) else "no image"
            logger.warning(f"{op}: {why}, not solving")
            return SolvingResult(succeeded=False, errors=[why])
        return self.solve_in_memory(
            frame,
            target,
            phase,
            input_binning=imager_settings.binning,
            fibre_xy=self._fibre_xy(),
            artifacts_dir=Path(imager_settings.image_path).parent,
            input_name=Path(imager_settings.image_path).stem,
        )

    def _fibre_xy(self) -> tuple[int, int]:
        """The fibre pixel (full-frame, unbinned) from the guiding ROI config -- CRPIX for the whole-frame
        in-memory solve, so the solved RA/Dec is the sky at the fibre (as the file route's ROI centre is)."""
        cfg = self.unit.unit_conf.guiding.rois[self.unit.fcu_version]
        return (int(cfg.fiber_x), int(cfg.fiber_y))

    def solve_in_memory(
        self,
        image_array,
        target: Coord,
        phase: Const.SolvingPhase,
        *,
        input_binning: int,
        fibre_xy: tuple[int, int] | None = None,
        shadow: Any = None,
        source_selection: Any = None,
        image_header: Any = None,
        artifacts_dir: Any = None,
        input_name: str | None = None,
        cpu_limit_seconds: int = 30,
    ) -> SolvingResult | None:
        """Solve a frame already in memory (design §3.1 array route), taking **no exposure** -- the caller
        (the in-house guider) already holds the frame. Only a backend that advertises `solves_in_memory`
        can: the PHD2-era backends read a file. The caller passes the frame's `input_binning` (the ZWO
        stack is 2) and the cached `shadow`; `keep_artifacts` is off (the guide log records the result).
        Sets and returns `latest_result`."""
        op = function_name()
        assert self._backend is not None, f"{op}: self._backend is None"
        if not getattr(self._backend, "solves_in_memory", False):
            raise SolverError(f"{op}: backend '{self._backend.name}' cannot solve an in-memory frame")
        backend: Any = self._backend  # the SolverInterface.solve signature has none of these keywords
        result = backend.solve(
            unit=self.unit,
            phase=phase,
            target=target,
            image_array=image_array,
            image_header=image_header,
            input_binning=input_binning,
            fibre_xy=fibre_xy,
            shadow=shadow,
            source_selection=source_selection,
            artifacts_dir=artifacts_dir,
            input_name=input_name,
            cpu_limit_seconds=cpu_limit_seconds,
            keep_artifacts=False,
            star_map_only=True,  # validation runs once a minute -- keep only the -stars.jpg, shipped
        )
        self.latest_result = result
        return result

    def _shadow_for(self, image_path: str | None, phase: str):
        """The current acquisition's cached shadow model of this full frame, or None -- no acquisition, the
        source selection is `original` (which needs no shadow), or detection failed. Never raises."""
        try:
            unit_conf = self.unit.unit_conf if self.unit.unit_conf else Config().get_unit()
            selection = getattr(getattr(unit_conf, "solving", None), "source_selection", None)
            if selection is None or selection.mode == "original":
                return None
            acquirer = getattr(self.unit, "acquirer", None)
            acquisition = getattr(acquirer, "latest_acquisition", None) if acquirer is not None else None
            if acquisition is None or image_path is None:
                return None
            return acquisition.shadow_for(image_path, phase)
        except Exception as e:  # noqa: BLE001 -- the solver detects it itself
            logger.warning(f"no cached shadow ({e!r})")
            return None

    def solve_and_correct(  # noqa: C901
        self,
        target: Coord,
        approach_mode: ApproachMode,
        solver_id: SolverId,
        make_corrections: bool,
        imager_settings: ImagerSettings,
        solving_tolerance: SolvingTolerance,
        phase: str,
        parent_activity: UnitActivities | None = None,
        max_tries: int = 3,
    ) -> bool:
        """
        Tries for max_tries times to:
        - Take an exposure using imager_settings
        - Plate solve the image
        - If the solved coordinates are NOT within the solving_tolerance from the target, correct the mount


        :param target: (ra, dec) tuple
        :param approach_mode:
        :param make_corrections:
        :param solver_id:
        :param imager_settings: Imager settings for the exposure
        :param solving_tolerance: How close do we need to be to stop trying
        :param parent_activity: If the parent_activity (e.g. UnitActivities.Acquiring, UnitActivities.Guiding)
               is stopped, this function stops as well
        :param max_tries: How many times to try to get withing the solving_tolerance
        :param phase: One of ['sky', 'spec', 'guiding'], or, on FCU v2, 'spec-mirror-out' / 'spec-mirror-in'.
               The name picks the folder and the corrections record; any phase but 'sky' solves as 'spec'.

        :rtype: bool
        :return: True if succeeded to achieve tolerances within max_tries, False otherwise

        """
        self.unit.start_activity(UnitActivities.Solving)
        try:
            return self._solve_and_correct(
                target=target,
                approach_mode=approach_mode,
                solver_id=solver_id,
                make_corrections=make_corrections,
                imager_settings=imager_settings,
                solving_tolerance=solving_tolerance,
                phase=phase,
                parent_activity=parent_activity,
                max_tries=max_tries,
            )
        finally:
            # Every exit, not only the two that used to end it: a cancellation by the
            # PARENT activity (an aborted or failed acquisition) returned with Solving
            # still raised, and so did every raise below. The unit then reported solving
            # while nothing was, and a waiter on Solving never returned. Correcting is
            # cleared too, for a raise from inside a correction.
            self.unit.end_activity(UnitActivities.Correcting)
            self.unit.end_activity(UnitActivities.Solving)

    def _solve_and_correct(  # noqa: C901
        self,
        target: Coord,
        approach_mode: ApproachMode,
        solver_id: SolverId,
        make_corrections: bool,
        imager_settings: ImagerSettings,
        solving_tolerance: SolvingTolerance,
        phase: str,
        parent_activity: UnitActivities | None,
        max_tries: int,
    ) -> bool:
        """The body of `solve_and_correct`, which raises and ends `Solving` around it."""
        op = function_name()
        if phase:
            op += f":{phase=}:{approach_mode=}"

        def was_cancelled() -> bool:
            return not self.unit.is_active(UnitActivities.Solving) or (
                parent_activity is not None and not self.unit.is_active(parent_activity)
            )

        if self.unit.acquirer is not None and not self.unit.acquirer.latest_acquisition:
            # when not part of an acquisition sequence
            if target is None:
                mount_status = self.unit.required_mount.status()
                target = Coord(
                    ra=Angle(mount_status.ra_j2000_hours, unit="hourangle"),
                    dec=Angle(mount_status.dec_j2000_degs, unit="deg"),
                )

            # Hours and degrees, as both of the acquirer's call sites pass them. This
            # branch used to pass arcseconds, and an `AcquisitionConfig` as `conf=`, which
            # the constructor stopped accepting (MAST_unit#195) -- a TypeError on the
            # first solve that ever took it.
            self.unit.acquirer.latest_acquisition = Acquisition(
                unit=self.unit,
                approach_mode=approach_mode,
                solver_id=solver_id,
                make_corrections=make_corrections,
                target_ra=float(target.ra.hour),  # type: ignore
                target_dec=float(target.dec.deg),  # type: ignore
                exposure=imager_settings.seconds,
            )

            self.unit.acquirer.latest_acquisition.corrections = {}

        target_dec_degs = float(target.dec.deg)  # type: ignore
        ra_tolerance_arcsec = plain_ra_tolerance_arcsec(solving_tolerance.ra.arcsecond, target_dec_degs)  # type: ignore

        if self.unit.acquirer is not None and self.unit.acquirer.latest_acquisition is not None:
            if phase not in self.unit.acquirer.latest_acquisition.corrections:
                # in case there were no corrections yet for this phase
                self.unit.acquirer.latest_acquisition.corrections[phase] = Corrections(
                    phase=phase,
                    target_ra=target.ra.hour,  # type: ignore
                    target_dec=target.dec.deg,  # type: ignore
                    tolerance_ra=ra_tolerance_arcsec,
                    tolerance_dec=solving_tolerance.dec.arcsecond,  # type: ignore
                )
            latest_corrections = self.unit.acquirer.latest_acquisition.corrections[phase]

        for try_number in range(max_tries):
            if was_cancelled():
                return False

            op = (
                f"{function_name()}:{phase.upper()}:[{try_number}_of_{max_tries}]"
                if phase != "guiding"
                else f"{function_name()}:{phase.upper()}"
            )
            boxed_log(lines=["Plate solving", f"{phase.upper()} [{try_number}_of_{max_tries}]"], center=True, logger=logger)

            # run the plate solver
            try:
                result = self.solve(
                    imager_settings=imager_settings, target=target, phase="sky" if phase == "sky" else "spec"
                )
            except TimeoutError:
                self.log_and_store_error("plate solving timed out, continuing ...")
                continue

            self.latest_result = result
            # Before anything is written: an abort during this try's exposure released the
            # acquisition folder, and the debug JSON below would recreate it just to hold junk.
            if was_cancelled():
                return False
            if result is None:
                self.log_and_store_error(f"{op}: plate_solve returned None")
                continue

            if imager_settings.image_path is None:
                raise SolverError(f"{op}: imager_settings.image_path is None, cannot save the image")

            # save the solver result for debugging -- beside the frame FITS. Skipped when nothing was
            # saved to disk (the ZWO/mast in-memory route, which keeps only the -stars.jpg).
            if imager_settings.save:
                result_file_name = imager_settings.image_path.replace(".fits", "-solver_result.json")
                os.makedirs(os.path.dirname(result_file_name), exist_ok=True)
                with MoveGuardian().protect(result_file_name):
                    with open(result_file_name, "w") as fp:
                        fp.write(json.dumps(result.to_dict(), indent=2))
                    filer.move_ram_to_shared(result_file_name)

            #
            # From "PlateSolve3 server documentation"
            #
            # state: Indicates the state of the solver as one of the following values:
            # 	ready: Solver has not yet attempted a solve since starting, but is ready to accept a request
            # 	loading: Solver is loading the image
            # 	extracting: Solver is locating stars within the image
            # 	matching: Solver is attempting to match detected stars to the star catalog
            # 	found_match: Solver successfully performed a match and is finished processing
            # 	no_match: Solver failed to find a match and is finished processing
            # 	error: An error occurred and processing was stopped
            #
            # error_message: If "state" == "error", this contains a string describing the error. Otherwise, this is null
            #
            # last_log_message: A string containing a report of the most recently-performed step in the solver
            #

            if not result.succeeded:
                msg = None
                if result.errors:
                    msg = f"errors: '{result.errors}'"
                boxed_log(logger, f"{op}: plate solver failed, {msg=}")
                self.unit.errors.append(f"{op}: plate solver failed, {msg=}")
                if imager_settings.save:  # no frame FITS on the in-memory route -- nothing to move
                    filer.move_ram_to_shared(imager_settings.image_path)
                continue  # next try

            else:
                boxed_log(
                    logger,
                    f"phase: {phase.upper()}, plate solver found a match, YEY, YEPEEE, HURRAY !!!",
                )

                # A solved frame leaves the ram disk exactly like a failed one. Only the
                # failure branch used to do this, so every SUCCESSFUL solve stranded its
                # FITS -- the largest artifact of the acquisition -- and nothing else ever
                # moved or reclaimed it. Whether that showed up depended on the solver
                # backend: astrometry_dot_net and planewave_cli move the input frame
                # themselves, mastrometry does not, and on 2026-08-04 mastrometry was the
                # configured one, so the ram disk filled over the night.
                if imager_settings.save:  # no frame FITS on the in-memory route -- nothing to move
                    filer.move_ram_to_shared(imager_settings.image_path)

                assert result.solution is not None, f"{op}: result.solution is None"
                delta_ra_arcsec, delta_dec_arcsec = target_offset_plain_arcsec(
                    target,
                    result.solution.ra_hours,
                    Angle(result.solution.dec_rads * u.radian).deg,  # type: ignore
                )

                abs_delta_ra_arcsec = abs(delta_ra_arcsec)
                abs_delta_dec_arcsec = abs(delta_dec_arcsec)

                coord_solved = Coord(
                    ra=Angle(result.solution.ra_rads * u.radian),  # type: ignore
                    dec=Angle(result.solution.dec_rads * u.radian),  # type: ignore
                )
                coord_delta = Coord(
                    ra=Angle(delta_ra_arcsec * u.arcsecond),  # type: ignore
                    dec=Angle(delta_dec_arcsec * u.arcsecond),  # type: ignore
                )
                logger.info(
                    f"{op}: target: {target}, solved: {coord_solved}, delta: {coord_delta}, "
                    + f"tolerance (plain RA, Dec): ({ra_tolerance_arcsec:.3f}, {solving_tolerance.dec.arcsecond:.3f}) arcsec"  # type: ignore
                )

                # The various solvers will update the FITS file with their findings

                if within_tolerance(delta_ra_arcsec, delta_dec_arcsec, solving_tolerance, target_dec_degs):
                    #
                    # Within tolerance, no correction is needed
                    #
                    boxed_log(
                        logger,
                        [
                            f"{op}: WITHIN TOLERANCES",
                            f"deltas: ({delta_ra_arcsec:.9f}, {delta_dec_arcsec:.9f}) ",
                            f"tolerance (plain RA, Dec): ({ra_tolerance_arcsec:.9f}, {solving_tolerance.dec.arcsecond:.9f})",  # type: ignore
                        ],
                        center=True,
                    )

                    latest_corrections.last_delta = Correction(
                        time=isoformat_zulu(datetime.datetime.now(datetime.UTC)),
                        ra_delta=delta_ra_arcsec,  # type: ignore
                        dec_delta=delta_dec_arcsec,  # type: ignore
                    )

                    return True

                else:
                    #
                    # Outside of tolerance, need to correct
                    #
                    assert self.unit.pw is not None and self.unit.mount is not None

                    latest_corrections.sequence.append(
                        Correction(
                            time=isoformat_zulu(datetime.datetime.now(datetime.UTC)),
                            ra_delta=delta_ra_arcsec,  # type: ignore
                            dec_delta=delta_dec_arcsec,  # type: ignore
                        )
                    )

                    if phase == "guiding" and not make_corrections:
                        boxed_log(
                            logger,
                            [
                                f"{phase=} and {make_corrections=} -> NOT OFFSETTING BY",
                                f" ({delta_ra_arcsec:.9f}, {delta_dec_arcsec:.9f}) arcsec",
                            ],
                            center=True,
                        )
                    else:
                        boxed_log(
                            logger,
                            f"phase: {phase.upper()}: OFFSETTING BY ({delta_ra_arcsec:.9f}, {delta_dec_arcsec:.9f}) arcsec",
                        )

                        self.unit.start_activity(UnitActivities.Correcting)

                        # Offsets and the rate thresholds below are plain RA (see sky_offsets).
                        match approach_mode:
                            case ApproachMode.DISCRETE_STEP:
                                logger.info(
                                    f"{op}: offsetting mount with mount_offset(ra_add_arcsec={delta_ra_arcsec}, "
                                    + f"dec_add_arcsec={delta_dec_arcsec})"
                                )
                                self.unit.pw.mount_offset(
                                    ra_add_arcsec=delta_ra_arcsec,
                                    dec_add_arcsec=delta_dec_arcsec,
                                )

                                # Discrete step: wait for the servo following-
                                # distance to spike then settle (is_moving can't
                                # see a small offset).
                                self.unit.mount.wait_until_settled(SettleMode.OFFSET_STEP)

                            case ApproachMode.GRADUAL_BY_RATE:
                                if abs_delta_ra_arcsec > 10:
                                    # ra_rate_arcsec_per_sec = abs_delta_ra_arcsec * 0.1
                                    ra_rate_arcsec_per_sec = abs_delta_ra_arcsec * 0.2
                                elif abs_delta_ra_arcsec > 1:
                                    # ra_rate_arcsec_per_sec = 1
                                    ra_rate_arcsec_per_sec = 2
                                else:
                                    # ra_rate_arcsec_per_sec = 0.1
                                    ra_rate_arcsec_per_sec = 0.2

                                if abs_delta_dec_arcsec > 10:
                                    # dec_rate_arcsec_per_sec = abs_delta_dec_arcsec * 0.1
                                    dec_rate_arcsec_per_sec = abs_delta_dec_arcsec * 0.2
                                elif abs_delta_dec_arcsec > 1:
                                    # dec_rate_arcsec_per_sec = 1
                                    dec_rate_arcsec_per_sec = 2
                                else:
                                    # dec_rate_arcsec_per_sec = 0.1
                                    dec_rate_arcsec_per_sec = 0.2

                                logger.info(
                                    f"{op}: offsetting mount with mount_offset("
                                    + f"ra_add_gradual_offset_arcsec={delta_ra_arcsec}, "
                                    + f"ra_gradual_offset_rate={ra_rate_arcsec_per_sec}, "
                                    + f"dec_add_gradual_offset_arcsec={delta_dec_arcsec}, "
                                    + f"dec_gradual_offset_rate={dec_rate_arcsec_per_sec})"
                                )
                                self.unit.pw.mount_offset(
                                    ra_add_gradual_offset_arcsec=delta_ra_arcsec,
                                    ra_gradual_offset_rate=ra_rate_arcsec_per_sec,
                                    dec_add_gradual_offset_arcsec=delta_dec_arcsec,
                                    dec_gradual_offset_rate=dec_rate_arcsec_per_sec,
                                )

                                # Gradual ramp: wait for the commanded ra/dec
                                # channels' gradual_offset_progress to reach 1.0
                                # (guards the start-of-ramp race; is_moving can't
                                # see a ramp the servo follows).
                                self.unit.mount.wait_until_settled(SettleMode.OFFSET_GRADUAL, channels=("ra", "dec"))

                            case ApproachMode.GRADUAL_BY_TIME:
                                if abs_delta_ra_arcsec > 100:
                                    ra_offsetting_seconds = 5
                                elif abs_delta_ra_arcsec > 10:
                                    ra_offsetting_seconds = 3
                                else:
                                    ra_offsetting_seconds = 2

                                if abs_delta_dec_arcsec > 100:
                                    dec_offsetting_seconds = 5
                                elif abs_delta_dec_arcsec > 10:
                                    dec_offsetting_seconds = 3
                                else:
                                    dec_offsetting_seconds = 2

                                logger.info(
                                    f"{op}: offsetting mount with mount_offset("
                                    + f"ra_add_gradual_offset_arcsec={delta_ra_arcsec}, "
                                    + f"ra_gradual_offset_seconds={ra_offsetting_seconds}, "
                                    + f"dec_add_gradual_offset_arcsec={delta_dec_arcsec}, "
                                    + f"dec_gradual_offset_seconds={dec_offsetting_seconds})"
                                )
                                self.unit.pw.mount_offset(
                                    ra_reset=0,
                                    dec_reset=0,
                                    ra_add_gradual_offset_arcsec=delta_ra_arcsec,
                                    ra_gradual_offset_seconds=ra_offsetting_seconds,
                                    dec_add_gradual_offset_arcsec=delta_dec_arcsec,
                                    dec_gradual_offset_seconds=dec_offsetting_seconds,
                                )

                                # Gradual ramp: wait for the commanded ra/dec
                                # channels' gradual_offset_progress to reach 1.0
                                # (guards the start-of-ramp race; is_moving can't
                                # see a ramp the servo follows).
                                self.unit.mount.wait_until_settled(SettleMode.OFFSET_GRADUAL, channels=("ra", "dec"))

                            case ApproachMode.STEP_WITH_TRACKING_RATE:
                                if abs_delta_ra_arcsec > 100:
                                    ra_rate_arcsec_per_sec = abs_delta_ra_arcsec * 0.2
                                elif abs_delta_ra_arcsec > 10:
                                    ra_rate_arcsec_per_sec = abs_delta_ra_arcsec * 0.5
                                else:
                                    ra_rate_arcsec_per_sec = 1

                                if abs_delta_dec_arcsec > 100:
                                    dec_rate_arcsec_per_sec = abs_delta_dec_arcsec * 0.2
                                elif abs_delta_dec_arcsec > 10:
                                    dec_rate_arcsec_per_sec = abs_delta_dec_arcsec * 0.5
                                else:
                                    dec_rate_arcsec_per_sec = 1

                                logger.info(
                                    f"{op}: offsetting mount with mount_offset("
                                    + f"ra_add_arcsec={delta_ra_arcsec}, "
                                    + f"ra_set_rate_arcsec_per_sec={ra_rate_arcsec_per_sec}, "
                                    + f"dec_add_arcsec={delta_dec_arcsec}, "
                                    + f"dec_set_rate_arcsec_per_sec={dec_rate_arcsec_per_sec})"
                                )
                                self.unit.pw.mount_offset(
                                    ra_add_arcsec=delta_ra_arcsec,
                                    dec_add_arcsec=delta_dec_arcsec,
                                    ra_set_rate_arcsec_per_sec=ra_rate_arcsec_per_sec,
                                    dec_set_rate_arcsec_per_sec=dec_rate_arcsec_per_sec,
                                )

                                # Discrete jump + continuous rate: wait for the
                                # discrete step to land; the ongoing set_rate is
                                # servo-followed (small dist) and persists by
                                # design, so it reads as settled.
                                self.unit.mount.wait_until_settled(SettleMode.OFFSET_STEP)

                            case _:
                                logger.error(f"{op}: unknown approach_mode {approach_mode!r}; no offset applied")

                        self.unit.end_activity(UnitActivities.Correcting)
                        # logger.info(f"{op}: corrected by {delta_ra_arcsec=:.6f}, {delta_dec_arcsec=:.6f}")

        #
        # By now the tries have been exhausted, and we're still not within tolerance
        #

        if phase != "guiding":
            logger.info(f"{function_name()}: could not reach tolerances within {max_tries=}")
        return False

    @property
    def name(self) -> str:
        assert self._backend is not None, "name: self._backend is None"
        return self._backend.name
