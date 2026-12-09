"""`Solver.solve` tells the (source-selecting) backend the frame's binning, so a ZWO/mast acquisition
frame captured at binning 2 is solved on that grid instead of being downsampled to 4x4 (which would miss
the scale constraint). The PHD2-era path stays binning 1 -> input_binning 1, unchanged.

Pure: the imager, the safety sensor and the backend are stubbed; no exposure, no solve-field."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

try:
    import solving as solving_mod
    from common.activities import UnitActivities
    from solving import Solver
except Exception as ex:  # noqa: BLE001 -- the import chain is unit-only on some CI
    pytest.skip(f"solving import chain unavailable here ({ex!r})", allow_module_level=True)


class _Backend:
    name = "mastrometry.net"
    selects_sources = True

    def __init__(self):
        self.kwargs = None

    def solve(self, **kw):
        self.kwargs = kw
        return SimpleNamespace(succeeded=True, solution=None)


def _facade(backend):
    s = object.__new__(Solver)  # skip __init__: no config, no real backend pick
    s.unit = SimpleNamespace(
        is_active=lambda a: a == UnitActivities.Solving,
        imager=SimpleNamespace(start_exposure=lambda st: None, wait_for_image_saved=lambda: None),
        unit_conf=SimpleNamespace(
            solving=SimpleNamespace(source_selection=None),  # -> _shadow_for None
            guider=SimpleNamespace(method="phd2"),  # -> star_map_only False (not the mast stack)
        ),
        errors=[],
    )
    s._backend = backend
    s.latest_result = None
    return s


def _settings(binning):
    return SimpleNamespace(
        binning=binning,
        save=False,
        seconds=1.0,
        image_path=f"f,binning={binning}.fits",
        roi=None,
        make_file_name=lambda: None,
    )


@pytest.mark.parametrize("binning", [1, 2])
def test_facade_forwards_the_frame_binning(binning, monkeypatch):
    monkeypatch.setattr(solving_mod, "safety_get_sensor", lambda **kw: None)
    backend = _Backend()
    _facade(backend).solve(imager_settings=_settings(binning), target=None, phase="spec")
    assert backend.kwargs is not None
    assert backend.kwargs["input_binning"] == binning  # the frame's binning, not the solver's fixed ×2
