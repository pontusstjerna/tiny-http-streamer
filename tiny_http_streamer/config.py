"""Settings from command-line flags and the environment. Flags win."""

from __future__ import annotations

import argparse
import os
import re
import socket
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

DEFAULT_SERVER = "https://nocroft.se"
DEVICE_PATH = "/api/devices/camera"
SOURCES = ("auto", "picamera", "usb", "test")
NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


class ConfigError(ValueError):
    """A setting is missing or cannot be used."""


@dataclass(frozen=True)
class Config:
    secret: str
    server: str = DEFAULT_SERVER
    name: str = "camera"
    source: str = "auto"
    device: str | None = None
    width: int = 640
    height: int = 480
    fps: int = 10
    quality: int = 75
    ffmpeg: bool = False
    idle_timeout: float = 300.0

    @property
    def url(self) -> str:
        """The WebSocket address this camera connects to."""
        server = self.server if "://" in self.server else f"https://{self.server}"
        parts = urlsplit(server)
        if parts.scheme not in ("http", "https", "ws", "wss") or not parts.netloc:
            raise ConfigError(f"'{self.server}' is not a server address.")
        scheme = "wss" if parts.scheme in ("https", "wss") else "ws"
        return f"{scheme}://{parts.netloc}{DEVICE_PATH}?name={quote(self.name)}"


def default_name() -> str:
    """This machine's hostname, reduced to characters the server accepts."""
    host = socket.gethostname().split(".")[0]
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", host).lstrip("_.-")[:64]
    return name or "camera"


def parse_size(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)x(\d+)", text.strip().lower())
    if not match:
        raise ConfigError(f"'{text}' is not a size. Use WIDTHxHEIGHT, for example 640x480.")
    width, height = int(match[1]), int(match[2])
    if not (16 <= width <= 4096 and 16 <= height <= 4096):
        raise ConfigError("The size must be between 16x16 and 4096x4096.")
    # JPEG with 4:2:0 colour needs even dimensions.
    return width - width % 2, height - height % 2


def load(argv: list[str] | None = None) -> tuple[Config, argparse.Namespace]:
    """Build the config. Returns it with the parsed flags for the extra options."""
    env = os.environ
    parser = argparse.ArgumentParser(
        prog="tiny-http-streamer",
        description="Push a camera to the server. Only the stream secret is required.",
    )
    parser.add_argument("--secret", default=env.get("STREAM_SECRET"),
                        help="the server's STREAM_SECRET (better set in the environment or .env)")
    parser.add_argument("--server", default=env.get("STREAM_SERVER") or DEFAULT_SERVER,
                        help=f"server address (default {DEFAULT_SERVER})")
    parser.add_argument("--name", default=env.get("STREAM_NAME") or default_name(),
                        help="camera name shown on the site (default: this machine's hostname)")
    parser.add_argument("--source", default=env.get("STREAM_SOURCE") or "auto", choices=SOURCES,
                        help="which camera to use (default auto: Pi camera if present, else USB)")
    parser.add_argument("--ffmpeg", action="store_true",
                        help="read the USB camera with the ffmpeg program, for the rare Linux "
                             "machine where PyAV cannot be installed")
    parser.add_argument("--device", default=env.get("STREAM_DEVICE") or None,
                        help="USB camera to open, e.g. /dev/video2 on Linux or 1 on a Mac")
    parser.add_argument("--size", default=env.get("STREAM_SIZE") or "640x480",
                        help="frame size (default 640x480)")
    parser.add_argument("--fps", default=env.get("STREAM_FPS") or "10",
                        help="frames per second (default 10)")
    parser.add_argument("--quality", default=env.get("STREAM_QUALITY") or "75",
                        help="JPEG quality 1-100 (default 75)")
    parser.add_argument("--snapshot", metavar="FILE",
                        help="save one frame to FILE and exit, without contacting the server")
    parser.add_argument("--verbose", action="store_true", help="log more")
    args = parser.parse_args(argv)

    width, height = parse_size(args.size)
    fps = _whole_number("fps", args.fps, 1, 60)
    quality = _whole_number("quality", args.quality, 1, 100)
    if not NAME_PATTERN.fullmatch(args.name):
        raise ConfigError(
            f"The camera name '{args.name}' is not valid. Use up to 64 letters, digits, "
            "'-', '_' or '.', starting with a letter or digit."
        )
    secret = args.secret or ""
    if not secret and not args.snapshot:
        raise ConfigError(
            "No stream secret. Set STREAM_SECRET in the environment or a .env file "
            "to the server's STREAM_SECRET."
        )

    config = Config(
        secret=secret, server=args.server, name=args.name, source=args.source,
        device=args.device, width=width, height=height, fps=fps, quality=quality,
        ffmpeg=args.ffmpeg,
    )
    config.url  # fail now if the server address is unusable
    return config, args


def _whole_number(label: str, text: str, low: int, high: int) -> int:
    try:
        value = int(text)
    except ValueError:
        raise ConfigError(f"{label} must be a whole number.") from None
    if not low <= value <= high:
        raise ConfigError(f"{label} must be between {low} and {high}.")
    return value
