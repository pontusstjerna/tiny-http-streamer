"""USB cameras through the ffmpeg program, for machines where PyAV cannot be installed.

ffmpeg opens the camera and writes one JPEG after another to its output.
This reads that output and cuts it into frames. Linux only.

Unlike the PyAV source, every frame is encoded by ffmpeg, also when the
camera delivers JPEG itself, so it costs more CPU.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator
from typing import IO

from ..config import Config
from . import CameraError, ThreadedSource
from .usb import find_linux_camera

JPEG_START = b"\xff\xd8"
JPEG_END = b"\xff\xd9"
START_OF_SCAN = 0xDA
READ_BYTES = 65536
ERROR_LINES = 3


def cut_jpegs(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Turn a byte stream of JPEGs back to back, split anywhere, into whole JPEGs."""
    buffer = b""
    for chunk in chunks:
        buffer += chunk
        while (end := _jpeg_end(buffer)) is not None:
            yield buffer[:end]
            buffer = buffer[end:]


def _jpeg_end(data: bytes) -> int | None:
    """Where the JPEG at the start of ``data`` ends, or None if more bytes are needed.

    The header is a row of segments that each state their length. Only after
    the last one, in the picture data, is the end marker certain to be the end.
    """
    if len(data) < len(JPEG_START):
        return None
    if not data.startswith(JPEG_START):
        raise CameraError("ffmpeg sent something that is not JPEG.")
    position = len(JPEG_START)
    while True:
        if position + 4 > len(data):
            return None
        if data[position] != 0xFF:
            raise CameraError("ffmpeg sent a JPEG that cannot be read.")
        marker = data[position + 1]
        position += 2 + int.from_bytes(data[position + 2 : position + 4], "big")
        if marker == START_OF_SCAN:
            break
    end = data.find(JPEG_END, position)
    return None if end < 0 else end + len(JPEG_END)


class FfmpegCamera(ThreadedSource):
    description = "USB camera (ffmpeg)"

    _process: subprocess.Popen[bytes] | None
    _errors: IO[bytes] | None

    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self._process = None
        self._errors = None

    def _input(self) -> list[str]:
        """The ffmpeg arguments that open the camera."""
        if not sys.platform.startswith("linux"):
            raise CameraError("The ffmpeg source only works on Linux. Use --source usb here.")
        config = self.config
        return [
            "-f", "v4l2",
            "-video_size", f"{config.width}x{config.height}",
            "-framerate", str(config.fps),
            "-i", config.device or find_linux_camera(),
        ]  # fmt: skip

    def _open(self) -> None:
        if shutil.which("ffmpeg") is None:
            raise CameraError("ffmpeg is not installed. Install it with: sudo apt install ffmpeg")
        # FFmpeg's quality scale runs from 2 (best) to 31 (worst).
        quantizer = min(31, max(2, round(31 - self.config.quality * 0.29)))
        command = [
            "ffmpeg", "-nostdin", "-loglevel", "error",
            *self._input(),
            "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-q:v", str(quantizer),
            "-f", "image2pipe", "-",
        ]  # fmt: skip
        # ffmpeg's complaints go to a file: a pipe nobody reads could fill up and stall it.
        self._errors = tempfile.TemporaryFile()
        self._process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=self._errors)

    def _frames(self) -> Iterator[bytes]:
        process = self._process
        if process is None or process.stdout is None:
            return
        output = process.stdout
        delivered = False
        for jpeg in cut_jpegs(iter(lambda: output.read1(READ_BYTES), b"")):
            delivered = True
            yield jpeg
        if not delivered:
            raise CameraError(f"ffmpeg could not read the camera: {self._last_error()}")

    def _last_error(self) -> str:
        if self._process is not None:
            self._process.wait(timeout=5)
        if self._errors is None:
            return "no reason given"
        self._errors.seek(0)
        lines = self._errors.read().decode(errors="replace").strip().splitlines()
        # The last lines carry the reason. Earlier ones are often warnings.
        return " | ".join(lines[-ERROR_LINES:]) if lines else "no reason given"

    def stop(self) -> None:
        # ffmpeg has to end first: the reading thread is waiting for its output.
        self._stopping.set()
        self._end_ffmpeg()
        super().stop()

    def _close(self) -> None:
        self._end_ffmpeg()
        if self._errors is not None:
            self._errors.close()
            self._errors = None

    def _end_ffmpeg(self) -> None:
        process = self._process
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
