"""JPEG encoding and frame pacing with PyAV, shared by the PyAV-based sources."""

from __future__ import annotations

import time
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from . import CameraError

if TYPE_CHECKING:
    import av


def load_av() -> Any:
    """Import PyAV, with a useful message if it is not installed."""
    try:
        import av
    except ImportError:
        raise CameraError(
            'PyAV is needed for USB cameras and the test pattern. Install it with: pip install ".[usb]"'
            " On Linux, a USB camera also works without it if the ffmpeg program is installed."
        ) from None
    return av


def fit_inside(width: int, height: int, max_width: int, max_height: int) -> tuple[int, int]:
    """Scale a size down to fit a box, keeping its shape and even dimensions."""
    scale = min(max_width / width, max_height / height, 1.0)
    fitted_width = max(2, int(width * scale) // 2 * 2)
    fitted_height = max(2, int(height * scale) // 2 * 2)
    return fitted_width, fitted_height


class JpegEncoder:
    """Encodes video frames as JPEG, scaled down to at most the requested size."""

    max_width: int
    max_height: int
    quantizer: int
    _encoder: av.VideoCodecContext | None
    _count: int

    def __init__(self, max_width: int, max_height: int, quality: int) -> None:
        self.max_width = max_width
        self.max_height = max_height
        # FFmpeg's scale runs from 2 (best) to 31 (worst).
        self.quantizer = min(31, max(2, round(31 - quality * 0.29)))
        self._encoder = None
        self._count = 0

    def encode(self, frame: av.VideoFrame) -> bytes | None:
        width, height = fit_inside(frame.width, frame.height, self.max_width, self.max_height)
        if self._encoder is None or (self._encoder.width, self._encoder.height) != (width, height):
            self._encoder = self._create(width, height)
        picture = frame.reformat(width=width, height=height, format="yuvj420p")
        # Number the frames ourselves, in the encoder's own time base. A live
        # camera stamps frames in microseconds, and the encoder refuses a frame
        # whose time, converted to its own base, is not later than the last one.
        picture.pts = self._count
        picture.time_base = self._encoder.time_base
        self._count += 1
        packets = self._encoder.encode(picture)
        return bytes(packets[0]) if packets else None

    def _create(self, width: int, height: int) -> av.VideoCodecContext:
        av = load_av()
        encoder = av.CodecContext.create("mjpeg", "w")
        encoder.width = width
        encoder.height = height
        encoder.pix_fmt = "yuvj420p"
        encoder.time_base = Fraction(1, 30)
        # Set as options, which every PyAV version takes. The qmin and qmax
        # attributes only exist in newer ones.
        encoder.options = {"qmin": str(self.quantizer), "qmax": str(self.quantizer)}
        encoder.open()
        return encoder


class Pacer:
    """Says which frames to keep so that at most ``fps`` per second get through."""

    interval: float
    _next: float

    def __init__(self, fps: int) -> None:
        self.interval = 1.0 / fps
        self._next = 0.0

    def due(self) -> bool:
        now = time.monotonic()
        # A little early is fine: cameras deliver at slightly uneven intervals.
        if now < self._next - self.interval * 0.1:
            return False
        on_schedule = now - self._next < self.interval
        self._next = (self._next if on_schedule else now) + self.interval
        return True

    def wait(self) -> None:
        """Sleep until the next frame is due. For sources that never block."""
        now = time.monotonic()
        if self._next > now:
            time.sleep(self._next - now)
        self._next = max(self._next, now) + self.interval
