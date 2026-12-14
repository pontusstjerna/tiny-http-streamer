"""USB cameras through PyAV (FFmpeg): V4L2 on Linux, AVFoundation on a Mac.

Many USB cameras deliver JPEG themselves. On Linux those frames are passed
straight through, which costs almost no CPU. Otherwise frames are decoded
and encoded as JPEG here.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..config import Config
from . import CameraError, ThreadedSource
from .jpeg import JpegEncoder, Pacer, load_av

log = logging.getLogger("streamer.usb")

HUFFMAN_TABLE_MARKER = b"\xff\xc4"


def find_linux_camera() -> str:
    """The first USB camera's capture device, or /dev/video0 if none is recognised.

    A Raspberry Pi has many /dev/video* nodes that are not cameras, and a USB
    camera has a second node for metadata, so the first node is often wrong.
    """
    nodes = sorted(
        Path("/sys/class/video4linux").glob("video*"), key=lambda node: int(node.name[5:] or 0)
    )
    for node in nodes:
        try:
            driver = (node / "device" / "driver").resolve().name
            index = (node / "index").read_text().strip()
        except OSError:
            continue
        if driver == "uvcvideo" and index == "0":
            return f"/dev/{node.name}"
    return "/dev/video0"


class UsbCamera(ThreadedSource):
    description = "USB camera"

    _container: Any
    _stream: Any
    _device: str

    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self._container = None
        self._stream = None
        self._device = ""

    def _open(self) -> None:
        av = load_av()
        config = self.config
        size = f"{config.width}x{config.height}"
        if sys.platform == "darwin":
            input_format = "avfoundation"
            self._device = f"{config.device or '0'}:none"
            # AVFoundation refuses frame rates the camera does not list, and 30 is
            # the one nearly every camera has. Frames are thinned out afterwards.
            attempts = [
                {"framerate": "30", "video_size": size},
                {"framerate": "30"},
                {"framerate": str(config.fps), "video_size": size},
                {},
            ]
        else:
            input_format = "v4l2"
            self._device = config.device or find_linux_camera()
            attempts = [
                {"input_format": "mjpeg", "video_size": size, "framerate": str(config.fps)},
                {"input_format": "mjpeg", "video_size": size},
                {"video_size": size, "framerate": str(config.fps)},
                {"video_size": size},
                {},
            ]

        failure: Exception | None = None
        for options in attempts:
            try:
                self._container = av.open(self._device, format=input_format, options=options)
                break
            except (av.FFmpegError, OSError) as error:
                failure = error
        else:
            hint = ""
            if sys.platform == "darwin":
                hint = " On a Mac, allow camera access for your terminal in System Settings > Privacy & Security > Camera."
            raise CameraError(f"Could not open USB camera '{self._device}': {failure}.{hint}")

        self._stream = self._container.streams.video[0]
        context = self._stream.codec_context
        log.info(
            "Opened %s (%s, %dx%d).", self._device, context.name, context.width, context.height
        )

    def _frames(self) -> Iterator[bytes]:
        config = self.config
        pacer = Pacer(config.fps)
        if self._stream.codec_context.name == "mjpeg":
            passthrough = self._passthrough(pacer)
            first = next(passthrough, None)
            if first is None:
                return
            if HUFFMAN_TABLE_MARKER in first:
                yield first
                yield from passthrough
                return
            # Some cameras leave out tables that browsers need. Re-encode those.
            log.info("The camera's JPEG frames are incomplete for browsers. Re-encoding them.")
            passthrough.close()

        encoder = JpegEncoder(config.width, config.height, config.quality)
        for frame in self._container.decode(self._stream):
            if not pacer.due():
                continue
            jpeg = encoder.encode(frame)
            if jpeg:
                yield jpeg

    def _passthrough(self, pacer: Pacer) -> Iterator[bytes]:
        for packet in self._container.demux(self._stream):
            if packet.size and pacer.due():
                yield bytes(packet)

    def _close(self) -> None:
        if self._container is not None:
            try:
                self._container.close()
            finally:
                self._container = None
                self._stream = None
