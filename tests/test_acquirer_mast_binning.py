"""The ZWO/mast acquisition images full-frame at binning 2 (`_mast_full_frame_binned2`), the grid its
solve must land on so the mast guider can reuse it. Together with `test_solving_forwards_binning`, this
pins the contract: the acquisition captures binning 2 and the solver is told so (not downsampled twice)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

try:
    from acquirer import Acquirer
    from common.interfaces.guiding import GuiderTypes
except Exception as ex:  # noqa: BLE001 -- unit-only import chain on some CI
    pytest.skip(f"acquirer import chain unavailable here ({ex!r})", allow_module_level=True)


def _acquirer(method):
    a = object.__new__(Acquirer)
    a.unit = SimpleNamespace(unit_conf=SimpleNamespace(guider=SimpleNamespace(method=method)))
    return a


def test_mast_guider_forces_full_frame_binning_2():
    settings = SimpleNamespace(binning=1, roi=None)
    out = _acquirer(GuiderTypes.Mast.value)._mast_full_frame_binned2(settings)
    assert out.binning == 2
    assert out.roi is not None and out.roi.x == 0 and out.roi.y == 0  # whole frame


def test_other_guiders_leave_the_settings_untouched():
    settings = SimpleNamespace(binning=1, roi=None)
    out = _acquirer(GuiderTypes.Phd2.value)._mast_full_frame_binned2(settings)
    assert out.binning == 1
    assert out.roi is None
