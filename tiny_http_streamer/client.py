"""The connection to the server, and when the camera runs.

The camera stays closed until the server sends ``start``. It closes again on
``stop``, when the connection drops, or when no ``heartbeat`` has arrived for
five minutes, so a camera never keeps streaming to a server that forgot it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from .config import Config
from .sources import FrameSource, start_with_timeout

log = logging.getLogger("streamer")

EXIT_REJECTED = 78  # "configuration error": systemd is told not to restart on it
CLOSE_NAME_TAKEN = 4409
MAX_BACKOFF = 30.0
WATCHDOG_INTERVAL = 5.0


class Rejected(Exception):
    """The server refused the secret. Retrying will not help."""


class Streamer:
    config: Config
    source: FrameSource
    streaming: bool
    _last_heartbeat: float
    _frame: bytes | None
    _frame_ready: asyncio.Event
    _camera_lock: asyncio.Lock
    _loop: asyncio.AbstractEventLoop | None
    _socket: ClientConnection | None
    _cleanup: asyncio.Task[None] | None

    def __init__(self, config: Config, source: FrameSource) -> None:
        self.config = config
        self.source = source
        self.streaming = False
        self._last_heartbeat = 0.0
        self._frame = None
        self._frame_ready = asyncio.Event()
        self._camera_lock = asyncio.Lock()
        self._loop = None
        self._socket = None
        self._cleanup = None

    async def run(self) -> None:
        """Stay connected forever, reconnecting with a growing pause."""
        self._loop = asyncio.get_running_loop()
        backoff = 1.0
        try:
            while True:
                connected_at = time.monotonic()
                try:
                    await self._connect_once()
                except InvalidStatus as error:
                    status = error.response.status_code
                    if status in (401, 403):
                        raise Rejected() from None
                    log.warning("The server answered %s. Is %s right?", status, self.config.server)
                except (OSError, TimeoutError, InvalidHandshake, ConnectionClosed) as error:
                    log.warning("Connection lost: %s", error or type(error).__name__)
                if time.monotonic() - connected_at > 60:
                    backoff = 1.0
                pause = backoff + random.uniform(0, backoff / 2)
                log.info("Reconnecting in %.0f s.", pause)
                await asyncio.sleep(pause)
                backoff = min(backoff * 2, MAX_BACKOFF)
        finally:
            await self._stop_camera()

    async def _connect_once(self) -> None:
        config = self.config
        async with connect(
            config.url,
            additional_headers={"Authorization": f"Bearer {config.secret}"},
            open_timeout=15,
            ping_interval=20,
            ping_timeout=20,
            close_timeout=3,
            max_size=64 * 1024,
        ) as socket:
            log.info("Connected to %s as '%s'. Waiting for a viewer.", config.server, config.name)
            self._socket = socket
            sender = asyncio.create_task(self._send_frames(socket))
            watchdog = asyncio.create_task(self._watch_heartbeat())
            try:
                async for message in socket:
                    if isinstance(message, str):
                        await self._handle(message)
            finally:
                self._socket = None
                sender.cancel()
                watchdog.cancel()
                await asyncio.gather(sender, watchdog, return_exceptions=True)
                await self._stop_camera()
            if socket.close_code == CLOSE_NAME_TAKEN:
                log.error(
                    "Another camera named '%s' is already connected. Give this one a different --name.",
                    config.name,
                )

    async def _handle(self, text: str) -> None:
        try:
            kind = json.loads(text).get("type")
        except (ValueError, AttributeError):
            return
        if kind in ("start", "heartbeat"):
            self._last_heartbeat = time.monotonic()
            # A heartbeat while idle means a viewer is waiting: after a failed
            # start or an idle timeout, try the camera again.
            if not self.streaming:
                await self._start_camera()
        elif kind == "stop":
            await self._stop_camera()

    async def _start_camera(self) -> None:
        async with self._camera_lock:
            if self.streaming:
                return
            log.info("Starting the %s.", self.source.description)
            try:
                await asyncio.to_thread(
                    start_with_timeout, self.source, self._on_frame, self._on_failure
                )
            except Exception as error:
                log.error("%s", error)
                await self._report(str(error))
                return
            self.streaming = True

    async def _stop_camera(self) -> None:
        async with self._camera_lock:
            if not self.streaming:
                return
            self.streaming = False
            log.info("Stopping the %s.", self.source.description)
            await asyncio.to_thread(self.source.stop)
            self._frame = None
            self._frame_ready.clear()

    async def _send_frames(self, socket: ClientConnection) -> None:
        """Send the newest frame. A slow network skips frames instead of queueing them."""
        while True:
            await self._frame_ready.wait()
            self._frame_ready.clear()
            frame = self._frame
            if frame is not None:
                await socket.send(frame)

    async def _watch_heartbeat(self) -> None:
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            silent_for = time.monotonic() - self._last_heartbeat
            if self.streaming and silent_for > self.config.idle_timeout:
                log.warning("No heartbeat from the server for %.0f s.", silent_for)
                await self._stop_camera()

    async def _report(self, message: str) -> None:
        socket = self._socket
        if socket is None:
            return
        try:
            await socket.send(json.dumps({"type": "error", "message": message}))
        except ConnectionClosed:
            pass

    # The two callbacks below run on the camera's thread.

    def _on_frame(self, frame: bytes) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._store_frame, frame)

    def _on_failure(self, error: Exception) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._camera_failed, error)

    def _store_frame(self, frame: bytes) -> None:
        if self.streaming:
            self._frame = frame
            self._frame_ready.set()

    def _camera_failed(self, error: Exception) -> None:
        log.error("The camera failed: %s", error)
        self._cleanup = asyncio.create_task(self._after_failure(str(error)))

    async def _after_failure(self, message: str) -> None:
        await self._stop_camera()
        await self._report(f"The camera failed: {message}")
