"""The `Min` preset parks the fold mirror fully out of the frame (FCU v2).

Since Phase 2 `Min` is the per-FCU-version `park_position` -- a fixed position inside the travel
range -- not derived from `min_travel`. `Middle` and `Max` still come from the real travel.
"""

from __future__ import annotations

from test_config_is_live import component, stage_config, with_unit_conf


def _presets(min_travel, max_travel):
    from stage import _FCU_DEFAULTS, FcuVersion

    stage = object.__new__(component("stage", "Stage"))
    stage.min_travel, stage.max_travel = min_travel, max_travel
    stage._defaults = _FCU_DEFAULTS[FcuVersion.v2]
    with_unit_conf(stage, "unit", "stage", stage_config())
    return stage.presets


def test_min_is_the_park_position():
    from stage import _FCU_DEFAULTS, FcuVersion, StagePresetPosition

    assert _presets(1000, 343544)[StagePresetPosition.Min] == _FCU_DEFAULTS[FcuVersion.v2].park_position == 1100


def test_min_is_the_park_position_not_derived_from_min_travel():
    from stage import _FCU_DEFAULTS, FcuVersion, StagePresetPosition

    # park_position is a fixed per-FCU-version constant: the same whatever the soft min_travel is.
    park = _FCU_DEFAULTS[FcuVersion.v2].park_position
    assert _presets(0, 343544)[StagePresetPosition.Min] == park
    assert _presets(500, 343544)[StagePresetPosition.Min] == park


def test_the_park_position_does_not_move_the_other_presets():
    from stage import StagePresetPosition

    presets = _presets(0, 343544)

    assert presets[StagePresetPosition.Max] == 343544
    assert presets[StagePresetPosition.Middle] == 171772


def test_without_travel_limits_there_is_no_min():
    from stage import StagePresetPosition

    assert StagePresetPosition.Min not in _presets(None, None)
