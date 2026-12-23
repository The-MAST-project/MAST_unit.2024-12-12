"""One acquisition at a time, and a stop that only asks it to end (MAST_unit#303, #326).

Two nights on mast03, both found by Oren Ironi:

- **2026-11-23:** a second `start_acquisition_and_guiding` was admitted 17 s after the first,
  while the first was solving. Both offset the same mount toward their own targets, and one
  thread's exit cleared `Acquiring`, which the other read as its cancel.
- **2026-12-16:** `stop_acquisition_and_guiding` cleared the flags and answered while the
  acquisition thread was still in its tail. A new start was admitted 4 s later, and the old
  tail's `end_activity(Acquiring)` cancelled it.

So `Acquiring` is raised under a lock before the endpoint answers, a start is refused while an
acquisition or guiding is up, a stop sets the run's own cancel event instead of clearing the
flags, and the run clears its flags itself, last.

Needs no hardware: the unit, the guider's backend and the threads are stand-ins.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

import acquirer as acquirer_module
from acquirer import ACQUISITION_CANCELLED, Acquirer
from common.activities import UnitActivities
from common.models.latest import AcquisitionState
from guiding import Guider

PHASE_STOPPED = f"{ACQUISITION_CANCELLED} during phase 'SPEC'"
PHASE_FAILED = "phase 'SPEC' did not reach tolerance in 20 tries"


class _Unit:
    """Holds activities, and notes the outcome's state each time `Acquiring` is ended."""

    def __init__(self):
        self.active: set = set()
        self.cleared_with_outcome: list = []
        self.acquirer: Acquirer | None = None
        self.guider: Guider | None = None
        self.imager = None
        self.mount = SimpleNamespace(stop_tracking=lambda: None)
        self.was_tracking_before_guiding = False
        self.errors: list[str] = []

    def start_activity(self, activity, **kwargs):
        self.active.add(activity)

    def end_activity(self, activity, **kwargs):
        if activity == UnitActivities.Acquiring and activity in self.active and self.acquirer is not None:
            latest = self.acquirer.latest
            self.cleared_with_outcome.append(latest.state if latest is not None else None)
        self.active.discard(activity)

    def is_active(self, activity):
        return activity in self.active

    def claim_plan(self, plan_id):
        pass


class _Backend:
    """A guider backend that guides once told to, until stopped."""

    def __init__(self):
        self.is_guiding = False
        self.stops = 0

    def stop_guiding(self):
        self.stops += 1
        self.is_guiding = False


class _Rig:
    """An acquirer and a guider on one stand-in unit; started runs are kept, not run."""

    def __init__(self, monkeypatch):
        self.unit = _Unit()
        self.acquirer = object.__new__(Acquirer)
        self.acquirer.unit = self.unit
        self.unit.acquirer = self.acquirer
        guider = object.__new__(Guider)
        guider.unit = self.unit
        guider._backend = _Backend()
        guider.latest_guiding = None
        self.unit.guider = guider
        self.guider = guider
        self.runs: list = []  # (target, args) of each thread started, not yet run
        self.released: list = []
        self.prepared: list = []
        rig = self

        class _Thread:
            def __init__(self, name, target, args):
                rig.runs.append((target, args))

            def start(self):
                pass

        class _Guardian:
            def release_folder(self, folder, **kwargs):
                rig.released.append(folder)

        monkeypatch.setattr(acquirer_module, "Thread", _Thread)
        monkeypatch.setattr(acquirer_module, "MoveGuardian", _Guardian)
        monkeypatch.setattr(acquirer_module, "announce_plan_products", lambda *args: None)
        monkeypatch.setattr(self.acquirer, "prepare_acquisition", self._prepare, raising=False)

    def _prepare(self, **kwargs):
        acquisition = SimpleNamespace(
            folder=f"acq-{len(self.prepared)}",
            failure=None,
            latest=None,
            cancelled=threading.Event(),
            guiding_started=False,
            target_ra=1.0,
            target_dec=2.0,
            handover_automatically_to_guider=True,
            solver_id=None,
        )
        self.prepared.append(acquisition)
        return acquisition

    def start(self):
        return self.acquirer.endpoint_start_acquisition_and_guiding(ra_j2000_hours="1", dec_j2000_degs="2")

    def stop(self):
        return self.guider.stop_acquisition_and_guiding()

    def run(self, index, do_acquire):
        """Run the `index`th started acquisition's thread body here, with `do_acquire` stubbed."""
        target, args = self.runs[index]
        self.acquirer.do_acquire = do_acquire
        target(*args)


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # a settled record writes latest.json into its (relative) folder
    return _Rig(monkeypatch)


# -- fix A: one at a time --------------------------------------------------------------------


def test_acquiring_is_up_when_the_endpoint_answers(rig):
    assert rig.start().succeeded

    assert rig.unit.is_active(UnitActivities.Acquiring)
    assert len(rig.runs) == 1


def test_a_second_start_while_one_runs_is_refused(rig):
    """mast03, 2026-11-23: the second start was admitted 17 s after the first."""
    assert rig.start().succeeded
    first = rig.acquirer.latest

    response = rig.start()

    assert response.failed
    assert "an acquisition is in progress" in response.errors[0]
    assert len(rig.runs) == 1, "the second start spawned a run"
    assert rig.acquirer.latest is first
    assert rig.unit.is_active(UnitActivities.Acquiring)


def test_a_start_while_guiding_is_refused(rig):
    rig.unit.start_activity(UnitActivities.Guiding)

    response = rig.start()

    assert response.failed
    assert "guiding is in progress" in response.errors[0]
    assert not rig.runs


def test_a_start_refused_at_the_lock_releases_its_folder(rig, monkeypatch):
    """Two requests that both pass the early check meet at `begin`; the loser made a folder."""
    prepare = rig._prepare

    def slow_prepare(**kwargs):
        prepared = prepare(**kwargs)
        if len(rig.prepared) == 1:  # another request is admitted while this one resolves
            assert rig.start().succeeded
        return prepared

    monkeypatch.setattr(rig.acquirer, "prepare_acquisition", slow_prepare)

    response = rig.start()

    assert response.failed
    assert rig.released == [rig.prepared[0].folder]
    assert len(rig.runs) == 1


def test_a_raise_after_admission_releases_the_run(rig, monkeypatch):
    def boom(*args):
        raise OSError("the share is not mounted")

    monkeypatch.setattr(acquirer_module, "announce_plan_products", boom)

    with pytest.raises(OSError):
        rig.start()

    assert not rig.unit.is_active(UnitActivities.Acquiring)
    assert rig.released == [rig.prepared[0].folder]
    monkeypatch.setattr(acquirer_module, "announce_plan_products", lambda *args: None)
    assert rig.start().succeeded, "the next start was refused by a run that never started"


# -- fix B: a stop only asks -----------------------------------------------------------------


def test_a_stop_leaves_the_flags_to_the_run(rig):
    rig.start()
    rig.unit.start_activity(UnitActivities.Guiding)  # the handover
    rig.unit.start_activity(UnitActivities.Positioning)

    assert rig.stop().succeeded

    assert rig.prepared[0].cancelled.is_set()
    assert rig.unit.is_active(UnitActivities.Acquiring)
    assert rig.unit.is_active(UnitActivities.Guiding)
    assert rig.unit.is_active(UnitActivities.Positioning)


def test_the_guiders_abort_leaves_guiding_to_the_run(rig):
    """`unit.abort()` ends with `guider.abort()`, which ended `Guiding` from outside."""
    rig.start()
    rig.unit.start_activity(UnitActivities.Guiding)
    rig.guider._backend.is_guiding = True

    rig.guider.abort()

    assert rig.guider._backend.stops == 1, "the backend is still stopped"
    assert rig.unit.is_active(UnitActivities.Guiding)


def test_the_guiders_abort_ends_guiding_that_no_run_owns(rig):
    """Guiding started by `start_guiding` has no thread to end it."""
    rig.unit.start_activity(UnitActivities.Guiding)

    rig.guider.abort()

    assert not rig.unit.is_active(UnitActivities.Guiding)


def test_a_start_after_a_stop_is_refused_until_the_run_has_ended(rig):
    """mast03, 2026-12-16: stop answered, a start 4 s later was admitted, and the old tail
    cancelled it."""
    rig.start()
    rig.stop()

    refused = rig.start()

    assert refused.failed
    assert "an acquisition is stopping" in refused.errors[0]
    rig.run(0, lambda acquisition: ACQUISITION_CANCELLED)
    admitted = rig.start()
    assert admitted.succeeded
    assert not rig.prepared[-1].cancelled.is_set()
    assert rig.unit.is_active(UnitActivities.Acquiring)


def test_the_old_runs_tail_runs_before_any_successor_is_admitted(rig):
    rig.start()
    rig.unit.start_activity(UnitActivities.Guiding)  # the handover
    rig.prepared[0].guiding_started = True
    rig.stop()
    during_the_tail: list = []

    def tail(acquisition):
        during_the_tail.append(rig.start())
        return None  # stopped after a lock: guiding ended

    rig.run(0, tail)

    assert during_the_tail[0].failed
    assert len(rig.runs) == 1
    assert not rig.unit.active, "the run left a flag up"


@pytest.mark.parametrize("how_it_ends", ["converged", "failed", "raised", "stopped"])
def test_the_run_clears_its_flags_once_after_the_outcome_is_settled(rig, how_it_ends):
    rig.start()
    rig.unit.start_activity(UnitActivities.Guiding)
    rig.prepared[0].guiding_started = True
    rig.unit.start_activity(UnitActivities.Positioning)

    def do_acquire(acquisition):
        match how_it_ends:
            case "raised":
                raise RuntimeError("save_corrections fell over")
            case "failed":
                return PHASE_FAILED
            case "stopped":
                rig.stop()
                return PHASE_STOPPED
        return None

    rig.run(0, do_acquire)

    assert not rig.unit.active
    assert len(rig.unit.cleared_with_outcome) == 1
    assert rig.unit.cleared_with_outcome[0] != AcquisitionState.RUNNING, "cleared before the outcome was settled"


@pytest.mark.parametrize("how_it_ends", [PHASE_STOPPED, "raises"])
def test_a_stopped_run_settles_as_aborted_whatever_its_failure_says(rig, how_it_ends):
    """#326: a stop mid-phase was settled `FAILED`, so control reported an operator's stop as
    a unit failure."""
    rig.start()

    def do_acquire(acquisition):
        rig.stop()
        if how_it_ends == "raises":
            raise RuntimeError("the solver read a frame that never came")
        return how_it_ends

    rig.run(0, do_acquire)

    assert rig.acquirer.latest.state == AcquisitionState.ABORTED


def test_a_failed_run_that_was_not_stopped_stays_failed(rig):
    rig.start()

    rig.run(0, lambda acquisition: PHASE_FAILED)

    assert rig.acquirer.latest.state == AcquisitionState.FAILED


def test_a_settle_that_raises_still_ends_the_run(rig, monkeypatch):
    rig.start()

    def broken_settle(*args):
        raise ValueError("a correction the record cannot hold")

    monkeypatch.setattr(acquirer_module, "_settle", broken_settle)

    with pytest.raises(ValueError):
        rig.run(0, lambda acquisition: None)

    assert not rig.unit.active
    assert rig.start().succeeded


def test_admission_rests_on_the_running_acquisition_not_only_on_its_flag(rig):
    """A flag cleared from outside (the stop route's no-run branch) must not admit a second run."""
    rig.start()
    rig.unit.end_activity(UnitActivities.Acquiring)

    response = rig.start()

    assert response.failed
    assert len(rig.runs) == 1
