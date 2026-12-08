"""The mast-guider backend's reference wiring: the fold-mirror shadow and the calibrated low-coma
radius reach the selection (design §11.4, closing the gap where both were passed as None).

Pure: `_capture`, `detect_mirror_shadow` and the measurement core are stubbed, so nothing drives
hardware and no frame is read.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

try:
    import mast_guider.backend as backend_mod
    from mast_guider.backend import GUIDE_BINNING, MastGuider
except Exception as ex:  # noqa: BLE001 -- the import chain is Windows-and-hardware-only
    pytest.skip(f"guider import chain unavailable here ({ex!r})", allow_module_level=True)


def _backend(low_coma_radius):
    """A bare backend whose unit carries only the optical-centre calibration the wiring reads."""
    b = object.__new__(MastGuider)
    oc = SimpleNamespace(low_coma_radius=low_coma_radius)
    calibration = SimpleNamespace(products=SimpleNamespace(optical_center=oc))
    b.unit = SimpleNamespace(unit_conf=SimpleNamespace(calibration=calibration))
    return b


def test_low_coma_radius_is_scaled_to_the_binned_grid():
    # The calibration is in full-frame px; the guider works on the binning-2 grid.
    assert _backend(2822.0)._low_coma_radius_binned() == 2822.0 / GUIDE_BINNING


def test_low_coma_radius_is_none_without_a_calibration():
    b = object.__new__(MastGuider)
    b.unit = SimpleNamespace(unit_conf=SimpleNamespace(calibration=None))
    assert b._low_coma_radius_binned() is None
    # calibration present but the radius not derived (untrustworthy coma slope) -> still None.
    assert _backend(None)._low_coma_radius_binned() is None


def test_the_reference_detects_and_passes_the_shadow_and_the_radius(monkeypatch):
    b = _backend(2000.0)
    monkeypatch.setattr(b, "_capture", lambda: "FRAME")
    sentinel_shadow = object()
    monkeypatch.setattr(backend_mod, "detect_mirror_shadow", lambda frame: sentinel_shadow if frame == "FRAME" else None)

    seen = {}

    def reference(frame, *, shadow, optical_center, low_coma_radius):
        seen.update(frame=frame, shadow=shadow, optical_center=optical_center, low_coma_radius=low_coma_radius)
        return "REF"

    result = b._acquire_reference(SimpleNamespace(reference=reference), (100.0, 200.0))

    assert result == "REF"
    assert seen["frame"] == "FRAME"
    assert seen["shadow"] is sentinel_shadow  # detected from the reference frame, not None
    assert seen["optical_center"] == (100.0, 200.0)  # the fibre pixel
    assert seen["low_coma_radius"] == 2000.0 / GUIDE_BINNING  # calibrated, scaled to the binned grid
