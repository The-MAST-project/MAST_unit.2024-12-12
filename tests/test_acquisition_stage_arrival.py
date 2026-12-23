"""An acquisition's stage move returns only once the stage has arrived, not when its motor stops.

`Stage.is_moving` is the controller's MVCMD_RUNNING bit, read on the stage's 2 s `ontimer`.
It goes False between the legs of a from-above move and while a stopped-short stage waits to be
nudged, though the move is not over; the stage's `Moving` activity is what ends only on arrival
(or with `move_error` set). A wait on `is_moving` let the solve run with the mirror short of its
preset (#412).

A failed or cancelled move unwinds the phase; `Acquiring` stays up for the run to clear at its end,
and a cancel is the run's own event, set by a stop.

Needs no hardware: the stage is a script of the states `ontimer` would leave it in, advanced
one state per acquirer poll.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import pytest

import acquirer as acquirer_module
from acquirer import ACQUISITION_CANCELLED, Acquirer
from common.activities import StageActivities, UnitActivities
from common.canonical import CanonicalResponse_Ok
from stage import StagePresetPosition

SPEC = 321297
PRE_POSITION = SPEC + 5000
SHORT = SPEC - 400
CLOSE_ENOUGH = 10
#: Far more polls than any move here takes: a wait that never ends fails instead of hanging.
MAX_POLLS = 10_000


@dataclass
class Tick:
    is_moving: bool
    moving: bool  # the stage's `Moving` activity
    position: int
    move_error: str | None = None


class _Stage:
    presets = {StagePresetPosition.Spec: SPEC}

    def __init__(self, ticks: list[Tick], on_poll=None):
        self.ticks, self.on_poll, self.polls = ticks, on_poll, 0
        self.state = ticks[0]

    def move_to_preset(self, preset):
        return CanonicalResponse_Ok

    def advance(self):
        self.polls += 1
        assert self.polls < MAX_POLLS, "the wait never ended"
        if self.on_poll is not None:
            self.on_poll(self)
        if self.polls < len(self.ticks):
            self.state = self.ticks[self.polls]

    @property
    def is_moving(self):
        return self.state.is_moving

    @property
    def position(self):
        return self.state.position

    @property
    def move_error(self):
        return self.state.move_error

    def is_active(self, activity):
        return activity is StageActivities.Moving and self.state.moving

    def close_enough(self, target):
        return abs(self.state.position - target) <= CLOSE_ENOUGH


class _Unit:
    def __init__(self, stage):
        self.activities = {UnitActivities.Acquiring, UnitActivities.Positioning}
        self.stage = self.required_stage = stage
        self.mount = self.required_mount = SimpleNamespace(stop_tracking=lambda: None)
        self.imager = self.required_imager = SimpleNamespace(end_exposure_series=lambda series: None)

    def end_activity(self, activity):
        self.activities.discard(activity)

    def is_active(self, activity):
        return activity in self.activities


def _move(stage, monkeypatch):
    """`_move_stage` to SPEC; its result and where the stage was when it returned."""
    clock = SimpleNamespace(now=1000.0)

    def sleep(seconds):
        clock.now += seconds
        stage.advance()

    monkeypatch.setattr(acquirer_module, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    unit = stage.unit = _Unit(stage)
    acquirer = stage.acquirer = object.__new__(Acquirer)
    acquirer.unit = cast(Any, unit)
    acquirer._current = cast(Any, SimpleNamespace(cancelled=threading.Event()))
    failure = acquirer._move_stage("test", StagePresetPosition.Spec, "series")
    return failure, stage.position, unit


ARRIVED = Tick(is_moving=False, moving=False, position=SPEC)

TWO_LEGS = [
    Tick(is_moving=True, moving=True, position=PRE_POSITION + 50000),
    Tick(is_moving=False, moving=True, position=PRE_POSITION),  # leg 1 done, leg 2 not yet issued
    Tick(is_moving=True, moving=True, position=PRE_POSITION - 2000),
    ARRIVED,
]
NUDGED = [
    Tick(is_moving=True, moving=True, position=SPEC + 40000),
    Tick(is_moving=False, moving=True, position=SHORT),  # stopped short; not yet stationary
    Tick(is_moving=False, moving=True, position=SHORT),
    Tick(is_moving=True, moving=True, position=SHORT + 200),  # the nudge
    ARRIVED,
]


@pytest.mark.parametrize("ticks", [TWO_LEGS, NUDGED], ids=["between-legs", "before-a-nudge"])
def test_the_move_returns_only_on_arrival(ticks, monkeypatch):
    failure, position_at_return, _ = _move(_Stage(ticks), monkeypatch)

    assert failure is None
    assert position_at_return == SPEC


def test_a_move_that_ends_off_target_without_an_error_fails(monkeypatch):
    stage = _Stage(
        [
            Tick(is_moving=True, moving=True, position=SPEC + 40000),
            Tick(is_moving=False, moving=False, position=SHORT),
        ]
    )

    failure, _, unit = _move(stage, monkeypatch)

    assert failure is not None and str(SHORT) in failure
    assert unit.activities == {UnitActivities.Acquiring}


def test_a_move_error_fails(monkeypatch):
    stage = _Stage(
        [
            Tick(is_moving=True, moving=True, position=SPEC + 40000),
            Tick(is_moving=False, moving=False, position=SHORT, move_error="stopped with MVCMD_ERROR"),
        ]
    )

    failure, _, unit = _move(stage, monkeypatch)

    assert failure is not None and "MVCMD_ERROR" in failure
    assert unit.activities == {UnitActivities.Acquiring}


def test_a_move_that_never_ends_fails_at_the_deadline(monkeypatch):
    stage = _Stage([Tick(is_moving=True, moving=True, position=SPEC + 40000)])

    failure, _, unit = _move(stage, monkeypatch)

    polls_to_deadline = acquirer_module.STAGE_ARRIVAL_TIMEOUT_SECONDS / acquirer_module.STAGE_POLL_SECONDS
    assert failure is not None and "did not reach" in failure
    assert stage.polls == pytest.approx(polls_to_deadline, abs=1)
    assert unit.activities == {UnitActivities.Acquiring}


def test_a_cancel_during_the_move_unwinds(monkeypatch):
    def cancel_on_third_poll(stage):
        if stage.polls == 3:
            stage.acquirer.cancel()

    stage = _Stage([Tick(is_moving=True, moving=True, position=SPEC + 40000)], on_poll=cancel_on_third_poll)

    failure, _, unit = _move(stage, monkeypatch)

    assert failure == ACQUISITION_CANCELLED
    assert stage.polls == 3
    assert unit.activities == {UnitActivities.Acquiring}
