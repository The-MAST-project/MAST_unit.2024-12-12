"""Inline guiding validation (design §3.3): the absolute check the differential tracker cannot make.

The guide loop holds the field at the reference frame's position -- it has no absolute reference, so a
slow walk-off (accumulated bias, flexure, a reference frame itself slightly off the fibre) reads as
"on target" forever. Every so often the loop solves the current pointing and asks this: where does the
fibre actually point now, versus the lock (where the target belongs)?

- within tolerance -> ``VALID_OK``: nothing to do.
- a correctable error -> ``VALID_SHIFT`` with a **reference shift** in binned px: how far the target has
  walked from the fibre, **less the loop's own drift ``g`` on the same frame** (``E - g``), so the part
  the loop is already nulling is not applied twice. The loop applies the shift to the guide-star
  reference positions, the next differential measure reads it as a drift, and the normal policy nulls it
  (clamped, ramped). One correction authority (the loop); validation never commands the mount.
- too large to chase (``> alert_factor x`` tolerance), or repeated solve failures -> ``VALID_ALERT``:
  the field is likely lost -- flag it rather than slew the mount toward a possibly-bad solve.
- a single solve failure -> ``VALID_SOLVE_FAILED``: skip this round, keep guiding differentially.

Pure: it takes a solved `SolvingSolution` (or ``None`` for a failed solve) and the loop's drift ``g``
and decides. Running the solve (reusing the loop's current frame, design §3.1) is the backend's
hardware part; this is unit-tested like `guide_cycle`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .pixel_to_sky import PixelToSky

#: Default: an error beyond this many times the guiding tolerance is "lost", not a correction.
DEFAULT_ALERT_FACTOR = 1.5
#: Default: this many solves in a row failing is itself an alert (cloud, lost field).
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3

VALID_OK = "valid_ok"  # the fibre is on target within tolerance
VALID_SHIFT = "valid_shift"  # a correctable absolute error; shift the reference by shift_px
VALID_ALERT = "valid_alert"  # out of position / repeated failures -- do not chase
VALID_SOLVE_FAILED = "valid_solve_failed"  # one solve failed; skip this round


@dataclass(frozen=True)
class ValidationResult:
    """What a validation round decided. ``error_arcsec`` is the absolute fibre error (set whenever a
    solve succeeded); ``shift_px`` (binned px) is the reference shift to apply, set only on
    ``VALID_SHIFT``; ``reason`` carries the alert / failure detail for the guide log."""

    decision: str
    error_arcsec: float | None = None
    shift_px: tuple[float, float] | None = None
    reason: str | None = None


def _separation_arcsec(a, b) -> float:
    """Angular separation between two `common.utils.Coord` (ra/dec Angles), in arcsec."""
    import astropy.units as u  # noqa: PLC0415
    from astropy.coordinates import SkyCoord  # noqa: PLC0415

    sa = SkyCoord(ra=a.ra, dec=a.dec)
    sb = SkyCoord(ra=b.ra, dec=b.dec)
    return float(sa.separation(sb).to(u.arcsec).value)


def _reference_shift_px(now: PixelToSky, lock, crpix: tuple[float, float]) -> tuple[float, float]:
    """How far, in binned px, the target has walked from the fibre in the current frame: the fibre
    pixel minus the pixel the lock now lands on (``fibre - WCS_now^-1(lock)``). Adding this to the
    guide-star reference positions makes the loop drive the target back onto the fibre."""
    ra_deg = lock.ra.deg
    dec_deg = lock.dec.deg
    px, py = now.wcs.all_world2pix([[ra_deg, dec_deg]], 1)[0]  # 1-based, matching crpix
    return (float(crpix[0] - px), float(crpix[1] - py))


class GuideValidator:
    """Decide, from a fresh solve of the current pointing, whether the fibre is still on target.

    Holds the reference `PixelToSky` (for the ``lock`` and the fibre ``crpix``) and the guiding
    tolerance. Stateful only in its consecutive-failure count.
    """

    def __init__(
        self,
        pixel_to_sky: PixelToSky,
        tolerance_arcsec: float,
        *,
        alert_factor: float = DEFAULT_ALERT_FACTOR,
        max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
        min_matched_stars: int = 0,
        max_shift_arcsec: float | None = None,
        expected_pixel_scale: float | None = None,
        expected_rotation_degs: float | None = None,
        scale_tolerance: float | None = None,
        rotation_tolerance_degs: float | None = None,
        max_residual_arcsec: float | None = None,
    ):
        self.pixel_to_sky = pixel_to_sky
        self.tolerance_arcsec = float(tolerance_arcsec)
        self.alert_factor = float(alert_factor)
        self.max_consecutive_failures = int(max_consecutive_failures)
        #: gates (design §3.3). Quality gates reject an untrustworthy solve (counted as a failure, so a run
        #: of them alerts): too few matched stars, or a plate scale / rotation off the reference's. The shift
        #: gate caps the applied correction. 0 / None turns a gate off; `max_residual_arcsec` stays off until
        #: the solver reports a residual. `expected_pixel_scale` / `expected_rotation_degs` are the reused
        #: reference solve's, against which the validation solve is compared.
        self.min_matched_stars = int(min_matched_stars)
        self.max_shift_arcsec = max_shift_arcsec
        self.expected_pixel_scale = expected_pixel_scale
        self.expected_rotation_degs = expected_rotation_degs
        self.scale_tolerance = scale_tolerance
        self.rotation_tolerance_degs = rotation_tolerance_degs
        self.max_residual_arcsec = max_residual_arcsec
        self._consecutive_failures = 0

    def _quality_gate(self, solution) -> str | None:
        """A reason the solve is not trustworthy enough to act on, or None. Reads only fields that may be
        absent (getattr), so a gate whose datum the solve did not report is simply not applied."""
        matched = getattr(solution, "matched_stars", None)
        if self.min_matched_stars and matched is not None and matched < self.min_matched_stars:
            return f"only {matched} matched stars (< {self.min_matched_stars})"
        scale = getattr(solution, "pixel_scale", None)
        if (
            self.scale_tolerance
            and self.expected_pixel_scale
            and scale
            and abs(scale / self.expected_pixel_scale - 1.0) > self.scale_tolerance
        ):
            return f"scale {scale:.4f} off reference {self.expected_pixel_scale:.4f} by > {self.scale_tolerance:.0%}"
        rot = getattr(solution, "rotation_angle_degs", None)
        if self.rotation_tolerance_degs is not None and self.expected_rotation_degs is not None and rot is not None:
            delta = abs((rot - self.expected_rotation_degs + 180.0) % 360.0 - 180.0)
            if delta > self.rotation_tolerance_degs:
                return f"rotation {rot:.2f} off reference {self.expected_rotation_degs:.2f} by {delta:.2f} deg"
        resid = getattr(solution, "residual_arcsec", None)
        if self.max_residual_arcsec is not None and resid is not None and resid > self.max_residual_arcsec:
            return f'residual {resid:.2f}" > {self.max_residual_arcsec}'
        return None

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    def validate(self, solution, drift_px: tuple[float, float] = (0.0, 0.0)) -> ValidationResult:
        """Decide from ``solution`` (a succeeded `SolvingSolution`, or ``None`` for a failed solve) and
        ``drift_px`` -- the loop's own displacement ``g`` on the *same* frame (the tracker's
        ``measurement.dx/dy``, binned px, current minus reference).

        The reference shift is the plan's ``E - g``: the solve says the target is off the fibre by ``E``
        (``_reference_shift_px``), but the loop is *already* driving ``g`` out, so shifting the reference
        by the full ``E`` would overshoot by ``g``. In this code's signs that is ``solve_shift + drift_px``
        -- with a perfect reference the solve sees only the loop's drift, ``solve_shift = -g``, and the two
        cancel to a zero reference shift, which is correct (the loop handles it alone)."""
        if solution is None:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.max_consecutive_failures:
                return ValidationResult(VALID_ALERT, reason=f"{self._consecutive_failures} solves failed in a row")
            return ValidationResult(VALID_SOLVE_FAILED, reason="solve failed")
        try:
            now = PixelToSky.from_solution(solution, crpix=self.pixel_to_sky.crpix)
        except ValueError as ex:  # a solve without a CD matrix is unusable, like a failure
            self._consecutive_failures += 1
            return ValidationResult(VALID_SOLVE_FAILED, reason=f"unusable solution: {ex}")

        # Quality gates: an untrustworthy solve changes nothing and counts as a failure, so a run of them alerts.
        gate = self._quality_gate(solution)
        if gate is not None:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.max_consecutive_failures:
                return ValidationResult(VALID_ALERT, reason=gate)
            return ValidationResult(VALID_SOLVE_FAILED, reason=gate)
        self._consecutive_failures = 0

        error_arcsec = _separation_arcsec(self.pixel_to_sky.lock, now.lock)  # lock vs fibre-points-now
        if error_arcsec <= self.tolerance_arcsec:
            return ValidationResult(VALID_OK, error_arcsec=error_arcsec)
        if error_arcsec > self.alert_factor * self.tolerance_arcsec:
            return ValidationResult(VALID_ALERT, error_arcsec=error_arcsec, reason="out of position")
        solve_shift = _reference_shift_px(now, self.pixel_to_sky.lock, self.pixel_to_sky.crpix)
        shift_px = (solve_shift[0] + drift_px[0], solve_shift[1] + drift_px[1])  # E - g (see the method docstring)

        # Gate: a reference shift larger than max_shift_arcsec is not applied (changes nothing, reported) --
        # e.g. a noisy g, or a solve off in a way |E| did not catch.
        if self.max_shift_arcsec is not None:
            scale = getattr(solution, "pixel_scale", None)  # arcsec per binned px
            if scale is not None:
                shift_arcsec = math.hypot(*shift_px) * float(scale)
                if shift_arcsec > self.max_shift_arcsec:
                    reason = f'reference shift {shift_arcsec:.2f}" exceeds max_shift_arcsec {self.max_shift_arcsec}'
                    return ValidationResult(VALID_SOLVE_FAILED, error_arcsec=error_arcsec, reason=reason)
        return ValidationResult(VALID_SHIFT, error_arcsec=error_arcsec, shift_px=shift_px)
