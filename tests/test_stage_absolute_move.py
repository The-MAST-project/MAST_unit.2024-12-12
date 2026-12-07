"""Every absolute move goes through `move_absolute`, so every one is range-checked.

`PUT /stage/position` is the only route an operator has for an absolute move, and it used
to assign the `position` property -- a second implementation that never gained
`move_absolute`'s guards. It could therefore drive the stage past `max_travel`, which
`move_absolute` refuses, and it raised on refusal while its caller returned `Ok` regardless.

Part of #85, whose "no absolute-position route" note is stale: the route exists, it was
simply wired to the wrong one of the two implementations.
"""

from __future__ import annotations

from collections import deque
from types import SimpleNamespace

import pytest

try:
    from stage import Stage
except Exception as ex:  # noqa: BLE001 -- the import chain is Windows-and-hardware-only
    pytest.skip(f"unit import chain unavailable here ({ex!r})", allow_module_level=True)

from common.activities import StageActivities
from common.canonical import CanonicalResponse

MIN_TRAVEL, MAX_TRAVEL = 0, 343544


def _stub(**kw):
    """Enough of a Stage to reach the guard clauses, without a device.

    `move_absolute` is only ever exercised here up to the point of refusal or of deciding
    it is already there; nothing below reaches `ximclib`.
    """
    from stage import _FCU_DEFAULTS, FcuVersion

    base = {
        "detected": True,
        "connected": True,
        "min_travel": MIN_TRAVEL,
        "max_travel": MAX_TRAVEL,
        "position": 190000,
        "close_enough": lambda _p: False,
        "is_active": lambda _activity: False,  # not homing
        "_defaults": _FCU_DEFAULTS[FcuVersion.v2],
    }
    stub = SimpleNamespace(**{**base, **kw})
    if "move_absolute" not in kw:
        # The real implementation by default, so callers exercise the guards rather than a
        # mock of them. Tests that are about the *delegation* pass their own recorder.
        stub.move_absolute = lambda pos: Stage.move_absolute(stub, pos)
    # `move_absolute` factors range-checking and leg-planning into helper methods; bind the real
    # ones onto the stub so `Stage.move_absolute(stub, ...)` calls them rather than tripping on the
    # bare SimpleNamespace.
    stub._validate_target = lambda pos: Stage._validate_target(stub, pos)
    stub._backlash_distance = lambda target: Stage._backlash_distance(stub, target)
    stub._move_legs = lambda target, current: Stage._move_legs(stub, target, current)
    return stub


@pytest.mark.parametrize("beyond", [MAX_TRAVEL + 1, 999_999, -1])
def test_the_endpoint_refuses_positions_outside_travel(beyond):
    """The whole point: this is what assigning the property skipped.

    `MAX_TRAVEL` itself is *inside* travel (it is the `Max` preset), so it is not here -- see
    `test_the_upper_travel_limit_is_reachable`.
    """
    result = Stage.set_position(_stub(), beyond)

    assert isinstance(result, CanonicalResponse)
    assert result.failed
    assert "out of range" in result.errors[0]


def test_the_endpoint_refuses_when_undetected():
    result = Stage.set_position(_stub(detected=False), 200000)

    assert isinstance(result, CanonicalResponse)
    assert result.failed


def test_already_there_is_ok_not_none():
    """A bare `return` here is HTTP 200 with a null body -- a refusal and a success look
    identical to the caller, which is the #85 failure mode."""
    result = Stage.set_position(_stub(close_enough=lambda _p: True), 190000)

    assert isinstance(result, CanonicalResponse)
    assert result.succeeded


def test_a_non_numeric_position_is_an_error_not_a_traceback():
    result = Stage.move_absolute(_stub(), "not-a-number")

    assert isinstance(result, CanonicalResponse)
    assert result.failed


def test_set_position_delegates_rather_than_reimplementing():
    """Pins the delegation itself: the endpoint must not grow its own move path again."""
    seen = []
    stub = _stub(move_absolute=lambda pos: seen.append(pos) or CanonicalResponse(value="ok"))

    Stage.set_position(stub, 250000)

    assert seen == [250000]


def test_the_property_setter_delegates_too():
    """Both absolute-move paths must land on the one implementation that range-checks."""
    seen = []
    stub = _stub(move_absolute=lambda pos: seen.append(pos) or CanonicalResponse(value="ok"))

    Stage.position.fset(stub, 250000)

    assert seen == [250000]


def test_the_property_setter_raises_on_refusal():
    """It is a property, so it cannot return an envelope -- but it must not swallow one."""
    stub = _stub(move_absolute=lambda _pos: CanonicalResponse(errors=["out of range"]))

    with pytest.raises(ValueError, match="out of range"):
        Stage.position.fset(stub, 999_999)


# ------------------------------------------- is_moving is set by the command, not the poll --


def _movable_stub(monkeypatch, **kw):
    """A stub that reaches PAST `command_move` into the post-command bookkeeping."""
    import threading

    import stage as stage_module

    monkeypatch.setattr(
        stage_module,
        "ximclib",
        SimpleNamespace(command_move=lambda *a, **k: stage_module.Result.Ok),
    )
    return _stub(
        device=1,
        # The command goes through `Stage._call`; its controller-error bookkeeping is
        # `test_stage_controller_errors.py`'s subject, not this one's.
        _call=lambda name, *args: getattr(stage_module.ximclib, name)(1, *args),
        stage_lock=threading.Lock(),
        latest_positions=deque(maxlen=3),
        ticks_at_start=None,
        target=None,
        motion_start_time=None,
        is_moving=False,
        start_activity=lambda *a, **k: None,
        **kw,
    )


def test_a_commanded_move_sets_is_moving_before_any_poll_runs(monkeypatch):
    """The 2026-09-02 race.

    `is_moving` is refreshed only by the stage's 2-second `ontimer`, so if the command does
    not set it, `while stage.is_moving` reads the pre-move False and returns immediately.
    `acquirer._await_stage` did exactly that, 6 ms into a 133,000-count traverse, and the
    acquisition exposed with the fold mirror in transit.

    No poll runs in this test -- that is the point. The flag must be true purely because a
    move was commanded.
    """
    stub = _movable_stub(monkeypatch)

    result = Stage.move_absolute(stub, 200000)

    assert result.succeeded
    assert stub.is_moving is True


def test_is_moving_is_not_set_when_the_move_is_refused(monkeypatch):
    """Already close enough: no command is issued, so nothing may claim motion. Without
    this the test above would pass on a stub that set the flag unconditionally."""
    stub = _movable_stub(monkeypatch, close_enough=lambda _p: True)

    result = Stage.move_absolute(stub, 200000)

    assert result.succeeded
    assert stub.is_moving is False


def test_is_moving_is_not_set_when_the_position_is_out_of_range(monkeypatch):
    stub = _movable_stub(monkeypatch)

    result = Stage.move_absolute(stub, MAX_TRAVEL + 1)

    assert result.failed
    assert stub.is_moving is False


def test_the_upper_travel_limit_is_reachable(monkeypatch):
    """`max_travel` is inclusive: it is the `Max` preset's position, so a move to it must be
    accepted. An exclusive `< max_travel` check (the old guard) refused the one place `Max` sends."""
    stub = _movable_stub(monkeypatch)

    result = Stage.move_absolute(stub, MAX_TRAVEL)

    assert result.succeeded
    assert stub.is_moving is True


def test_a_move_is_refused_while_homing(monkeypatch):
    """A move would cut the homing short, and the zero sent when it ends would land mid-move."""
    sent = []
    stub = _movable_stub(monkeypatch, is_active=lambda activity: activity is StageActivities.Homing)
    stub._call = lambda name, *args: sent.append(name)

    result = Stage.move_absolute(stub, 200000)

    assert result.failed and "homing" in result.errors[0]
    assert sent == [] and stub.is_moving is False


# ------------------------------------------- from-above backlash leg planning (Phase 3) --------


def _planner():
    """A bare Stage carrying just the per-FCU-version constants the leg planner reads."""
    from stage import _FCU_DEFAULTS, FcuVersion

    stage = object.__new__(Stage)
    stage._defaults = _FCU_DEFAULTS[FcuVersion.v2]
    stage.min_travel = _FCU_DEFAULTS[FcuVersion.v2].travel_min
    return stage


def test_a_move_from_below_is_a_single_leg():
    assert _planner()._move_legs(200000, 190000) == [200000]


def test_a_move_to_the_current_position_is_a_single_leg():
    assert _planner()._move_legs(200000, 200000) == [200000]


def test_a_move_from_above_pre_positions_below_the_target():
    # target 200000 > backlash cap 3300 -> overshoot 3300 -> P = 196700, then up to the target.
    assert _planner()._move_legs(200000, 300000) == [196700, 200000]


def test_a_from_above_move_never_pre_positions_below_travel_min():
    # target 1100 (<= cap) -> overshoot round(0.30 * 1100) = 330 -> P would be 770, clamped to 1000.
    assert _planner()._move_legs(1100, 300000) == [1000, 1100]


def test_a_from_above_move_to_travel_min_collapses_to_one_leg():
    # P clamps to travel_min, which equals the target, so there is no distinct pre-position.
    assert _planner()._move_legs(1000, 300000) == [1000]


def test_unknown_current_position_is_treated_as_from_above():
    assert _planner()._move_legs(200000, None) == [196700, 200000]


def test_backlash_distance_is_capped_above_and_a_fraction_below():
    planner = _planner()
    assert planner._backlash_distance(200000) == 3300  # above the cap -> the full cap
    assert planner._backlash_distance(1000) == 300  # below the cap -> round(0.30 * target)
