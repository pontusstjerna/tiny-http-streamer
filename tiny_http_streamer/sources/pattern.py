"""A generated test picture, for trying the connection without a camera."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ..config import Config
from . import ThreadedSource
from .jpeg import JpegEncoder, Pacer, load_av


class TestPattern(ThreadedSource):
    description = "test pattern"
    __test__ = False  # not a pytest class, despite the name

    _container: Any

    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self._container = None

    def _open(self) -> None:
        av = load_av()
        config = self.config
        self._container = av.open(
            f"testsrc2=size={config.width}x{config.height}:rate={config.fps}", format="lavfi"
        )

    def _frames(self) -> Iterator[bytes]:
        config = self.config
        encoder = JpegEncoder(config.width, config.height, config.quality)
        pacer = Pacer(config.fps)
        for frame in self._container.decode(video=0):
            pacer.wait()  # the generator is not a real-time source
            jpeg = encoder.encode(frame)
            if jpeg:
                yield jpeg

    def _close(self) -> None:
        if self._container is not None:
            self._container.close()
            self._container = None
