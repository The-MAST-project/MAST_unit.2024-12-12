"""The imager's cooler: the configured set point, and `CoolingDown` until the camera reaches it.

One implementation in the `Imager` wrapper, for every backend:

- `startup` writes `imager.cooler_set_point` where the backend can set a target (ZWO; ASCOM
  when the driver allows), and compares it with the camera's where it cannot (PHD2, whose set
  point comes from its profile), warning on a mismatch;
- switching the cooler on raises `ImagerActivities.CoolingDown`, and the imager is not
  operational until the sensor is within COOLING_TOLERANCE_DEGREES of the set point, or until
  the watcher has logged that it did not get there (`DEGRADED cooler=unreached`).

The wrapper is never constructed (that powers outlets and launches a backend); it runs on a
bare instance over a fake backend, with the activity methods recorded rather than notified.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import imagers as imagers_module
from common.activities import ImagerActivities
from common.canonical import CanonicalResponse_Ok
from imagers import COOLING_TOLERANCE_DEGREES, Imager


class FakeBackend:
    def __init__(self, can_set: bool = True, set_point: float = 5.0, readings=(), set_raises: bool = False):
        self.can_set_cooler_set_point = can_set
        self.connected = True
        self.cooler_on = True
        self.cooler_power = 100.0
        self.operational = True
        self.why_not_operational: list[str] = []
        self.calls: list = []
        self._set_point = set_point
        self._readings = iter(readings)
        self._set_raises = set_raises

    @property
    def set_point(self):
        return self._set_point

    @property
    def temperature(self):
        reading = next(self._readings)
        if isinstance(reading, Exception):
            raise reading
        return reading

    def set_cooler_set_point(self, degrees):
        self.calls.append(("set_cooler_set_point", degrees))
        if self._set_raises:
            raise RuntimeError("SDK refused")
        self._set_point = degrees

    def startup(self):
        self.calls.append(("startup",))
        return CanonicalResponse_Ok


class _NoThread:
    started: list = []

    def __init__(self, name=None, target=None, args=(), daemon=None):
        self.target = target
        self.args = args

    def start(self):
        _NoThread.started.append(lambda: self.target(*self.args))


@pytest.fixture(autouse=True)
def no_thread_no_sleep(monkeypatch):
    _NoThread.started = []
    monkeypatch.setattr(imagers_module.threading, "Thread", _NoThread)
    monkeypatch.setattr(imagers_module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(imagers_module, "log_usb_link", lambda: None)


def _disconnect_after(polls: int, backend: FakeBackend, monkeypatch) -> None:
    """Bound the watcher: the backend disconnects (a shutdown) after `polls` sleeps."""
    remaining = iter(range(polls))

    def sleep(_s):
        if next(remaining, None) is None:
            backend.connected = False

    monkeypatch.setattr(imagers_module.time, "sleep", sleep)


def _imager(backend: FakeBackend, cooler_set_point: float | None = 5.0) -> Imager:
    imager = object.__new__(Imager)
    imager._backend = backend
    imager.backend_type = "phd2"
    imager.unit = SimpleNamespace(
        unit_conf=SimpleNamespace(imager=SimpleNamespace(cooler_set_point=cooler_set_point, temp_check_interval=10))
    )
    flags: set = set()
    imager.is_active = lambda activity: activity in flags
    imager.start_activity = lambda activity, **_: flags.add(activity)
    imager.end_activity = lambda activity, **_: flags.discard(activity)
    return imager


class TestTheSetPoint:
    def test_a_backend_that_can_set_it_gets_the_configured_value_before_it_starts(self):
        backend = FakeBackend(can_set=True)
        imager = _imager(backend, cooler_set_point=5.0)

        imager.startup()

        assert backend.calls[:2] == [("set_cooler_set_point", 5.0), ("startup",)]

    def test_it_is_read_live_so_a_config_edit_applies_at_the_next_startup(self):
        backend = FakeBackend(can_set=True)
        imager = _imager(backend, cooler_set_point=5.0)
        imager.unit.unit_conf.imager.cooler_set_point = -3.0

        imager.startup()

        assert ("set_cooler_set_point", -3.0) in backend.calls

    def test_a_backend_that_cannot_set_it_is_not_asked_and_a_mismatch_is_warned(self, caplog):
        backend = FakeBackend(can_set=False, set_point=-10.0)
        imager = _imager(backend, cooler_set_point=5.0)

        with caplog.at_level("WARNING"):
            imager.startup()

        assert not any(c[0] == "set_cooler_set_point" for c in backend.calls)
        assert "cannot set it -- update the phd2 profile" in caplog.text

    def test_no_warning_when_the_profile_agrees_within_tolerance(self, caplog):
        backend = FakeBackend(can_set=False, set_point=5.0 + COOLING_TOLERANCE_DEGREES / 2)
        imager = _imager(backend, cooler_set_point=5.0)

        with caplog.at_level("WARNING"):
            imager.startup()

        assert "update the" not in caplog.text

    def test_a_refused_set_point_is_logged_and_startup_carries_on(self, caplog):
        backend = FakeBackend(can_set=True, set_raises=True)
        imager = _imager(backend)

        with caplog.at_level("ERROR"):
            response = imager.startup()

        assert response.succeeded
        assert ("startup",) in backend.calls
        assert "could not apply cooler set point" in caplog.text


class TestCoolingDown:
    def test_startup_with_the_cooler_on_raises_it_and_the_imager_is_not_operational(self):
        imager = _imager(FakeBackend())

        imager.startup()

        assert imager.is_active(ImagerActivities.CoolingDown)
        assert imager.operational is False
        assert imager.why_not_operational == ["imager: cooling down to the set point"]

    def test_it_ends_once_within_tolerance_and_the_imager_is_operational(self):
        readings = [22.0, RuntimeError("read failed"), 8.0, 5.0 + COOLING_TOLERANCE_DEGREES]
        backend = FakeBackend(set_point=5.0, readings=readings)
        imager = _imager(backend)
        imager.start_cooling_down()

        _NoThread.started[0]()

        assert not imager.is_active(ImagerActivities.CoolingDown)
        assert imager.operational is True
        assert imager._cooling_reading == (5.0 + COOLING_TOLERANCE_DEGREES, 5.0)

    def test_the_reading_is_reported_while_cooling(self):
        imager = _imager(FakeBackend())
        imager.start_cooling_down()
        imager._cooling_reading = (12.3, 5.0)

        assert imager.why_not_operational == ["imager: cooling down, 12.3 C, set point 5.0 C"]

    def test_a_disconnect_ends_it(self):
        backend = FakeBackend()
        imager = _imager(backend)
        imager.start_cooling_down()
        backend.connected = False

        _NoThread.started[0]()

        assert not imager.is_active(ImagerActivities.CoolingDown)

    def test_before_the_backend_exists_it_does_nothing(self):
        """A backend switching its cooler on during its own construction runs inside
        `Imager.__init__`, before `_backend` is assigned (mast00, 2026-10-13)."""
        imager = _imager(FakeBackend())
        del imager._backend

        imager.start_cooling_down()

        assert not imager.is_active(ImagerActivities.CoolingDown)
        assert _NoThread.started == []

    def test_starting_it_twice_runs_one_watcher(self):
        imager = _imager(FakeBackend())

        imager.start_cooling_down()
        imager.start_cooling_down()

        assert len(_NoThread.started) == 1

    def test_an_unreachable_set_point_is_logged_degraded_once_and_the_imager_proceeds(self, monkeypatch, caplog):
        monkeypatch.setattr(imagers_module, "COOLING_SLOW_WARNING_SECONDS", -1.0)
        backend = FakeBackend(set_point=5.0, readings=[30.0] * 3)
        imager = _imager(backend)
        imager.start_cooling_down()
        _disconnect_after(2, backend, monkeypatch)
        seen = []
        sleep = imagers_module.time.sleep

        def look_then_sleep(s):
            seen.append(
                (
                    imager.is_active(ImagerActivities.CoolingDown),
                    imager.operational,
                    imager.why_not_operational,
                    imager.cooler_reached_set_point,
                )
            )
            sleep(s)

        monkeypatch.setattr(imagers_module.time, "sleep", look_then_sleep)

        with caplog.at_level("WARNING"):
            _NoThread.started[0]()

        assert caplog.text.count("DEGRADED cooler=unreached temp=30.0 set-point=5.0") == 1
        assert caplog.text.count("imager: cooling issue logged, proceeding with normal operation") == 1
        assert seen[0] == (False, True, [], False)
        assert backend.cooler_on is True

    def test_a_released_cool_down_is_not_restarted_by_a_re_arm(self, monkeypatch):
        """`Unit.startup` re-run, PHD2's startup and its guide-path re-arm all call
        `start_cooling_down` on a cooler that is already on."""
        monkeypatch.setattr(imagers_module, "COOLING_SLOW_WARNING_SECONDS", -1.0)
        backend = FakeBackend(set_point=5.0, readings=[30.0] * 3)
        imager = _imager(backend)
        imager.start_cooling_down()
        _disconnect_after(2, backend, monkeypatch)
        seen = []
        sleep = imagers_module.time.sleep

        def re_arm_then_sleep(s):
            imager.start_cooling_down()
            seen.append((imager.is_active(ImagerActivities.CoolingDown), imager.cooler_reached_set_point))
            sleep(s)

        monkeypatch.setattr(imagers_module.time, "sleep", re_arm_then_sleep)

        _NoThread.started[0]()

        assert len(_NoThread.started) == 1
        assert seen[0] == (False, False)

    def test_after_reaching_the_set_point_a_re_arm_starts_a_new_cool_down(self):
        imager = _imager(FakeBackend(set_point=5.0, readings=[5.0]))
        imager.start_cooling_down()
        _NoThread.started[0]()

        imager.start_cooling_down()

        assert len(_NoThread.started) == 2
        assert imager.is_active(ImagerActivities.CoolingDown)

    def test_a_cool_down_ended_during_the_read_writes_nothing(self):
        imager = _imager(FakeBackend(set_point=5.0))
        imager.start_cooling_down()

        class EndedWhileReading(FakeBackend):
            @property
            def temperature(self):
                imager.turn_cooler_off()
                return 5.0

        imager._backend = EndedWhileReading(set_point=5.0)
        _NoThread.started[0]()

        assert imager.cooler_reached_set_point is None

    def test_a_sensor_that_gets_there_late_is_recorded_as_reached(self, monkeypatch, caplog):
        monkeypatch.setattr(imagers_module, "COOLING_SLOW_WARNING_SECONDS", -1.0)
        imager = _imager(FakeBackend(set_point=5.0, readings=[30.0, 12.0, 5.5]))
        imager.start_cooling_down()

        with caplog.at_level("INFO"):
            _NoThread.started[0]()

        assert caplog.text.count("DEGRADED cooler=unreached temp=30.0") == 1
        assert "cooler=regulating temp=5.5 set-point=5.0" in caplog.text
        assert imager.cooler_reached_set_point is True
        assert imager.operational is True

    def test_switching_the_cooler_off_stops_the_watch_and_drops_the_verdict(self, monkeypatch):
        monkeypatch.setattr(imagers_module, "COOLING_SLOW_WARNING_SECONDS", -1.0)
        backend = FakeBackend(set_point=5.0, readings=[30.0])
        imager = _imager(backend)
        imager.start_cooling_down()
        monkeypatch.setattr(imagers_module.time, "sleep", lambda _s: imager.turn_cooler_off())

        _NoThread.started[0]()  # one reading only: a second poll would exhaust them

        assert imager.cooler_reached_set_point is None
        assert backend.cooler_on is False

    def test_a_watcher_replaced_by_a_new_cool_down_stops(self, monkeypatch, caplog):
        """A cooler switched off and on again within one poll: the first watcher must not
        carry its own deadline into the new cool-down."""
        monkeypatch.setattr(imagers_module, "COOLING_SLOW_WARNING_SECONDS", -1.0)
        backend = FakeBackend(set_point=5.0, readings=[30.0] * 3)
        imager = _imager(backend)
        imager.start_cooling_down()
        imager.end_cooling_down()
        imager.start_cooling_down()
        _disconnect_after(1, backend, monkeypatch)

        with caplog.at_level("WARNING"):
            _NoThread.started[0]()

        assert "cooler=" not in caplog.text
        assert imager.is_active(ImagerActivities.CoolingDown)

    def test_reaching_the_set_point_is_recorded(self):
        imager = _imager(FakeBackend(set_point=5.0, readings=[5.0]))
        imager.start_cooling_down()

        _NoThread.started[0]()

        assert imager.cooler_reached_set_point is True

    def test_there_is_no_verdict_while_cooling(self):
        imager = _imager(FakeBackend())
        imager._cooler_reached_set_point = True  # a previous cool-down's verdict

        imager.start_cooling_down()

        assert imager.cooler_reached_set_point is None

    def test_with_no_reading_it_warns_once_and_keeps_waiting(self, monkeypatch, caplog):
        monkeypatch.setattr(imagers_module, "COOLING_SLOW_WARNING_SECONDS", -1.0)
        backend = FakeBackend(readings=[RuntimeError("read failed")] * 3)
        imager = _imager(backend)
        imager.start_cooling_down()
        _disconnect_after(3, backend, monkeypatch)

        with caplog.at_level("WARNING"):
            _NoThread.started[0]()

        assert caplog.text.count("with no reading of the camera") == 1
        assert "cooler=" not in caplog.text
        assert "proceeding with normal operation" not in caplog.text

    def test_a_reading_after_the_no_reading_warning_still_gets_its_verdict(self, monkeypatch, caplog):
        """On PHD2 a cooler that is off reports no set point, so the first polls past the
        deadline read nothing; once the cooler is on, the unreached set point is still logged."""
        monkeypatch.setattr(imagers_module, "COOLING_SLOW_WARNING_SECONDS", -1.0)
        backend = FakeBackend(set_point=5.0, readings=[RuntimeError("read failed"), 30.0, 30.0])
        imager = _imager(backend)
        imager.start_cooling_down()
        _disconnect_after(2, backend, monkeypatch)

        with caplog.at_level("WARNING"):
            _NoThread.started[0]()

        assert caplog.text.count("DEGRADED cooler=unreached temp=30.0 set-point=5.0") == 1
        assert not imager.is_active(ImagerActivities.CoolingDown)

    def test_a_stale_reading_does_not_give_a_verdict(self, monkeypatch, caplog):
        """The last good reading is kept for `why_not_operational`, but past the deadline the
        verdict, and proceeding, need a reading from this poll."""
        now = [0.0]
        monkeypatch.setattr(imagers_module.time, "monotonic", lambda: now[0])
        backend = FakeBackend(set_point=5.0, readings=[30.0, RuntimeError("read failed")])
        imager = _imager(backend)
        imager.start_cooling_down()
        polls = iter(range(2))

        def sleep(_s):  # the first poll is before the deadline, the second after it
            now[0] += imagers_module.COOLING_SLOW_WARNING_SECONDS + 1.0
            if next(polls, None) is None:
                backend.connected = False

        monkeypatch.setattr(imagers_module.time, "sleep", sleep)

        with caplog.at_level("WARNING"):
            _NoThread.started[0]()

        assert "cooler=unreached" not in caplog.text
        assert "proceeding with normal operation" not in caplog.text

    def test_the_cooler_endpoints_start_and_end_it(self):
        backend = FakeBackend()
        imager = _imager(backend)

        imager.turn_cooler_on()
        assert imager.is_active(ImagerActivities.CoolingDown)

        imager.turn_cooler_off()
        assert not imager.is_active(ImagerActivities.CoolingDown)
        assert backend.cooler_on is False


POLL_SECONDS = 10.0  # `_imager`'s temp_check_interval


class _Curve(FakeBackend):
    """A sensor whose temperature is a function of the watcher's clock; None is a failed read."""

    def __init__(self, curve, clock, set_point: float = 5.0):
        super().__init__(set_point=set_point)
        self._curve = curve
        self._clock = clock

    @property
    def temperature(self):
        value = self._curve(self._clock[0])
        if value is None:
            raise RuntimeError("read failed")
        return value


def _watch_curve(monkeypatch, curve, until: float, set_point: float = 5.0):
    """Run the watcher on `curve` (temperature against seconds since start) until `until`,
    polling every POLL_SECONDS; return the imager and, per poll, (t, CoolingDown up, verdict)."""
    clock = [0.0]
    monkeypatch.setattr(imagers_module.time, "monotonic", lambda: clock[0])
    backend = _Curve(curve, clock, set_point)
    imager = _imager(backend)
    imager.start_cooling_down()
    trace = []

    def sleep(_s):
        trace.append((clock[0], imager.is_active(ImagerActivities.CoolingDown), imager.cooler_reached_set_point))
        clock[0] += POLL_SECONDS
        if clock[0] > until:
            backend.connected = False

    monkeypatch.setattr(imagers_module.time, "sleep", sleep)
    _NoThread.started[0]()
    return imager, trace


def _released_at(trace) -> float | None:
    return next((t for t, cooling, _ in trace if not cooling), None)


class TestStall:
    """A cooler that has stopped making progress is released at once, not at the deadline."""

    def test_a_flat_dead_cooler_is_released_after_the_grace_and_one_window(self, monkeypatch, caplog):
        with caplog.at_level("WARNING"):
            imager, trace = _watch_curve(monkeypatch, lambda _t: 30.0, until=300.0)

        window = imagers_module.COOLING_STALL_WINDOW_SECONDS
        assert _released_at(trace) == pytest.approx(2 * window, abs=POLL_SECONDS)
        assert caplog.text.count("DEGRADED cooler=stalled temp=30.0 set-point=5.0") == 1
        assert "rate=0.00C/min" in caplog.text
        assert caplog.text.count("imager: cooling issue logged, proceeding with normal operation") == 1
        assert "cooler=unreached" not in caplog.text
        assert trace[-1][2] is False

    def test_a_slow_but_steady_cooler_is_not_released_before_it_arrives(self, monkeypatch, caplog):
        """1 C/min from 14 C reaches 6 C (set point plus tolerance) in 8 minutes."""
        with caplog.at_level("INFO"):
            imager, trace = _watch_curve(monkeypatch, lambda t: 14.0 - t / 60.0, until=700.0)

        assert all(cooling for _, cooling, _ in trace)
        assert "stalled" not in caplog.text and "unreached" not in caplog.text
        assert "cooler=regulating" in caplog.text
        assert imager.cooler_reached_set_point is True

    def test_a_slow_steady_cooler_is_never_stalled_only_the_deadline_catches_it(self, monkeypatch, caplog):
        """1 C/min from 20 C needs 14 minutes, past the deadline: the backstop, not the stall rule."""
        with caplog.at_level("WARNING"):
            _watch_curve(monkeypatch, lambda t: 20.0 - t / 60.0, until=700.0)

        assert "cooler=stalled" not in caplog.text
        assert caplog.text.count("DEGRADED cooler=unreached") == 1

    def test_flattening_within_tolerance_is_regulating(self, monkeypatch, caplog):
        with caplog.at_level("INFO"):
            imager, _ = _watch_curve(monkeypatch, lambda t: max(5.8, 20.0 - t / 10.0), until=400.0)

        assert "cooler=regulating" in caplog.text and "DEGRADED" not in caplog.text
        assert imager.cooler_reached_set_point is True

    def test_missing_readings_do_not_count_toward_the_window(self, monkeypatch, caplog):
        """Every other read fails: the stall is judged on the readings there are."""
        with caplog.at_level("WARNING"):
            _, trace = _watch_curve(monkeypatch, lambda t: None if int(t / POLL_SECONDS) % 2 else 30.0, until=300.0)

        assert caplog.text.count("DEGRADED cooler=stalled") == 1
        assert _released_at(trace) <= imagers_module.COOLING_SLOW_WARNING_SECONDS

    def test_no_readings_at_all_is_never_a_stall(self, monkeypatch, caplog):
        with caplog.at_level("WARNING"):
            _, trace = _watch_curve(monkeypatch, lambda _t: None, until=300.0)

        assert "cooler=" not in caplog.text
        assert all(cooling for _, cooling, _ in trace)

    def test_a_late_arrival_after_a_stall_is_regulating(self, monkeypatch, caplog):
        with caplog.at_level("INFO"):
            imager, _ = _watch_curve(monkeypatch, lambda t: 30.0 if t < 200.0 else 5.5, until=300.0)

        assert caplog.text.count("DEGRADED cooler=stalled") == 1
        assert "cooler=regulating temp=5.5 set-point=5.0" in caplog.text
        assert imager.cooler_reached_set_point is True

    def test_a_cooler_that_flattens_short_of_the_set_point_stalls_a_window_later(self, monkeypatch, caplog):
        """The stall is judged on the last window, not against the first reading: a fast fall
        to 12 C, flat from 150 s, is released about a window after it flattens."""
        with caplog.at_level("WARNING"):
            _, trace = _watch_curve(monkeypatch, lambda t: max(12.0, 30.0 - t / 8.0), until=400.0)

        window = imagers_module.COOLING_STALL_WINDOW_SECONDS
        assert _released_at(trace) == pytest.approx(150.0 + window, abs=POLL_SECONDS)
        assert caplog.text.count("DEGRADED cooler=stalled temp=12.0") == 1

    def test_a_cooler_falling_slower_than_the_threshold_is_stalled(self, monkeypatch, caplog):
        """0.4 C/min from 20 C: less than COOLING_STALL_MIN_DROP_DEGREES per window."""
        with caplog.at_level("WARNING"):
            _, trace = _watch_curve(monkeypatch, lambda t: 20.0 - 0.4 * t / 60.0, until=300.0)

        assert caplog.text.count("DEGRADED cooler=stalled") == 1
        assert "rate=-0.40C/min" in caplog.text
        assert _released_at(trace) == pytest.approx(2 * imagers_module.COOLING_STALL_WINDOW_SECONDS, abs=POLL_SECONDS)

    def test_a_flat_cooler_wobbling_by_one_reading_step_is_stalled(self, monkeypatch, caplog):
        """The sensor reads in steps of about 0.4 C (mast01-05, 2026-11-29): a flat sensor
        ticking between two steps is not cooling."""
        with caplog.at_level("WARNING"):
            _, trace = _watch_curve(monkeypatch, lambda t: 32.3 if int(t / POLL_SECONDS) % 3 else 31.9, until=300.0)

        assert caplog.text.count("DEGRADED cooler=stalled") == 1
        assert _released_at(trace) <= 3 * imagers_module.COOLING_STALL_WINDOW_SECONDS
