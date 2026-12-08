"""`prepare(..., input_binning=2)`: a frame already binned 2x2 (the ZWO imager) is used as delivered --
the solve grid is the frame itself, not the frame binned again.

Threaded for both consumers of the stage: the acquisition path (ZWO files, binned 2) and the guiding
validation path (ZWO in-memory, binned 2). `input_binning=1` (PHD2, unbinned) is the old behaviour and
is covered by the other selection tests; here we check the new axis.

Pure: `prepare` runs the selection in numpy, no solver and no hardware.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from astropy.io import fits

try:
    from test_source_selection import NOISE, SKY, _star

    from solvers.selection_stage import SourceSelectionSettings, prepare
    from solvers.solve_grid import block_mean
except Exception as ex:  # noqa: BLE001 -- the selection import chain (sep) is unit-only on some CI
    pytest.skip(f"selection import chain unavailable here ({ex!r})", allow_module_level=True)

NX, NY = 800, 600  # even, so the 2x2 grid is exactly half
FIBRE = (400.0, 300.0)  # unbinned full-frame pixels (how the caller always passes the centre)


def _unbinned_frame() -> np.ndarray:
    frame = SKY + np.random.default_rng(3).normal(0, NOISE, (NY, NX))
    for radius, count in ((110.0, 8), (190.0, 8)):
        for k in range(count):
            angle = 2 * math.pi * k / count
            _star(frame, FIBRE[0] + radius * math.cos(angle), FIBRE[1] + radius * math.sin(angle), 2e5)
    return frame


def test_unbinned_frame_is_binned_to_the_grid():
    stage = prepare(_unbinned_frame(), fits.Header(), "spec", SourceSelectionSettings(mode="selective"), center=FIBRE)
    assert stage.grid is not None
    assert stage.grid.factor == 2
    assert stage.grid.image.shape == (NY // 2, NX // 2)  # input_binning defaults to 1: block-meaned to the grid


def test_binning_2_frame_is_used_as_delivered():
    binned = block_mean(_unbinned_frame(), 2)  # what the ZWO camera hands back, binned in hardware
    stage = prepare(
        binned, fits.Header(), "spec", SourceSelectionSettings(mode="selective"), center=FIBRE, input_binning=2
    )
    assert stage.grid is not None
    assert stage.grid.factor == 2  # still 2 from the unbinned sensor, so scale/CRPIX math is unchanged
    assert stage.grid.image.shape == binned.shape  # NOT binned again
    assert np.allclose(np.asarray(stage.grid.image, dtype=float), binned, rtol=0, atol=1e-6)  # the frame itself
