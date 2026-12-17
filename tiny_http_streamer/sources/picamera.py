"""Raspberry Pi camera modules through picamera2.

Uses the Pi's hardware JPEG encoder where the board has one (every Pi up to
the 4, including the Zero 2 W), so the CPU stays nearly idle.
"""

from __future__ import annotations

import io
import logging
from typing import Any

from ..config import Config
from . import CameraError, FrameSource, OnFailure, OnFrame

log = logging.getLogger("streamer.picamera")


def has_pi_camera() -> bool:
    """True if picamera2 is installed and sees a camera module (not a USB camera)."""
    try:
        from picamera2 import Picamera2  # type: ignore[import-not-found]
    except Exception:
        return False
    try:
        cameras = Picamera2.global_camera_info()
    except Exception:
        return False
    return any("usb" not in str(camera.get("Id", "")).lower() for camera in cameras)


class _FrameWriter(io.BufferedIOBase):
    """The 'file' picamera2 writes to. Each write is one complete JPEG."""

    on_frame: OnFrame

    def __init__(self, on_frame: OnFrame) -> None:
        super().__init__()
        self.on_frame = on_frame

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        frame = bytes(data)
        self.on_frame(frame)
        return len(frame)


class PiCamera(FrameSource):
    description = "Raspberry Pi camera"

    config: Config
    _camera: Any

    def __init__(self, config: Config) -> None:
        self.config = config
        self._camera = None

    def start(self, on_frame: OnFrame, on_failure: OnFailure) -> None:
        self.stop()
        try:
            from picamera2 import Picamera2  # type: ignore[import-not-found]
            from picamera2.encoders import MJPEGEncoder, Quality  # type: ignore[import-not-found]
            from picamera2.outputs import FileOutput  # type: ignore[import-not-found]
        except ImportError:
            raise CameraError(
                "picamera2 is not installed. On Raspberry Pi OS: sudo apt install python3-picamera2, "
                "and create the virtualenv with --system-site-packages."
            ) from None

        if not Picamera2.global_camera_info():
            # Without this check, picamera2 fails with "list index out of range".
            raise CameraError(
                "No camera module was found. Check that the ribbon cable is seated at "
                "both ends, then restart the Pi: it only looks for a camera when it starts."
            )

        config = self.config
        levels = [
            (30, Quality.VERY_LOW),
            (50, Quality.LOW),
            (70, Quality.MEDIUM),
            (85, Quality.HIGH),
            (100, Quality.VERY_HIGH),
        ]
        quality = next(level for limit, level in levels if config.quality <= limit)
        try:
            camera = Picamera2()
            self._camera = camera
            camera.configure(self._video_configuration(camera))
            camera.start_recording(MJPEGEncoder(), FileOutput(_FrameWriter(on_frame)), quality=quality)
        except Exception as error:
            self.stop()
            raise CameraError(f"Could not start the Pi camera: {error}") from error

    @property
    def camera(self) -> Any:
        """The open ``Picamera2``, or None while the camera is closed.

        For a program that embeds the streamer and also wants frames itself.
        """
        return self._camera

    def _video_configuration(self, camera: Any) -> Any:
        """The picamera2 configuration to run with. Override it to ask for more,
        for example a second small stream. The ``main`` stream is what is sent."""
        config = self.config
        return camera.create_video_configuration(
            main={"size": (config.width, config.height)},
            controls={"FrameRate": config.fps},
        )

    def stop(self) -> None:
        camera, self._camera = self._camera, None
        if camera is None:
            return
        for step in (camera.stop_recording, camera.close):
            try:
                step()
            except Exception as error:
                log.debug("While closing the Pi camera: %s", error)
