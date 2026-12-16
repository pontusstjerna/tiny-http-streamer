"""The streamer against a stand-in server, with a fake camera."""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from fractions import Fraction
from http import HTTPStatus

import pytest
from websockets.asyncio.server import ServerConnection, serve

from tiny_http_streamer import client as client_module
from tiny_http_streamer.client import Rejected, Streamer
from tiny_http_streamer.config import Config, ConfigError, default_name, load, parse_size
from tiny_http_streamer.sources import (
    CameraError,
    FrameSource,
    OnFailure,
    OnFrame,
    ThreadedSource,
    create,
    start_with_timeout,
)
from tiny_http_streamer.sources import usb_kind
from tiny_http_streamer.sources.ffmpeg import FfmpegCamera, cut_jpegs
from tiny_http_streamer.sources.jpeg import JpegEncoder, Pacer, fit_inside, load_av

SECRET = "s" * 48
JPEG = b"\xff\xd8 fake jpeg \xff\xd9"


class FakeCamera(FrameSource):
    """Delivers a frame every 10 ms while started."""

    description = "fake camera"

    starts: int
    stops: int
    fail_to_open: bool
    running: threading.Event
    on_failure: OnFailure | None

    def __init__(self, fail_to_open: bool = False) -> None:
        self.starts = 0
        self.stops = 0
        self.fail_to_open = fail_to_open
        self.running = threading.Event()
        self.on_failure = None

    def start(self, on_frame: OnFrame, on_failure: OnFailure) -> None:
        if self.fail_to_open:
            raise CameraError("camera is busy")
        self.starts += 1
        self.on_failure = on_failure
        self.running.set()

        def produce() -> None:
            while self.running.is_set():
                on_frame(JPEG)
                time.sleep(0.01)

        threading.Thread(target=produce, daemon=True).start()

    def stop(self) -> None:
        if self.running.is_set():
            self.stops += 1
        self.running.clear()


Script = Callable[[ServerConnection], Awaitable[None]]


def run_against_server(
    camera: FakeCamera, script: Script, *, idle_timeout: float = 300.0, secret: str = SECRET
) -> None:
    """Run the streamer against a server that plays ``script`` with the first connection."""

    async def scenario() -> None:
        finished = asyncio.Event()
        failures: list[BaseException] = []

        async def handler(connection: ServerConnection) -> None:
            try:
                assert connection.request is not None
                assert connection.request.path == "/api/devices/camera?name=cam1"
                await script(connection)
            except BaseException as error:
                failures.append(error)
            finally:
                finished.set()

        def check_secret(connection: ServerConnection, request):  # type: ignore[no-untyped-def]
            if request.headers.get("Authorization") != f"Bearer {SECRET}":
                return connection.respond(HTTPStatus.FORBIDDEN, "no\n")
            return None

        async with serve(
            handler, "127.0.0.1", 0, process_request=check_secret, close_timeout=0.5
        ) as server:
            port = server.sockets[0].getsockname()[1]
            config = Config(
                secret=secret, server=f"http://127.0.0.1:{port}", name="cam1", idle_timeout=idle_timeout
            )
            streamer = asyncio.create_task(Streamer(config, camera).run())
            done, _ = await asyncio.wait(
                [streamer, asyncio.create_task(finished.wait())],
                timeout=5,
                return_when=asyncio.FIRST_COMPLETED,
            )
            streamer.cancel()
            result = (await asyncio.gather(streamer, return_exceptions=True))[0]
            if isinstance(result, Rejected):
                raise result
            assert done, "the scenario timed out"
            if failures:
                raise failures[0]

    asyncio.run(scenario())


async def say(connection: ServerConnection, kind: str) -> None:
    await connection.send(json.dumps({"type": kind}))


def test_camera_is_closed_until_start_and_closes_on_stop() -> None:
    camera = FakeCamera()

    async def script(connection: ServerConnection) -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(connection.recv(), 0.2)  # idle: nothing sent
        assert camera.starts == 0

        await say(connection, "start")
        assert await asyncio.wait_for(connection.recv(), 2) == JPEG
        assert camera.running.is_set()

        await say(connection, "stop")
        await asyncio.sleep(0.2)
        assert not camera.running.is_set()
        while True:  # frames already on the wire drain, then silence
            try:
                await asyncio.wait_for(connection.recv(), 0.2)
            except TimeoutError:
                break

    run_against_server(camera, script)
    assert (camera.starts, camera.stops) == (1, 1)


def test_camera_stops_itself_without_heartbeats(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "WATCHDOG_INTERVAL", 0.05)
    camera = FakeCamera()

    async def script(connection: ServerConnection) -> None:
        await say(connection, "start")
        await asyncio.sleep(0.15)
        await say(connection, "heartbeat")  # keeps it alive past the first deadline
        await asyncio.sleep(0.2)
        assert camera.running.is_set()
        await asyncio.sleep(0.5)  # then the server goes quiet
        assert not camera.running.is_set()

        await say(connection, "heartbeat")  # a viewer is still there: resume
        await asyncio.sleep(0.2)
        assert camera.running.is_set()

    run_against_server(camera, script, idle_timeout=0.3)
    assert camera.starts == 2


def test_camera_stops_when_the_connection_drops() -> None:
    camera = FakeCamera()

    async def script(connection: ServerConnection) -> None:
        await say(connection, "start")
        await connection.recv()
        await connection.close()
        await asyncio.sleep(0.3)
        assert not camera.running.is_set()

    run_against_server(camera, script)


def test_camera_problems_are_reported_to_the_server() -> None:
    async def expect_error(connection: ServerConnection, text: str) -> None:
        while True:
            message = await asyncio.wait_for(connection.recv(), 2)
            if isinstance(message, str):
                assert json.loads(message)["type"] == "error"
                assert text in json.loads(message)["message"]
                return

    async def cannot_open(connection: ServerConnection) -> None:
        await say(connection, "start")
        await expect_error(connection, "camera is busy")

    run_against_server(FakeCamera(fail_to_open=True), cannot_open)

    camera = FakeCamera()

    async def dies_later(connection: ServerConnection) -> None:
        await say(connection, "start")
        await connection.recv()
        assert camera.on_failure is not None
        camera.on_failure(CameraError("unplugged"))
        await expect_error(connection, "unplugged")
        await asyncio.sleep(0.1)
        assert not camera.running.is_set()

    run_against_server(camera, dies_later)


def test_a_wrong_secret_is_fatal() -> None:
    async def never_reached(connection: ServerConnection) -> None:
        raise AssertionError("connected with a wrong secret")

    with pytest.raises(Rejected):
        run_against_server(FakeCamera(), never_reached, secret="wrong")


class StuckCamera(ThreadedSource):
    """Takes a long time to open, like macOS waiting on its permission prompt."""

    opened: threading.Event
    closed: threading.Event

    def __init__(self) -> None:
        super().__init__(Config(secret=SECRET))
        self.opened = threading.Event()
        self.closed = threading.Event()

    def _open(self) -> None:
        time.sleep(0.3)
        self.opened.set()

    def _frames(self):  # type: ignore[no-untyped-def]
        yield JPEG

    def _close(self) -> None:
        self.closed.set()


def test_a_camera_that_hangs_while_opening_is_given_up_on() -> None:
    camera = StuckCamera()
    frames: list[bytes] = []
    with pytest.raises(CameraError, match="did not open"):
        start_with_timeout(camera, frames.append, lambda error: None, timeout=0.05)
    assert camera.opened.wait(2)  # the late open finishes...
    assert camera.closed.wait(2)  # ...and closes the camera again
    assert frames == []


def test_config_needs_only_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("STREAM_SERVER", "STREAM_NAME", "STREAM_SOURCE", "STREAM_DEVICE", "STREAM_SIZE", "STREAM_FPS", "STREAM_QUALITY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("STREAM_SECRET", SECRET)
    config, _ = load([])
    assert config.secret == SECRET
    assert config.url == f"wss://nocroft.se/api/devices/camera?name={default_name()}"
    assert (config.width, config.height, config.fps) == (640, 480, 10)

    monkeypatch.delenv("STREAM_SECRET")
    with pytest.raises(ConfigError, match="STREAM_SECRET"):
        load([])
    load(["--snapshot", "x.jpg"])  # a local snapshot needs no secret


def test_config_details() -> None:
    assert Config(secret=SECRET, server="http://localhost:8080", name="a").url == "ws://localhost:8080/api/devices/camera?name=a"
    assert Config(secret=SECRET, server="example.org", name="a").url.startswith("wss://example.org/")
    with pytest.raises(ConfigError):
        Config(secret=SECRET, server="ftp://example.org").url
    assert parse_size("1280x720") == (1280, 720)
    assert parse_size("641X481") == (640, 480)
    for bad in ("640", "0x0", "axb"):
        with pytest.raises(ConfigError):
            parse_size(bad)
    for argv in (["--name", "bad name"], ["--fps", "0"], ["--quality", "101"]):
        with pytest.raises(ConfigError):
            load(["--secret", SECRET, *argv])


def test_frame_helpers() -> None:
    assert fit_inside(1280, 720, 640, 480) == (640, 360)
    assert fit_inside(640, 480, 640, 480) == (640, 480)
    assert fit_inside(320, 240, 640, 480) == (320, 240)  # never scaled up

    pacer = Pacer(fps=20)
    kept = 0
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        kept += pacer.due()
        time.sleep(0.002)
    assert 8 <= kept <= 12


def test_test_pattern_produces_real_jpegs() -> None:
    source = create(Config(secret=SECRET, source="test", width=320, height=240, fps=30))
    frames: list[bytes] = []
    start_with_timeout(source, frames.append, lambda error: None)
    time.sleep(0.4)
    source.stop()
    count = len(frames)
    assert 5 <= count <= 16
    assert all(frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9") for frame in frames)
    time.sleep(0.1)
    assert len(frames) == count  # nothing after stop


def test_frames_stamped_by_a_live_camera_are_all_encoded() -> None:
    # A camera stamps its frames in microseconds. Renumbering them without also
    # changing the unit made the encoder see every frame at time zero, and it
    # refused the second one.
    av = load_av()
    encoder = JpegEncoder(640, 480, quality=75)
    for number in range(5):
        frame = av.VideoFrame(640, 480, "uyvy422")
        frame.pts = 1_000_000 + number * 33_333
        frame.time_base = Fraction(1, 1_000_000)
        jpeg = encoder.encode(frame)
        assert jpeg is not None and jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")


def test_jpegs_are_cut_out_of_a_stream_split_anywhere() -> None:
    def jpeg(scan: bytes) -> bytes:
        # A header segment that happens to contain the end marker, then the picture data.
        header = b"\xff\xe0" + (6).to_bytes(2, "big") + b"\xff\xd9ab"
        start_of_scan = b"\xff\xda" + (3).to_bytes(2, "big") + b"\x00"
        return b"\xff\xd8" + header + start_of_scan + scan + b"\xff\xd9"

    pictures = [jpeg(b"first\xff\x00scan"), jpeg(b""), jpeg(b"third" * 100)]
    stream = b"".join(pictures)
    for size in (1, 7, len(stream)):
        chunks = [stream[at : at + size] for at in range(0, len(stream), size)]
        assert list(cut_jpegs(chunks)) == pictures
    assert list(cut_jpegs([stream[:-1]])) == pictures[:2]  # the last one is not complete yet
    with pytest.raises(CameraError):
        list(cut_jpegs([b"not a jpeg at all"]))


def ffmpeg_runs() -> bool:
    if shutil.which("ffmpeg") is None:
        return False
    return subprocess.run(["ffmpeg", "-version"], capture_output=True).returncode == 0


class GeneratedPicture(FfmpegCamera):
    """The ffmpeg source with ffmpeg's own test picture in place of a camera."""

    source: str = "testsrc"

    def _input(self) -> list[str]:
        config = self.config
        size = f"{config.width}x{config.height}"
        return ["-re", "-f", "lavfi", "-i", f"{self.source}=size={size}:rate={config.fps}"]


def test_the_ffmpeg_source_is_chosen_by_name() -> None:
    assert isinstance(create(Config(secret=SECRET, source="ffmpeg")), FfmpegCamera)


def test_auto_falls_back_to_ffmpeg_only_when_pyav_cannot_be_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = {"ffmpeg": "/usr/bin/ffmpeg"}
    monkeypatch.setattr(shutil, "which", lambda program: installed.get(program))
    monkeypatch.setattr(sys, "platform", "linux")
    assert usb_kind() == "usb"  # PyAV works here

    monkeypatch.setitem(sys.modules, "av", None)  # makes "import av" fail
    assert usb_kind() == "ffmpeg"
    monkeypatch.setattr(sys, "platform", "darwin")
    assert usb_kind() == "usb"  # the ffmpeg source is Linux only
    monkeypatch.setattr(sys, "platform", "linux")
    installed.clear()
    assert usb_kind() == "usb"  # no ffmpeg either: left to PyAV's install hint


@pytest.mark.skipif(not ffmpeg_runs(), reason="needs a working ffmpeg program")
def test_the_ffmpeg_source_delivers_jpegs_and_stops_cleanly() -> None:
    av = load_av()
    frames: list[bytes] = []
    failures: list[Exception] = []
    camera = GeneratedPicture(Config(secret=SECRET, source="ffmpeg", width=320, height=240, fps=20))
    for _ in range(2):  # the second round is a restart, as for the next viewer
        frames.clear()
        start_with_timeout(camera, frames.append, failures.append)
        deadline = time.monotonic() + 10
        while len(frames) < 5 and time.monotonic() < deadline:
            time.sleep(0.05)
        process = camera._process
        camera.stop()
        assert len(frames) >= 5 and failures == []
        assert process is not None and process.poll() is not None  # ffmpeg is gone
        with av.open(io.BytesIO(frames[-1]), format="mjpeg") as container:
            picture = next(container.decode(video=0))
        assert (picture.width, picture.height) == (320, 240)


@pytest.mark.skipif(not ffmpeg_runs(), reason="needs a working ffmpeg program")
def test_the_ffmpeg_source_reports_why_the_camera_did_not_open() -> None:
    failures: list[Exception] = []
    camera = GeneratedPicture(Config(secret=SECRET, source="ffmpeg"))
    camera.source = "no-such-picture"
    start_with_timeout(camera, lambda frame: None, failures.append)
    deadline = time.monotonic() + 10
    while not failures and time.monotonic() < deadline:
        time.sleep(0.05)
    camera.stop()
    assert len(failures) == 1 and "ffmpeg could not read the camera" in str(failures[0])
