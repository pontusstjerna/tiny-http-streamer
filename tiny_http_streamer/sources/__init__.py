"""Frame sources: where the JPEG frames come from."""

from __future__ import annotations

import logging
import shutil
import sys
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator

from ..config import Config

log = logging.getLogger("streamer.source")

OnFrame = Callable[[bytes], None]
OnFailure = Callable[[Exception], None]
OPEN_TIMEOUT = 20.0


class CameraError(RuntimeError):
    """The camera could not be opened or stopped delivering frames."""


class FrameSource(ABC):
    """A camera that is closed until started and delivers JPEG frames while running."""

    description: str = "camera"

    @abstractmethod
    def start(self, on_frame: OnFrame, on_failure: OnFailure) -> None:
        """Open the camera. Raises CameraError if it cannot be opened.

        ``on_frame`` gets every JPEG and ``on_failure`` is called once if the
        camera dies while running. Both are called from another thread.
        """

    @abstractmethod
    def stop(self) -> None:
        """Close the camera. Safe to call when it is not running."""


class ThreadedSource(FrameSource):
    """A source that reads frames in a loop on its own thread."""

    config: Config
    _thread: threading.Thread | None
    _stopping: threading.Event

    def __init__(self, config: Config) -> None:
        self.config = config
        self._thread = None
        self._stopping = threading.Event()

    @abstractmethod
    def _open(self) -> None:
        """Open the camera, or raise CameraError."""

    @abstractmethod
    def _frames(self) -> Iterator[bytes]:
        """Yield JPEG frames until the camera ends. Checked for stop between frames."""

    @abstractmethod
    def _close(self) -> None:
        """Release the camera."""

    def start(self, on_frame: OnFrame, on_failure: OnFailure) -> None:
        self.stop()
        stopping = self._stopping = threading.Event()
        self._open()
        if stopping.is_set():
            # Stopped while still opening (see start_with_timeout): do not run.
            self._close()
            raise CameraError("The camera was stopped while it was opening.")
        self._thread = threading.Thread(
            target=self._run,
            args=(on_frame, on_failure, stopping),
            name="camera",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        thread, self._thread = self._thread, None
        if thread is None:
            return
        thread.join(timeout=5)
        if thread.is_alive():
            log.warning("The camera did not stop within 5 seconds.")

    def _run(self, on_frame: OnFrame, on_failure: OnFailure, stopping: threading.Event) -> None:
        try:
            for frame in self._frames():
                if stopping.is_set():
                    return
                on_frame(frame)
            if not stopping.is_set():
                on_failure(CameraError("The camera stopped delivering frames."))
        except Exception as error:  # the camera's thread must report, not die silently
            if not stopping.is_set():
                on_failure(error)
        finally:
            self._close()


def start_with_timeout(
    source: FrameSource, on_frame: OnFrame, on_failure: OnFailure, timeout: float = OPEN_TIMEOUT
) -> None:
    """Start a source, giving up if the camera takes too long to open.

    Opening can block forever, for example while macOS waits for someone to
    answer its camera permission prompt.
    """
    failures: list[BaseException] = []

    def open_camera() -> None:
        try:
            source.start(on_frame, on_failure)
        except BaseException as error:
            failures.append(error)

    opener = threading.Thread(target=open_camera, name="camera-open", daemon=True)
    opener.start()
    opener.join(timeout)
    if opener.is_alive():
        source.stop()  # makes the late open close the camera again instead of running
        hint = ""
        if sys.platform == "darwin":
            hint = (
                " On a Mac this usually means the terminal has no camera permission:"
                " System Settings > Privacy & Security > Camera."
            )
        raise CameraError(f"The camera did not open within {timeout:.0f} seconds.{hint}")
    if failures:
        error = failures[0]
        raise error if isinstance(error, CameraError) else CameraError(str(error))


def usb_kind() -> str:
    """How to read a USB camera here: with PyAV, or failing that the ffmpeg program."""
    try:
        import av  # noqa: F401
    except ImportError as error:
        if sys.platform.startswith("linux") and shutil.which("ffmpeg"):
            log.info("PyAV cannot be loaded (%s). Using the ffmpeg program instead.", error)
            return "ffmpeg"
    return "usb"


def create(config: Config) -> FrameSource:
    """Pick the frame source for this machine and config."""
    kind = config.source
    if kind == "auto":
        from .picamera import has_pi_camera

        kind = "picamera" if has_pi_camera() else usb_kind()

    if kind == "picamera":
        from .picamera import PiCamera

        return PiCamera(config)
    if kind == "test":
        from .pattern import TestPattern

        return TestPattern(config)
    if kind == "ffmpeg":
        from .ffmpeg import FfmpegCamera

        return FfmpegCamera(config)
    if sys.platform == "win32":
        raise CameraError("Windows is not supported yet. Use --source test to try the connection.")
    from .usb import UsbCamera

    return UsbCamera(config)
