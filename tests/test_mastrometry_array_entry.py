"""The solver's array route (design §3.1 item 4): `MastrometryDotNet` can take a frame already in
memory, so the in-house guider's validation solve reads nothing from disk.

Pure: `_open_frame` does not drive hardware and `solve`'s guard fires before the RAM disk is touched,
so a bare instance (no `__init__`, no RAM disk) is enough. The end-to-end solve needs `solve-field` +
indexes and is exercised on a unit (`solvers/tests/`, see that dir's README), not here.
"""

from __future__ import annotations

import numpy as np
import pytest
from astropy.io import fits

try:
    from solvers.mastrometry import MastrometryDotNet
except Exception as ex:  # noqa: BLE001 -- the solver import chain (sep, imaging) is unit-only on some CI
    pytest.skip(f"solver import chain unavailable here ({ex!r})", allow_module_level=True)


def _solver() -> MastrometryDotNet:
    """A bare solver: `__init__` asserts a mounted RAM disk, which `_open_frame` / the guard do not need."""
    return object.__new__(MastrometryDotNet)


def test_open_frame_takes_the_array_without_a_header():
    arr = np.arange(12, dtype=np.uint16).reshape(3, 4)
    with _solver()._open_frame(None, arr, None) as (header, data):
        assert data is arr  # the same buffer, not a copy -- the caller holds it for the solve
        assert isinstance(header, fits.Header)  # an empty header the downsampled FITS can still be written with


def test_open_frame_keeps_the_given_header():
    arr = np.zeros((2, 2), dtype=np.uint16)
    given = fits.Header()
    given["SATURATE"] = 65535
    with _solver()._open_frame(None, arr, given) as (header, data):
        assert header is given
        assert data is arr


def test_open_frame_falls_back_to_the_file(tmp_path):
    arr = np.arange(20, dtype=np.uint16).reshape(4, 5)
    path = tmp_path / "frame.fits"
    fits.PrimaryHDU(arr).writeto(path)

    with _solver()._open_frame(str(path), None, None) as (header, data):
        assert np.array_equal(np.asarray(data), arr)
        assert header["NAXIS1"] == 5  # the file's own header, read back


def test_the_array_route_requires_an_artifacts_dir():
    # No input file means no folder for the artifacts to follow, so the array route must be given one.
    # The guard fires before the RAM disk / Filer is touched, so a bare instance reaches it.
    with pytest.raises(AssertionError, match="artifacts_dir"):
        _solver().solve(unit=None, phase="spec", image_array=np.zeros((2, 2), dtype=np.uint16))
