import ctypes
import datetime
import json
from threading import Event, Lock, Thread
from typing import Any

import numpy as np
import pyzwoasi as zwoasi

from common import asi
from common.activities import ImagerActivities
from common.canonical import CanonicalResponse, CanonicalResponse_Ok
from common.config import Config
from common.dlipowerswitch import OutletDomain, SwitchedOutlet
from common.interfaces.imager import ImagerExposureSeries, ImagerInterface
from common.mast_logging import get_logger
from common.models.statuses import ImagerBackendStatus, ImagerExposure, ImagerRoi, ImagerSettings
from common.utils import RepeatTimer, function_name
from imagers import Imager
from imagers.frame_ring import FrameRing

logger = get_logger(__name__)
# if TYPE_CHECKING:
#     from unit import Unit


class ZWOImager(ImagerInterface, SwitchedOutlet):
    """
    ZWOImager is a class that implements the ImagerInterface for ZWO cameras.
    It provides methods to interact with ZWO imaging software (asi SDK).
    """

    _instance = None
    _initialized = False
    #: The preallocated readout buffers, made the first time a unit that asks for them reads a frame.
    _frame_ring: FrameRing | None = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(
        self,
        parent_imager: Imager,
        imager_params: dict[str, Any] | None = None,
        _from_imager: bool = False,
    ):

        ImagerInterface.__init__(self)
        SwitchedOutlet.group(
            domain=OutletDomain.UnitOutlets,
            group_name="Camera",
            outlet_names=["Camera", "CameraUSB"],
        ).transfer_attributes(self)
        self.parent_imager = parent_imager
        self.imager_params = imager_params or {}

        self.activities = ImagerActivities(0)
        self.errors: list[str] = []
        self.latest_settings: ImagerSettings | None = None
        self.latest_exposure: ImagerExposure | None = None
        self._image_array: np.ndarray | None = None
        self.image_read_event: Event = Event()
        self.image_saved_event: Event = Event()

        if not self.is_on():
            self.power_on()

        n_cameras = zwoasi.getNumOfConnectedCameras()
        logger.info(f"found {n_cameras} asi camera(s), SDK={zwoasi.getSDKVersion()}")
        self.cam_id = None
        self._connected: bool = False

        self.image_lock = Lock()

        if n_cameras > 0:
            self.cam_id = 0
            self.connected = True
            if self.connected:  # did we succeed to connect?
                self.timer = RepeatTimer(interval=1, function=self.ontimer)
                self.timer.start()

        self.image_was_read: bool = False
        self.image_was_saved = False
        self._setpoint = None

        self._initialized = True

    def __del__(self):
        zwoasi.closeCamera(self.cam_id)

    def save_in_thread(self, frame: np.ndarray | None = None):
        """Write the frame to its file. ``frame`` is the one `ontimer` read for this exposure; without it the latest
        `image_array` is saved, which by then may be a later frame."""
        from imagers.saving import save_to_fits_file

        save_to_fits_file(self, image=frame)
        self.image_was_saved = True
        self.image_saved_event.set()

        # del self._image_array

    def ontimer(self):
        op = function_name()

        if self.parent_imager and self.parent_imager.unit and self.parent_imager.unit.unit_shutdown_event.is_set():
            self.timer.cancel()
            return

        if not self.connected:
            return

        if self.connected and (self.parent_imager and self.parent_imager.is_active(ImagerActivities.Exposing)):
            assert self.latest_exposure is not None
            assert self.latest_settings is not None
            # Naive on purpose: ImagerExposure.start is built by a naive
            # default_factory, and mixing an aware `now` with it raises TypeError. Making
            # that model aware is a MAST_common change and must land with this line.
            if (datetime.datetime.now() - self.latest_exposure.start) >= datetime.timedelta(  # noqa: DTZ005
                seconds=self.latest_settings.seconds / 2
            ):
                self.ccd_temp_at_mid_exposure, _ = zwoasi.getControlValue(self.cam_id, asi.Control.Temperature)
                self.ccd_temp_at_mid_exposure /= 10

            try:
                exposure_status = zwoasi.getExpStatus(self.cam_id)
                # logger.info(f"{op}: {exposure_status=} ({ASIExposureStatus(exposure_status).name})")
                if exposure_status == asi.ExposureStatus.ASI_EXP_FAILED:
                    zwoasi.stopExposure(self.cam_id)
                    logger.error(f"exposure failed with exposure_status={asi.ExposureStatus(exposure_status).name}")
                    # Nothing after a failed exposure sets the read/saved events, so a caller
                    # parked in wait_for_image_ready / wait_for_image_saved (no timeout) would
                    # wait for the life of the process -- and the run holding the session lock
                    # would never reach its cleanup. Release the waiters and end the activity,
                    # exactly as an abort does (MAST_unit#212). The caller then sees no image
                    # (image_array is None / getdata fails) and fails cleanly instead of hanging.
                    self._release_waiters()
                elif exposure_status == asi.ExposureStatus.ASI_EXP_SUCCESS:
                    self.parent_imager.start_activity(ImagerActivities.ReadingOut)
                    frame = self._read_frame()
                    self.image_array = frame

                    self.parent_imager.end_activity(ImagerActivities.ReadingOut)
                    self.image_was_read = True
                    self.image_read_event.set()

                    if self.latest_settings and self.latest_settings.save:
                        Thread(
                            name="zwo-image-saver", target=self.save_in_thread, args=(self._frame_for_saver(frame),)
                        ).start()
                    else:
                        self.parent_imager.end_activity(ImagerActivities.Exposing)

            except Exception:
                logger.exception(f"{op}: could not get exposure status")

    def _reuse_frame_buffers(self) -> bool:
        """``imager.reuse_frame_buffers`` from the unit's configuration, read each time."""
        conf = getattr(getattr(self.parent_imager, "unit", None), "unit_conf", None)
        return bool(getattr(getattr(conf, "imager", None), "reuse_frame_buffers", False))

    def _read_frame(self) -> np.ndarray:
        """The finished exposure as an array of the ROI's shape.

        By default a fresh array per frame, as it always was. With ``imager.reuse_frame_buffers`` it is read into one of two
        preallocated buffers, so a guide loop at 1 to 3 s does not allocate and copy a frame every cycle; the frame is then
        valid until the exposure after the next one reads out (`FrameRing`).
        """
        settings = self.latest_settings
        assert settings is not None and settings.roi is not None
        height, width = settings.roi.height, settings.roi.width
        dtype = np.uint16 if settings.format == "raw16" else np.uint8

        if not self._reuse_frame_buffers():
            self._frame_ring = None  # the setting was turned off: let the buffers go
            buffer_size = width * height * (2 if settings.format == "raw16" else 1)
            buffer = zwoasi.getDataAfterExp(self.cam_id, bufferSize=buffer_size)
            return np.frombuffer(buffer=buffer, dtype=dtype).reshape((height, width))

        if self._frame_ring is None:
            self._frame_ring = FrameRing(depth=2)
        frame = self._frame_ring.next(height, width, dtype)
        frame.fill(0)  # a readout shorter than the buffer leaves zeros, as the one-shot buffer did
        self._read_into(frame)
        return frame

    def _read_into(self, frame: np.ndarray) -> None:
        """Read the finished exposure into ``frame``, allocating nothing.

        pyzwoasi's `getDataAfterExp` allocates a ctypes buffer and then copies it to ``bytes`` on every call, so the SDK
        function is called directly. Without it (an older pyzwoasi) the copy is made into ``frame`` instead.
        """
        lib = getattr(getattr(zwoasi, "pyzwoasi", None), "lib", None)
        if lib is None:
            data = zwoasi.getDataAfterExp(self.cam_id, bufferSize=frame.nbytes)
            frame.reshape(-1).view(np.uint8)[: len(data)] = np.frombuffer(data, dtype=np.uint8)
            return
        pointer = frame.ctypes.data_as(ctypes.POINTER(ctypes.c_ubyte))
        code = lib.ASIGetDataAfterExp(self.cam_id, pointer, frame.nbytes)
        if code != 0:
            raise zwoasi.ASIError(f"Failed to get data after exposure for cameraID {self.cam_id}. Error code: {code}", code)

    def _frame_for_saver(self, frame: np.ndarray) -> np.ndarray:
        """What the saver thread is handed. A reused buffer is overwritten two exposures later, while a slow write may still
        be running, so the saver gets its own copy (only on the frames that are saved); a fresh array is its own."""
        return frame.copy() if self._frame_ring is not None else frame

    @property
    def can_image_to_memory(self) -> bool:
        return True

    def capture(self):
        """Not part of `ImagerInterface` and called by nothing: an exposure is `start_exposure` + the readout in
        `ontimer`. Left as it was; it is a candidate for deletion, not for an implementation."""
        pass

    @property
    def can_send_image_ready_event(self) -> bool:
        return True

    @property
    def can_send_image_saved_event(self) -> bool:
        return True

    def wait_for_image_in_memory(self):
        if self.image_read_event is not None:
            self.image_read_event.wait()

    def wait_for_image_saved(self):
        if not self.image_was_saved:
            self.image_saved_event.wait()
            self.image_saved_event.clear()

    @property
    def temperature(self) -> float | None:
        """The sensor temperature (deg C), or None when the camera cannot be read.

        None rather than raising: a failed read used to fall through to `val / 10.0` with `val`
        never assigned, and raised UnboundLocalError instead of recording the error.
        """
        self.errors = []
        try:
            val, _ = zwoasi.getControlValue(self.cam_id, asi.Control.Temperature)
        except Exception as ex:  # noqa: BLE001 -- ZWO SDK boundary: the ctypes wrapper raises undocumented types; recorded in self.errors for the caller
            self.errors.append(f"failed to get control AsiControl.Temperature ({asi.Control.Temperature}), {ex=}")
            return None
        return val / 10.0

    def cooler(self, onoff: bool):
        self.errors = []
        try:
            zwoasi.setControlValue(self.cam_id, asi.Control.CoolerOn, onoff, 0)
        except Exception as ex:  # noqa: BLE001 -- ZWO SDK boundary: the ctypes wrapper raises undocumented types; recorded in self.errors for the caller
            self.errors.append(
                f"failed to set control AsiControl.ASI_COOLER_ON ({asi.Control.CoolerOn}), " + f"value={onoff}, {ex=}"
            )

    @property
    def cooler_power(self) -> float | None:
        """The cooler's power, or None when the camera cannot be read (see `temperature`)."""
        self.errors = []
        try:
            val, _ = zwoasi.getControlValue(self.cam_id, asi.Control.CoolPowerPerc)
        except Exception as ex:  # noqa: BLE001 -- ZWO SDK boundary: the ctypes wrapper raises undocumented types; recorded in self.errors for the caller
            self.errors.append(
                "failed to get control AsiControl.ASI_COOLER_POWER_PERC " + f"({asi.Control.CoolPowerPerc}), {ex=}"
            )
            return None
        return val / 10.0

    @property
    def can_set_cooler_set_point(self) -> bool:
        """True: the SDK sets `TargetTemp`, and the camera's cooler is regulated."""
        return True

    def set_cooler_set_point(self, degrees: float) -> None:
        """Set `TargetTemp`, which the SDK takes in whole degrees C."""
        self.set_control(asi.Control.TargetTemp, int(round(degrees)))

    def startup(self) -> CanonicalResponse:
        """Switch the cooler on. The set point is applied just before, by the `Imager` wrapper,
        from `imager.cooler_set_point` (it used to be a hard-coded -5); the wrapper also holds
        `CoolingDown` until the camera gets there."""
        # self.set_control(asi.Control.ASI_HIGH_SPEED_MODE, 1)
        self.set_control(asi.Control.CoolerOn, True)
        # Was `return super().startup()`, which resolved to `Component.startup` -- an
        # abstract method with an empty body -- so it did nothing and returned None.
        return CanonicalResponse_Ok

    def shutdown(self) -> CanonicalResponse:
        """Switch the cooler off. No warm-up ramp: ZWO documents none for these cameras, and a
        TEC switched off drifts to ambient at the camera's own rate. (A `TargetTemp = 10` used
        to precede it, which does nothing once the cooler is off.)"""
        self.start_activity(ImagerActivities.ShuttingDown)
        try:
            end = getattr(self.parent_imager, "end_cooling_down", None)
            if end is not None:
                end()
            self.set_control(asi.Control.CoolerOn, False)
        finally:
            self.end_activity(ImagerActivities.ShuttingDown)
        # Was `return super().shutdown()` -- see the note on startup().
        return CanonicalResponse_Ok

    @property
    def is_shutting_down(self) -> bool:
        return self.is_active(ImagerActivities.ShuttingDown)

    def powerdown(self):
        """Nothing to do here: `Imager.do_powerdown` shuts this backend down and then switches the camera's outlet off
        itself, and never calls this."""
        pass

    @property
    def operational(self) -> bool:
        return self._connected

    @property
    def why_not_operational(self) -> list[str]:
        reasons: list[str] = []
        if not self._connected:
            reasons.append("zwo: not connected")
        return reasons

    @property
    def connected(self) -> bool:
        return self._connected

    @connected.setter
    def connected(self, value: bool):
        self.errors = []

        if value:
            self._connected = False
            try:
                info = zwoasi.getCameraProperty(self.cam_id)
                self.width = info.MaxWidth
                self.height = info.MaxHeight
                self.model = info.Name.decode()
                self.depth = info.BitDepth

                zwoasi.openCamera(self.cam_id)
                zwoasi.initCamera(self.cam_id)
                self._connected = True
                self.serial = zwoasi.getSerialNumber(self.cam_id)
                self.pixel_size = info.PixelSize

                logger.info(
                    f"ZWO asi ID={self.cam_id}, SN='{self.serial}', "
                    + f"model='{self.model}', "
                    + f"size={self.width}x{self.height}, "
                    + f"depth={self.depth} bits, pixel-size={self.pixel_size} micron"
                )
            except Exception as ex:  # noqa: BLE001 -- ZWO SDK boundary: the ctypes wrapper raises undocumented types; recorded in self.errors for the caller
                self.log_and_append(f"could not connect to {self.cam_id=}, {ex=}")
        else:
            try:
                zwoasi.closeCamera(self.cam_id)
                self._connected = False
            except Exception as ex:  # noqa: BLE001 -- ZWO SDK boundary: the ctypes wrapper raises undocumented types; recorded in self.errors for the caller
                self.log_and_append(f"could not closeCamera {self.cam_id=}, {ex=}")

    @property
    def default_settings(self) -> ImagerSettings:
        """
        Produces default ImagerSettings for the "zwo" imager.
        """

        unit_conf = Config().get_unit()
        assert unit_conf is not None
        imager_conf = unit_conf.imager
        return ImagerSettings(
            seconds=0,
            roi=ImagerRoi(x=0, y=0, width=self.width, height=self.height),
            binning=1,
            base_folder="c:/temp/zwo-images",
            format=imager_conf.format,
            gain=imager_conf.gain,
        )

    def endpoint_abort(self):
        """
        Aborts the current exposure
        """
        return self.abort()

    def abort(self) -> CanonicalResponse:
        if not self.connected:
            return CanonicalResponse(errors=["not connected"])

        if not (self.parent_imager and self.parent_imager.is_active(ImagerActivities.Exposing)):
            return CanonicalResponse(errors=["not exposing"])

        zwoasi.stopExposure(self.cam_id)
        self._release_waiters()
        return CanonicalResponse_Ok

    def status(self) -> ImagerBackendStatus:
        """What the **ZWO** backend reports about itself.

        Narrow by contract: the composite `ImagerStatus` -- temperature, cooler,
        camera size, power, set point -- belongs to the `Imager` wrapper, which reads
        each of those from its own properties. See MAST_common's 2026-08-09
        DECISIONS entry.
        """
        return ImagerBackendStatus(
            identifier=str(self.cam_id),
            name=self.name,
            **self.component_status().model_dump(),
        )

    @property
    def set_point(self) -> float | None:
        """The cooler set point the camera is actually holding.

        Queries the camera rather than returning a cached value. It used to return
        `self._setpoint`, which was populated **only** as a side effect of
        `status()` -- so it read correctly purely because `Imager.status()` happens
        to call the backend's `status()` before reading this property. Narrowing
        `status()` removed that side effect, which would have left this permanently
        `None`; the query belongs here anyway, since a reported set point is a
        measurement rather than an echo (#98).
        """
        if not self.connected:
            self._setpoint = None
            return None

        self._setpoint, _ = zwoasi.getControlValue(self.cam_id, asi.Control.TargetTemp)
        return self._setpoint

    @property
    def name(self) -> str:
        return "zwo"

    @name.setter
    def name(self, value: str):
        raise NotImplementedError

    @property
    def detected(self) -> bool:
        return self._connected

    @property
    def was_shut_down(self) -> bool:
        return False

    @property
    def camera_x_size(self) -> int | None:
        return self.width

    @property
    def camera_y_size(self) -> int | None:
        return self.height

    def set_format(self, settings: ImagerSettings):
        """
        NOTES:
        - The width and height of the ROI must be divisible by 8 and 2 respectively.
        - The binning must be equal in both dimensions."""
        binning = settings.binning or 1
        if settings.roi:
            x = settings.roi.x
            y = settings.roi.y
            width = settings.roi.width
            height = settings.roi.height
        else:
            x = y = 0
            width = self.width
            height = self.height
        try:
            format: asi.OutputFormat = asi.OutputFormat.from_string(settings.format)
            zwoasi.setROIFormat(
                self.cam_id,
                width=width,
                height=height,
                binning=binning,
                imgType=format.value,
            )
            zwoasi.setStartPos(self.cam_id, x, y)
            logger.info(f"set_format(roi=({x=}, {y=}, {width=}, {height=}), {binning=}, output_format={format.name})")
        except Exception as ex:  # noqa: BLE001 -- ZWO SDK boundary: the ctypes wrapper raises undocumented types; recorded in self.errors for the caller
            self.log_and_append(f"failed to set format to {x=},{y=},{width=},{height=},{binning=},{format.name=}: {ex=}")

    @staticmethod
    def _binned_for_hardware(settings: ImagerSettings) -> ImagerSettings:
        """A DEEP copy of ``settings`` whose ROI is reduced to what the sensor returns at this
        binning -- the hardware dimensions, conditioned to width mod 8 / height mod 2.

        Deep so the caller's ROI is never touched. This used to shallow-copy and divide the
        shared ROI in place, which leaked back into the caller's ``ImagerSettings``: a caller
        that reuses one settings object across exposures -- acquisition's ``solve_and_correct``
        retry loop does -- then re-divided an already-binned ROI on every try, halving the
        frame each attempt (8288x5644 -> 4144x2822 -> 2072x1410 ...).
        """
        binned = settings.model_copy(deep=True)
        assert binned.roi is not None and binned.binning is not None
        binned.roi.width //= binned.binning
        binned.roi.height //= binned.binning
        binned.roi.width -= binned.roi.width % 8
        binned.roi.height -= binned.roi.height % 2
        return binned

    def start_exposure(self, settings: ImagerSettings) -> CanonicalResponse:
        self.errors = []
        self.image_was_read = False
        self.image_was_saved = False
        # An abort releases whoever is waiting by setting these, and only the one that had a
        # waiter gets consumed. A new exposure must not start with the other still raised.
        self.image_read_event.clear()
        self.image_saved_event.clear()

        self.set_control(asi.Control.Exposure, int(settings.seconds * 1000000))  # micro seconds

        assert self.default_settings is not None

        if settings.base_folder is None:
            settings.base_folder = self.default_settings.base_folder

        if settings.gain is None:
            settings.gain = self.default_settings.gain
        assert settings.gain is not None
        self.set_control(asi.Control.Gain, settings.gain)

        if settings.roi is None:
            settings.roi = self.default_settings.roi

        zwo_settings = self._binned_for_hardware(settings)
        self.set_format(zwo_settings)

        # The binned copy, NOT `settings`: the readout reshapes to `latest_settings.roi`, which
        # must be the hardware (post-binning) dimensions the sensor actually returns.
        self.latest_settings = zwo_settings

        try:
            self.latest_exposure = ImagerExposure(
                file=settings.image_path,
                seconds=settings.seconds,
                date=datetime.datetime.now(datetime.UTC).isoformat(),
            )

            if self.parent_imager and not self.parent_imager.connected:
                self.parent_imager.connect()
            if self.parent_imager:
                self.parent_imager.start_activity(ImagerActivities.Exposing)
            zwoasi.startExposure(self.cam_id, isDark=False)
            logger.info(f"started a {settings.seconds} seconds exposure")
        except Exception as ex:  # noqa: BLE001 -- ZWO SDK boundary: the ctypes wrapper raises undocumented types; recorded in self.errors for the caller
            self.log_and_append(f"failed to start exposure, {ex=}")

        return CanonicalResponse(errors=self.errors) if self.errors else CanonicalResponse_Ok

    def set_control(self, control: asi.Control, value: int):
        try:
            zwoasi.setControlValue(self.cam_id, controlType=control, value=value, auto=0)
            logger.info(f"set_control('{control.name}', value={value})")
        except Exception as ex:
            self.log_and_append(f"failed to set_control('{control.name}' ({control.value}), value={value}), {ex=}")
            raise

    def log_and_append(self, err: str):
        self.errors.append(err)
        logger.error(err)

    def stop_exposure(self) -> CanonicalResponse:
        if not self.connected:
            return CanonicalResponse(errors=["not connected"])

        zwoasi.stopExposure(self.cam_id)
        return CanonicalResponse_Ok

    def abort_exposure(self) -> CanonicalResponse:
        if not self.connected:
            return CanonicalResponse(errors=["not connected"])

        zwoasi.stopExposure(self.cam_id)
        self._release_waiters()
        return CanonicalResponse_Ok

    def _release_waiters(self) -> None:
        """End the exposure and wake anything waiting on a readout that is not coming.

        `stopExposure` halts the sensor; nothing after it ever sets these events, so a caller
        parked in `wait_for_image_saved` or `wait_for_image_ready` would wait for the life of
        the process -- and the run that owns it would never reach its cleanup (MAST_unit#212).
        """
        if self.parent_imager is not None:
            self.parent_imager.end_activity(ImagerActivities.Exposing)
        self.image_read_event.set()
        self.image_saved_event.set()

    def wait_for_image_ready(self):
        if not self.image_was_read:
            self.image_read_event.wait()
            self.image_read_event.clear()

    @property
    def cooler_on(self) -> bool:
        self.errors = []
        try:
            val, _ = zwoasi.getControlValue(self.cam_id, asi.Control.CoolerOn)
        except Exception as ex:  # noqa: BLE001 -- ZWO SDK boundary: the ctypes wrapper raises undocumented types; recorded in self.errors for the caller
            self.errors.append(f"failed to get control AsiControl.CoolerOn ({asi.Control.CoolerOn}), {ex=}")
        return bool(val)

    @cooler_on.setter
    def cooler_on(self, onoff: bool):
        self.errors = []
        try:
            zwoasi.setControlValue(self.cam_id, asi.Control.CoolerOn, int(onoff), 0)
        except Exception as ex:  # noqa: BLE001 -- ZWO SDK boundary: the ctypes wrapper raises undocumented types; recorded in self.errors for the caller
            self.errors.append(f"failed to set control AsiControl.CoolerOn ({asi.Control.CoolerOn}, {int(onoff)}), {ex=}")

    @property
    def image_array(self):
        return self._image_array

    @image_array.setter
    def image_array(self, value):
        self._image_array = value

    def start_exposure_series(self, series: ImagerExposureSeries):
        """A series needs no preparation on this backend. PHD2's has to stop and later resume guiding; the camera
        here is its own, so nothing is guiding it. The `Imager` wrapper keeps the series record."""

    def end_exposure_series(self, series: ImagerExposureSeries):
        """Nothing to undo, as in `start_exposure_series`. The frame stays in `image_array` for the caller, who may
        read it after the series ended."""


if __name__ == "__main__":

    def test_imager():
        imager = Imager(imager_type="zwo")
        imager.startup()
        series = imager.start_exposure_series(purpose="testing zwo imager")
        imager.start_exposure(ImagerSettings.model_validate({"seconds": 5, "binning": 2}, context={"imager": imager}))
        d = imager.status()
        print(json.dumps(d, indent=2))
        if imager.can_send_image_ready_event:
            imager.wait_for_image_ready()
            logger.info("got image ready event")

        if imager.can_send_image_saved_event:
            imager.wait_for_image_saved()
            logger.info("got image saved event")
        imager.end_exposure_series(series)
        exit(0)

    def test_gain_percent():
        percent = asi.gain_absolute_to_percent(asi.ASI_294MM_DEFAULT_GAIN)
        print()
        print(f"gain 170: {percent:2.0f}%")
        print(f"gain {percent:2.0f}%: {asi.gain_percent_to_absolute(percent)}")

        percent = asi.gain_absolute_to_percent(asi.ASI_294MM_DEFAULT_GAIN)
        print()
        print(f"gain 170: {percent:2.0f}%")
        print(f"gain {percent:2.0f}%: {asi.gain_percent_to_absolute(percent)}")

    def test_gain_absolute(percent):
        print(f"gain {percent:2.0f}%: {asi.gain_percent_to_absolute(percent)}")

        percent = asi.gain_absolute_to_percent(asi.ASI_294MM_DEFAULT_GAIN)
        print()
        print(f"gain 170: {percent:2.0f}%")
        print(f"gain {percent:2.0f}%: {asi.gain_percent_to_absolute(percent)}")

    test_imager()
