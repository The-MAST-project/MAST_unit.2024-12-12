import logging
import math
import os
import time
from threading import Thread
from typing import TYPE_CHECKING, Annotated

from fastapi import Query

from common.activities import FocuserActivities, UnitActivities
from common.canonical import CanonicalResponse, CanonicalResponse_Ok
from common.config import Config
from common.config.rois import SkyRoiConfig
from common.endpoints import Tier, endpoint
from common.filer import Filer, MoveGuardian
from common.mast_logging import get_logger
from common.models.statuses import ImagerRoi, ImagerSettings
from common.parsers import (
    DEC_PATTERN,
    RA_PATTERN,
    sexagesimal_degrees_to_decimal,
    sexagesimal_hours_to_decimal,
)
from common.paths import PathMaker
from common.rois import UnitRoi
from common.utils import boxed_log
from focus_analysis import (
    FocusAnalysisError,
    PS3AutofocusStatus,
    PS3FocusAnalysisResult,
    analyze_focus_files,
)
from plotting import plot_autofocus_analysis
from stage import StagePresetPosition
from vcurve_run import VCurveRun

if TYPE_CHECKING:
    from unit import Unit  # type: ignore[import-untyped]

logger = get_logger(__name__)

#: Cap on the pre-sweep wait for stage/mount/focuser to settle.  Generous -- the
#: focuser move that precedes it is a few thousand ticks at most -- so it only
#: fires when something is genuinely stuck, rather than hanging the run.
COMPONENTS_SETTLE_TIMEOUT_SECONDS = 180.0
filer = Filer(logger)


def _valid_samples(result: PS3FocusAnalysisResult) -> list[tuple[float, float]]:
    """``(position, diameter)`` of the samples ps3cli measured, by position."""
    return sorted(
        (s.focus_position, s.star_rms_diameter_pixels)
        for s in result.focus_samples or []
        if s.is_valid
        and s.focus_position is not None
        and s.star_rms_diameter_pixels is not None
        and math.isfinite(s.star_rms_diameter_pixels)
    )


def focus_solution_problem(result: PS3FocusAnalysisResult) -> str | None:
    """Why a ps3cli solution is not to be trusted, or ``None`` when it is.

    Trusted when the sweep brackets focus: the vertex lies inside the sampled range and
    the smallest star is not at either end of it (so it takes three valid samples). ``tolerance`` is not a test of the fit:
    it is the depth of focus, ``sqrt(0.05) * d0 / sqrt(a)``, which widens with the seeing
    (#237). A missing or NaN ``tolerance`` still marks a degenerate fit.
    """
    if result.tolerance is None:
        return "tolerance is None"
    if math.isnan(result.tolerance):
        return "tolerance is NaN"
    if result.best_focus_position is None:
        return "no best focus position"
    samples = _valid_samples(result)
    if not samples:
        return "no valid samples"
    lowest, highest = samples[0][0], samples[-1][0]
    if not lowest <= result.best_focus_position <= highest:
        return f"best focus {result.best_focus_position:.0f} is outside the sweep {lowest:.0f}..{highest:.0f}"
    smallest = min(range(len(samples)), key=lambda i: samples[i][1])
    if smallest in (0, len(samples) - 1):
        position, diameter = samples[smallest]
        return f"the smallest stars ({diameter:.2f} px at {position:.0f}) are at the sweep's edge"
    return None


class AutofocusResult:
    success: bool
    best_position: float | None
    tolerance: float | None
    time_stamp: str


# PS3FocusSample, PS3FocusAnalysisResult and PS3AutofocusStatus now live in
# focus_analysis.py (imported above) so the ps3cli step can be reused by the
# autofocus-solve validation harness without pulling in the unit/hardware deps.


class Autofocuser:
    def __init__(self, unit: "Unit"):  # type: ignore[name]
        self.unit = unit  # type: ignore[name]
        self.latest_result: PS3FocusAnalysisResult | None = None
        # Where the current run found the focuser, once it is known.
        self._entry_position: int | None = None

    @property
    def is_autofocusing(self) -> bool:
        """
        Returns the status of the ``autofocus`` routine
        """
        if not self.unit.connected:
            return False

        return self.unit.is_active(UnitActivities.Autofocusing) or (
            self.unit.is_active(UnitActivities.AutofocusingPWI4) and self.unit.required_pw.status().autofocus.is_running
        )

    @endpoint(tier=Tier.OPERATION, autostartup=True)
    def start_autofocus(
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
        exposure: float | None = 5,  # seconds
        start_position: (int | None) = None,  # when None, start from know-as-good position
        ticks_per_step: int | None = None,  # focuser ticks per step; None: autofocus.spacing
        number_of_images: int | None = None,  # None: autofocus.images
    ):
        """

        Parameters
        ----------
        ra_j2000_hours - if supplied start by sending the mount to these coordinates
        dec_j2000_degs - if supplied start by sending the mount to these coordinates
        exposure - exposure duration in seconds
        start_position - if supplied start by sending the focuser to this position, else to the known-as-good position
        ticks_per_step - by how many ticks to increase the focuser position between exposures
        number_of_images - how many exposures to take, MUST be odd
        binning - the binning to use, defaults to 1x1

        Returns
        -------

        """
        # One call, whatever the form -- see the note in acquirer.py: dispatching on
        # `":" in value` sent the space-separated form, which the pattern allowed, to
        # float() and raised an uncaught ValueError.
        if ra_j2000_hours:
            try:
                ra_j2000_hours = sexagesimal_hours_to_decimal(ra_j2000_hours)
            except ValueError as e:
                return CanonicalResponse(errors=[f"start_autofocus: bad ra_j2000_hours -- {e}"])

        if dec_j2000_degs:
            try:
                dec_j2000_degs = sexagesimal_degrees_to_decimal(dec_j2000_degs)
            except ValueError as e:
                return CanonicalResponse(errors=[f"start_autofocus: bad dec_j2000_degs -- {e}"])

        assert self.unit.unit_conf is not None
        if number_of_images is None:
            number_of_images = self.unit.unit_conf.autofocus.images
        if number_of_images and number_of_images % 2 != 1:
            return CanonicalResponse(errors=[f"bad {number_of_images=}, MUST be odd!"])

        if start_position is None:
            start_position = self.unit.required_focuser.position

        if ticks_per_step is None:
            ticks_per_step = self.unit.unit_conf.autofocus.spacing

        if exposure is None:
            exposure = self.unit.unit_conf.autofocus.exposure

        Thread(
            name="wis-autofocus",
            target=self.do_start_autofocus,
            args=[
                ra_j2000_hours,
                dec_j2000_degs,
                exposure,
                start_position,
                ticks_per_step,
                number_of_images,
            ],
        ).start()

    def do_start_autofocus(
        self,
        target_ra: float | None = None,  # center of ROI
        target_dec: float | None = None,  # center of ROI
        exposure: float = 5,  # seconds
        start_position: (int | None) = None,  # when None, start from the known-as-good position
        ticks_per_step: int = 50,  # focuser ticks per step
        number_of_images: int = 5,
    ):
        """
        Use PlaneWave's new method for autofocus:
        - Move the stage to 'Sky'
        - Move the mount to (target_ra, target_dec), if supplied, otherwise stay where you are
        - Move the focuser to 'start_position', if supplied, otherwise the known-as-good position
        - Set the ROI as for the acquisition ROI
        - Take the exposures while moving the focuser by 'ticks_per_step' between images
        - Send the images to PWI4, get the results
        - TODO: Learn from the results whether more runs will get a better result, if 'yes': do so

        Parameters
        ----------
        target_ra           - Ra for telescope move
        target_dec          - Dec for telescope move
        exposure            - In seconds
        start_position      - Focuser staring position
        ticks_per_step      - Focuser steps between exposures
        number_of_images    - How many images to take
        """
        op = "do_start_autofocus"
        self.unit.errors = []
        self.latest_result = None
        self._entry_position = None

        assert self.unit.unit_conf is not None

        self.unit.start_activity(UnitActivities.Autofocusing)
        try:
            self._run_autofocus(target_ra, target_dec, exposure, start_position, ticks_per_step, number_of_images)
        except Exception as ex:  # noqa: BLE001 -- the run's own thread: anything escaping reaches only stderr
            logger.exception(f"{op}: autofocus run failed")
            self.unit.errors.append(f"{op}: autofocus run failed: {ex!r}")
            self._abandon_run()
        finally:
            self.unit.end_activity(UnitActivities.AutofocusAnalysis)
            self.unit.end_activity(UnitActivities.Autofocusing)

    def _run_autofocus(  # noqa: C901
        self,
        target_ra: float | None,
        target_dec: float | None,
        exposure: float,
        start_position: int | None,
        ticks_per_step: int,
        number_of_images: int,
    ):
        op = "do_start_autofocus"
        assert self.unit.unit_conf is not None

        stage_response = self.unit.required_stage.move_to_preset(StagePresetPosition.Sky)
        if stage_response is not None and stage_response.failed:
            logger.error(
                f"{op}: stage move to '{StagePresetPosition.Sky.value}' refused: {stage_response.errors}; aborting autofocus"
            )
            self._abandon_run()
            return

        pw_status = self.unit.required_pw.status()
        if not pw_status.mount.is_tracking:  # type: ignore[union-attr]
            logger.info(f"{op}: starting mount tracking")
            self.unit.required_pw.mount_tracking_on()

        if target_ra is None or target_dec is None:
            logger.info(f"{op}: no target position was supplied, not moving the mount")
        else:
            logger.info(f"{op}: moving mount to {target_ra=}, {target_dec=} ...")
            self.unit.required_mount.goto_ra_dec_j2000(target_ra, target_dec)

        start_position = start_position or self.unit.unit_conf.focuser.known_as_good_position

        logger.debug(f"{op}: Waiting for components (stage, mount, focuser) to stop moving ...")
        # NOT `mount.is_moving`.  That is axis rms following-error (axis0>3.0",
        # axis1>1.0"), which mirrors PWI4's GUI tracking-quality colouring -- so
        # in wind it reads True while the mount sits ON target and this loop
        # never exits.  Measured on mast02 2026-07-21 while tracking on target
        # with is_slewing=False: axis0 rms 1.36-3.81", axis1 1.00-6.40", i.e.
        # True in 6 of 7 samples.  The question here is "is a move still under
        # way", and PWI4's is_slewing answers exactly that.  See CLAUDE.md.
        #
        # Bounded as well: at this point the focuser has been commanded and
        # Focuser.ontimer re-commands a stalled move forever, so an unbounded
        # wait here can hang the whole autofocus run with no way out.
        deadline = time.monotonic() + COMPONENTS_SETTLE_TIMEOUT_SECONDS
        while (
            self.unit.required_stage.is_moving
            or self.unit.required_mount.is_slewing
            or self.unit.required_focuser.is_active(FocuserActivities.Moving)
        ):
            if time.monotonic() >= deadline:
                logger.error(
                    f"{op}: components did not settle within "
                    f"{COMPONENTS_SETTLE_TIMEOUT_SECONDS:.0f}s "
                    f"(stage.is_moving={self.unit.stage.is_moving}, "
                    f"mount.is_slewing={self.unit.mount.is_slewing}, "
                    f"focuser={self.unit.focuser.position}->{self.unit.focuser.target}); "
                    f"aborting autofocus"
                )
                self._abandon_run()
                return
            if not self.unit.is_active(UnitActivities.Autofocusing):
                logger.info("activity 'Autofocusing' was stopped while settling")
                return
            time.sleep(0.5)
        logger.debug(f"{op}: Components (stage, mount, focuser) stopped moving ...")
        if not self.unit.is_active(UnitActivities.Autofocusing):
            logger.info("activity 'Autofocusing' was stopped")
            return

        # The stage settled, but "settled" is not "arrived". A stop short of the sky preset (#412)
        # means the mirror is off the sky path; focusing there measures the wrong optics.
        stage_move_error = self.unit.required_stage.move_error
        if stage_move_error is not None:
            logger.error(
                f"{op}: stage did not reach '{StagePresetPosition.Sky.value}': {stage_move_error}; aborting autofocus"
            )
            self._abandon_run()
            return

        # Where the run found the focuser. A run that does not solve puts it back here, so a
        # failure costs nothing and cannot seed the next run from a position no measurement
        # endorsed -- which is how one night walked the focuser 750 ticks off (#233).
        # Read after the settle above, so a focuser still moving on entry is not captured
        # mid-flight and restored to somewhere it was only passing through.
        self._entry_position = self.unit.required_focuser.position

        acquisition_conf = self.unit.unit_conf.acquisition
        roi_conf = acquisition_conf.rois[self.unit.fcu_version]
        assert isinstance(roi_conf, SkyRoiConfig)

        unit_roi = UnitRoi(
            roi_conf.sky_x,
            roi_conf.sky_y,
            roi_conf.width,
            roi_conf.height,
        )
        _binning = acquisition_conf.binning

        max_tries: int = self.unit.unit_conf.autofocus.max_tries
        max_tolerance: float = self.unit.unit_conf.autofocus.max_tolerance
        solved: bool = False

        for try_number in range(max_tries):
            # Every try re-derives its sweep from `start_position`. Computed once before the
            # loop, this made try N a continuation of try N-1 -- `focuser_position` was only
            # ever incremented -- so a try that began away from focus left the next one
            # further away still, sampling nothing but defocus by the third.
            focuser_position: int = int(start_position - ((number_of_images / 2) * ticks_per_step))
            logger.info(f"{op}: try #{try_number} centers on {start_position}, sweeping from {focuser_position}")
            self.unit.required_focuser.position = focuser_position
            while self.unit.required_focuser.is_active(FocuserActivities.Moving):
                time.sleep(0.5)
            if not self.unit.is_active(UnitActivities.Autofocusing):  # have we been stopped?
                logger.info(f"{op}: activity 'Autofocusing' was stopped")
                return

            autofocus_folder = PathMaker().make_autofocus_folder()
            plotter_moves_folder = False
            try:
                logger.info(f"{op}: starting autofocus try #{try_number} (of {max_tries}) in '{autofocus_folder}' ...")
                #
                # Acquire images
                #
                run = VCurveRun.starting(
                    self.unit,
                    exposure=exposure,
                    binning=_binning,
                    try_number=try_number + 1,
                    max_tries=max_tries,
                )
                files: list[str] = []
                stopped: bool = False
                # Opened and closed per try. Opened once for the whole run, the close at the end
                # of try 0 left every later try exposing against a series that had already been
                # ended, and re-ran the backend's end hook once per try. Inert today only because
                # `Imager.start_exposure_series` never calls the backend's *start* hook, so every
                # backend's end hook is a no-op (see #240); the phd2 one is written to resume
                # guiding there, and wiring the start hook up is what makes this bite.
                autofocus_exposure_series = self.unit.required_imager.start_exposure_series(purpose="autofocus")
                try:
                    for image_no in range(number_of_images):
                        autofocus_settings = ImagerSettings(
                            seconds=exposure,
                            binning=_binning,
                            roi=ImagerRoi.from_other(roi=unit_roi),
                            gain=acquisition_conf.gain,
                            image_path=os.path.join(autofocus_folder, f"FOCUS{int(focuser_position):05}.fits"),
                            save=True,
                        )

                        logger.info(
                            f"{op}: starting exposure #{image_no} of {number_of_images} "
                            f"at {focuser_position=} {autofocus_settings.roi=}..."
                        )
                        self.unit.required_imager.start_exposure(autofocus_settings)
                        logger.info(f"{op}: waiting for exposure #{image_no} of {number_of_images} ...")
                        self.unit.required_imager.wait_for_image_saved()
                        assert autofocus_settings.image_path
                        files.append(autofocus_settings.image_path)

                        if not self.unit.is_active(UnitActivities.Autofocusing):  # have we been stopped?
                            logger.info(f"{op}: activity 'Autofocusing' was stopped")
                            stopped = True
                            break

                        focuser_position += ticks_per_step
                        logger.info(f"{op}: moving focuser by {ticks_per_step} ticks (to {focuser_position}) ...")
                        self.unit.required_focuser.position = focuser_position
                        while self.unit.required_focuser.is_active(FocuserActivities.Moving):
                            time.sleep(0.5)
                        logger.info(f"{op}: focuser stopped moving")

                        if not self.unit.is_active(UnitActivities.Autofocusing):  # have we been stopped?
                            logger.info(f"{op}: activity 'Autofocusing' was stopped")
                            stopped = True
                            break
                finally:
                    # In a `finally` so a stop, or anything raised by the sweep, cannot leave the
                    # series open for the next consumer of the imager to collide with.
                    self.unit.required_imager.end_exposure_series(autofocus_exposure_series)

                if stopped:
                    return

                # The files are now in the autofocus_folder

                self.unit.start_activity(UnitActivities.AutofocusAnalysis)
                try:
                    status = analyze_focus_files(files, timeout=60)
                except FocusAnalysisError as ex:
                    self.log_and_store_error(f"{op}: {ex}")
                    self.unit.end_activity(UnitActivities.AutofocusAnalysis)
                    if ex.phase == "start":
                        self._abandon_run()
                        return
                    continue  # next try_number

                self.unit.end_activity(UnitActivities.AutofocusAnalysis)

                if not status or not status.analysis_result:
                    self.log_and_store_error(f"{op}: focus analyser stopped working but empty analysis_result")
                    with MoveGuardian().protect(autofocus_folder):
                        self.save_analysis(
                            autofocus_folder,
                            status=status,
                            errors=["focus analyser stopped working but empty analysis_result"],
                        )
                    continue  # next try_number

                if not status.analysis_result.has_solution:
                    self.log_and_store_error(f"{op}: focus analyser did not find a solution")
                    with MoveGuardian().protect(autofocus_folder):
                        self.save_analysis(
                            autofocus_folder, status=status, errors=["focus analyser did not find a solution"]
                        )
                    continue  # next try_number

                #
                # We have an analysis solution
                #
                self.latest_result = status.analysis_result

                logger.info(
                    f"{op}: analysis result: "
                    + f"{self.latest_result.best_focus_position=}, {self.latest_result.best_focus_star_diameter=}, "
                    + f"{self.latest_result.tolerance=}"
                )

                error = focus_solution_problem(self.latest_result)
                if error:
                    self.log_and_store_error(f"{op}: {error=}, ignoring analysis result")

                    self.save_analysis(autofocus_folder, status=status, errors=[error])
                    continue  # next try_number

                assert self.latest_result.tolerance is not None
                if self.latest_result.tolerance > max_tolerance:
                    warning = (
                        f"tolerance {self.latest_result.tolerance:.1f} is higher than {max_tolerance=}: "
                        "a wide depth of focus, not a poor fit; accepted"
                    )
                    logger.warning(f"{op}: {warning}")

                if self.latest_result.best_focus_position is not None:
                    self.save_analysis(autofocus_folder, status=status)

                    position: int = int(self.latest_result.best_focus_position)
                    logger.info(f"{op}: moving focuser to best focus position {position} ...")
                    self.unit.required_focuser.position = position

                    logger.info(f"{op}: waiting for focuser to stop moving ...")
                    while self.unit.required_focuser.is_active(FocuserActivities.Moving):
                        time.sleep(0.5)
                    logger.info(f"{op}: focuser stopped moving")

                    # `position` bound as a default: this sits inside the retry loop, and
                    # although update_unit calls the mutator synchronously, a closure over a
                    # loop variable is the kind of thing that stops being true later.
                    def _save_known_as_good_position(conf, position: int = position) -> None:
                        conf.focuser.known_as_good_position = position

                    try:
                        Config().update_unit(_save_known_as_good_position, unit_name=self.unit.hostname)
                        logger.info(
                            f"saved unit '{self.unit.hostname}' configuration for "
                            + f"focuser known-as-good-position {position}"
                        )
                    except Exception as e:  # noqa: BLE001 -- config write failure is reported to the caller, never fatal to an autofocus run
                        self.log_and_store_error(
                            f"could not save unit '{self.unit.hostname}' "
                            + f"configuration for focuser known-as-good-position (exception: {e})"
                        )

                pixel_scale: float = self.unit.unit_conf.imager.pixel_scale_at_bin1
                Thread(
                    name="autofocus-analysis-plotter",
                    target=plot_autofocus_analysis,
                    # ps3cli's metric is a star RMS diameter -- name it, so an HFD
                    # V-curve over the same sweep is tellable apart at a glance.
                    args=[self.latest_result, autofocus_folder, pixel_scale, "Star RMS diameter", run],
                ).start()
                plotter_moves_folder = True

                solved = True
                break  # the tries loop
            finally:
                # D: is a RAM disk: a folder never moved is lost on reboot (#272). A solve's is
                # moved by the plotter instead, once vcurve.png is written.
                if not plotter_moves_folder:
                    filer.move_ram_to_shared(autofocus_folder)

        # `try_number == max_tries - 1` was also true of a run that SOLVED on its last try,
        # and with max_tries=1 of every run that solved at all.
        if not solved:
            msg = f"{op}: could not achieve a trusted focus solution within {max_tries=}"
            self.log_and_store_error(msg)
            boxed_log(logger=logger, lines=[msg], level=logging.ERROR)
            self._abandon_run()
            return

        self.unit.required_mount.stop_tracking()

    def _abandon_run(self) -> None:
        """Leave the unit as a run that did not solve does: the focuser back where the run
        found it, if that is known yet, and tracking off. Not for an operator stop, which
        leaves both as they are."""
        if self._entry_position is not None:
            logger.info(f"do_start_autofocus: returning the focuser to {self._entry_position}, where the run found it")
            self.unit.required_focuser.position = self._entry_position
            while self.unit.required_focuser.is_active(FocuserActivities.Moving):
                time.sleep(0.5)
        self.unit.required_mount.stop_tracking()

    def save_analysis(self, folder: str, status: PS3AutofocusStatus | None = None, errors: list[str] | None = None):
        filename = os.path.join(folder, "status.json")
        if status is None:
            status = PS3AutofocusStatus(
                is_running=False,
                errors=errors,
            )
        else:
            if errors:
                if not status.errors:
                    status.errors = []
                status.errors.extend(errors)

        with open(filename, "w") as f:
            f.write(status.model_dump_json(indent=4))

    def start_pwi4_autofocus(self):
        """
        Starts the ``autofocus`` routine (implemented by _PlaneWave_)
        """
        # if not self.connected:
        #     logger.error('Cannot start PlaneWave autofocus - not-connected')
        #     return

        if self.unit.required_pw.status().autofocus.is_running:
            logger.info("pwi4 autofocus already running")
            return

        #
        # NOTE: The PWI4 autofocus method uses the autofocus parameters set via the PWI4 GUI
        #

        self.unit.required_pw.request("/autofocus/start")
        while not self.unit.required_pw.status().autofocus.is_running:  # wait for it to actually start
            logger.debug("waiting for PlaneWave autofocus to start")
            time.sleep(1)
        if self.unit.autofocus_try == 0:
            self.unit.start_activity(UnitActivities.AutofocusingPWI4)
        logger.debug("PlaneWave autofocus has started")
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION)
    def endpoint_stop_autofocus(self):
        return self.stop_autofocus()

    def stop_autofocus(self):
        """
        Stops the ``autofocus`` routine
        """
        # if not self.connected:
        #     logger.error('Cannot stop PlaneWave autofocus - not-connected')
        #     return

        if self.unit.is_active(UnitActivities.AutofocusingPWI4):
            if not self.unit.required_pw.status().autofocus.is_running:
                logger.info("Cannot stop PWI4 autofocus, it is not running")
                return
            self.unit.required_pw.request("/autofocus/stop")
            self.unit.end_activity(UnitActivities.AutofocusingPWI4)
            return CanonicalResponse_Ok

        elif self.unit.is_active(UnitActivities.Autofocusing):
            self.unit.end_activity(UnitActivities.Autofocusing)
            return CanonicalResponse_Ok

    def log_and_store_error(self, message: str):
        logger.error(message)
        self.unit.errors.append(message)
