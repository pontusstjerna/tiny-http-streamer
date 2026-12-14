"""Command-line entry point."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import threading

from dotenv import find_dotenv, load_dotenv

from . import config as configuration
from .client import EXIT_REJECTED, Rejected, Streamer
from .config import Config, ConfigError
from .sources import CameraError, FrameSource, create, start_with_timeout

log = logging.getLogger("streamer")


def main() -> None:
    load_dotenv(find_dotenv(usecwd=True))
    try:
        config, args = configuration.load()
    except ConfigError as error:
        sys.exit(f"tiny-http-streamer: {error}")
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    if not args.verbose:
        logging.getLogger("websockets").setLevel(logging.WARNING)

    try:
        source = create(config)
    except CameraError as error:
        sys.exit(f"tiny-http-streamer: {error}")
    log.info(
        "Camera: %s, %dx%d at %d fps, quality %d.",
        source.description, config.width, config.height, config.fps, config.quality,
    )

    if args.snapshot:
        sys.exit(snapshot(source, args.snapshot))
    try:
        asyncio.run(serve(config, source))
    except Rejected:
        log.error(
            "The server at %s refused this camera. Check that STREAM_SECRET matches the server's.",
            config.server,
        )
        sys.exit(EXIT_REJECTED)
    except KeyboardInterrupt:
        pass


async def serve(config: Config, source: FrameSource) -> None:
    task = asyncio.ensure_future(Streamer(config, source).run())
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signal_number, task.cancel)
        except NotImplementedError:  # Windows
            pass
    try:
        await task
    except asyncio.CancelledError:
        log.info("Stopped.")


def snapshot(source: FrameSource, path: str) -> int:
    """Save one frame to a file. Returns the process exit code."""
    got_frame = threading.Event()
    frames: list[bytes] = []
    failures: list[Exception] = []

    def on_frame(frame: bytes) -> None:
        frames.append(frame)
        # The first frames from a camera are often dark while it adjusts.
        if len(frames) >= 5:
            got_frame.set()

    def on_failure(error: Exception) -> None:
        failures.append(error)
        got_frame.set()

    try:
        start_with_timeout(source, on_frame, on_failure)
    except CameraError as error:
        log.error("%s", error)
        return 1
    got_frame.wait(timeout=15)
    source.stop()
    if not frames:
        log.error("No frame arrived: %s", failures[0] if failures else "the camera sent nothing")
        return 1
    with open(path, "wb") as file:
        file.write(frames[-1])
    log.info("Saved %s (%d bytes).", path, len(frames[-1]))
    return 0


if __name__ == "__main__":
    main()
