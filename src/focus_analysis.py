"""
The pure ps3cli focus-analysis step, lifted out of
``Autofocuser.do_start_autofocus`` so it has no unit/hardware dependencies.

A set of ``FOCUSnnnnn.fits`` images (the focuser position is encoded in each
file name) is handed to a running ``ps3cli --server`` instance, which fits a
v-curve and returns the best focus position. Because the position comes from
the file names, the focuser hardware is not in the loop during analysis -- so
this same code can be driven by the live autofocus routine OR by a replay
harness over a bundle of previously-captured FITS files (see
``tests/autofocus/validate_autofocus_solve.py``).
"""

import math
import time
from pathlib import Path

from pydantic import Field

from common.extended_basemodel import ExtendedBaseModel
from common.mast_logging import get_logger
from PlaneWave.ps3cli_client import PS3CLIClient

logger = get_logger(__name__)


class PS3FocusSample(ExtendedBaseModel):
    is_valid: bool
    focus_position: float | None = None
    num_stars: int | None = None
    star_rms_diameter_pixels: float | None = None
    vcurve_star_rms_diameter_pixels: float | None = None

    @property
    def star_diameter_pixels(self) -> float | None:
        """Neutral alias satisfying ``calibration.analysis.protocols.FocusSampleLike``.

        ``star_rms_diameter_pixels`` is PlaneWave's JSON wire key and stays the
        stored field name here, where it is accurate.  Consumers shared with the
        HFD analyzer (which measures a half-flux, not an RMS, diameter) read
        through this alias instead.
        """
        return self.star_rms_diameter_pixels


class PS3FocusAnalysisResult(ExtendedBaseModel):
    has_solution: bool
    best_focus_position: float | None
    best_focus_star_diameter: float | None
    tolerance: float | None
    vcurve_a: float | None
    vcurve_b: float | None
    vcurve_c: float | None
    focus_samples: list[PS3FocusSample] | None = Field(default_factory=list)
    errors: list[str] | None = Field(default_factory=list)


class PS3AutofocusStatus(ExtendedBaseModel):
    is_running: bool
    last_log_message: str | None = None
    errors: list[str] | None = None
    warnings: list[str] | None = None
    analysis_result: PS3FocusAnalysisResult | None = None


#: Fewest valid samples a solution may rest on: ps3cli fits three V-curve coefficients.
MIN_VALID_FOCUS_SAMPLES = 3


def _valid_samples(result: PS3FocusAnalysisResult | None) -> list[tuple[float, float]]:
    """``(position, diameter)`` of the samples ps3cli measured, by position."""
    if result is None:
        return []
    return sorted(
        (s.focus_position, s.star_rms_diameter_pixels)
        for s in result.focus_samples or []
        if s.is_valid
        and s.focus_position is not None
        and s.star_rms_diameter_pixels is not None
        and math.isfinite(s.star_rms_diameter_pixels)
        and s.star_rms_diameter_pixels > 0
    )


def focus_solution_problem(result: PS3FocusAnalysisResult) -> str | None:
    """Why a ps3cli solution is not to be trusted, or ``None`` when it is.

    Trusted when the sweep brackets focus: the vertex lies inside the sampled range and
    the smallest star is not at either end of it. ``tolerance`` is not a test of the fit:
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
    if len(samples) < MIN_VALID_FOCUS_SAMPLES:
        return f"only {len(samples)} valid samples, need {MIN_VALID_FOCUS_SAMPLES}"
    lowest, highest = samples[0][0], samples[-1][0]
    if not lowest <= result.best_focus_position <= highest:
        return f"best focus {result.best_focus_position:.0f} is outside the sweep {lowest:.0f}..{highest:.0f}"
    if sweep_shift(result):
        position, diameter = min(samples, key=lambda sample: sample[1])
        return f"the smallest stars ({diameter:.2f} px at {position:.0f}) are at the sweep's edge"
    return None


def sweep_shift(result: PS3FocusAnalysisResult | None) -> int:
    """Which way the next sweep should move: toward the edge holding the smallest stars.

    ``+1`` up, ``-1`` down, ``0`` when the smallest stars are inside the sweep (it
    brackets focus) or there are too few samples to tell.
    """
    samples = _valid_samples(result)
    if len(samples) < 2:
        return 0
    smallest = min(range(len(samples)), key=lambda i: samples[i][1])
    if smallest == len(samples) - 1:
        return 1
    if smallest == 0:
        return -1
    return 0


class FocusAnalysisError(Exception):
    """
    Raised when the ps3cli focus analyser does not start or finish in time.

    ``phase`` is ``"start"`` (the analyser never began running) or ``"finish"``
    (it began but did not complete) so callers can react differently -- the live
    routine aborts the whole run on "start" but retries on "finish".
    """

    def __init__(self, message: str, phase: str):
        super().__init__(message)
        self.phase = phase


def analyze_focus_files(
    files: list[str],
    timeout: float = 60,
    host: str = "127.0.0.1",
    port: int = 8998,
) -> PS3AutofocusStatus:
    """
    Send ``files`` to a running ``ps3cli --server`` focus analyser and return
    its final status.

    Parameters
    ----------
    files
        Paths to the ``FOCUSnnnnn.fits`` images to analyse. Converted to POSIX
        form before being sent, matching the live routine.
    timeout
        Seconds to wait for the analyser to both start and finish.
    host, port
        Where the ps3cli server is listening (defaults to the local server
        started by ``app.py``).

    Raises
    ------
    FocusAnalysisError
        ``phase="start"`` if the analyser cannot be reached or never starts,
        ``phase="finish"`` if it starts but does not finish, within ``timeout`` seconds.
    """
    op = "analyze_focus_files"
    ps3_client = PS3CLIClient()
    try:
        ps3_client.connect(host, port)
    except Exception as ex:  # noqa: BLE001 -- PS3CLIClient.connect wraps every failure in a bare Exception
        raise FocusAnalysisError(
            f"cannot reach the focus analyser at {host}:{port} ({ex.__cause__!r})", phase="start"
        ) from ex
    try:
        posix_files = [Path(file).as_posix() for file in files]
        logger.info(f"calling ps3_client.begin_analyze_focus({posix_files})")
        ps3_client.begin_analyze_focus(posix_files)

        # monotonic: this is an elapsed-time deadline, and a wall clock can step
        # under NTP or DST and either expire it early or never.
        deadline = time.monotonic() + timeout

        # wait for the autofocus analyser to start running
        status: PS3AutofocusStatus | None = None
        while time.monotonic() < deadline:
            d = ps3_client.focus_status()
            if d is None:
                time.sleep(0.1)
                continue
            try:
                status = PS3AutofocusStatus(**d)
            except ValueError as ex:
                logger.error(f"{op}: cannot parse focus_status() response: {d=} ({ex=})")
                continue
            if not status.is_running:
                time.sleep(0.1)
            else:
                break

        if time.monotonic() >= deadline:
            raise FocusAnalysisError(
                f"autofocus analyser did not start within {timeout} seconds",
                phase="start",
            )

        # wait for the autofocus analyser to stop running
        last_log_message = ""
        while time.monotonic() < deadline:
            s = ps3_client.focus_status()
            status = PS3AutofocusStatus(**s if s else {})
            logger.info(f"{op}: {s=}")
            if not status.is_running:
                last_log_message = status.last_log_message
                break
            else:
                time.sleep(0.5)

        if time.monotonic() >= deadline:
            raise FocusAnalysisError(
                f"autofocus analyser did not finish within {timeout} seconds",
                phase="finish",
            )

        assert status is not None
        status.last_log_message = last_log_message
        return status
    finally:
        ps3_client.close()
