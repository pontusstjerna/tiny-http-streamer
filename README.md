# tiny-http-streamer

Pushes a camera to a [nocroft-backend](https://github.com/pontusstjerna/nocroft-backend)
server as JPEG frames over one outbound connection. The only thing it needs is
the server's stream secret.

It replaces tiny-webrtc-streamer. There is no WebRTC, TURN or MQTT involved.

## Quick start

```sh
git clone git@github.com:pontusstjerna/tiny-http-streamer.git
cd tiny-http-streamer
```

**Raspberry Pi with a camera module** (uses the hardware JPEG encoder):

```sh
sudo apt install python3-picamera2
python3 -m venv --system-site-packages .venv
.venv/bin/pip install .
```

**USB camera on Linux or a Mac:**

```sh
python3 -m venv .venv
.venv/bin/pip install ".[usb]"
```

**USB camera on Linux where PyAV will not install:** see
[USB cameras without PyAV](#usb-cameras-without-pyav).

Then give it the secret and run it:

```sh
echo "STREAM_SECRET=<the server's STREAM_SECRET>" > .env && chmod 600 .env
.venv/bin/tiny-http-streamer
```

The camera shows up on the site under this machine's hostname. It stays
closed until someone opens it there.

Python 3.11 or newer is required. Windows is not supported yet.

## USB cameras without PyAV

PyAV comes as a ready-made package for most systems, but not all. On an old
Raspberry Pi OS, or with a Python that the packages were not built for,
`pip install ".[usb]"` tries to build it and fails, or it installs and then
cannot load. On Linux the streamer can read the camera with the `ffmpeg`
program instead:

```sh
sudo apt install ffmpeg
python3 -m venv .venv
.venv/bin/pip install .
```

Note the plain `pip install .`, without `[usb]`. Then run it as usual:

```sh
.venv/bin/tiny-http-streamer
```

With `--source auto`, the default, ffmpeg is used whenever PyAV cannot be
loaded and the `ffmpeg` program is installed. The log says so at startup:

```
14:16:11 INFO PyAV cannot be loaded (No module named 'av'). Using the ffmpeg program instead.
14:16:11 INFO Camera: USB camera (ffmpeg), 640x480 at 10 fps, quality 75.
```

To use ffmpeg even though PyAV works, pass `--source ffmpeg` or put
`STREAM_SOURCE=ffmpeg` in `.env`. `--device`, `--size`, `--fps` and
`--quality` work as with any other source, and `--snapshot test.jpg` is the
quick way to check that the camera opens.

Two things differ from the PyAV source:

- ffmpeg encodes every frame, also when the camera delivers JPEG itself. On a
  Pi Zero, lower `--fps` or `--size` if the CPU cannot keep up.
- If the camera cannot be opened, the log shows ffmpeg's own error message.

## Check a camera without the server

```sh
.venv/bin/tiny-http-streamer --snapshot test.jpg
```

Saves one frame and exits. Add `--source test` to use a generated test
picture instead of a real camera, which is also a way to try the connection
to the server from a machine without a camera.

## Settings

Everything except the secret is optional. Each can be a flag or an
environment variable (also read from `.env` in the working directory).

| Flag | Environment | Default | |
|---|---|---|---|
| `--secret` | `STREAM_SECRET` | required | The server's stream secret. Prefer the environment: a flag is visible in the process list. |
| `--server` | `STREAM_SERVER` | `https://nocroft.se` | Server address. |
| `--name` | `STREAM_NAME` | hostname | Name shown on the site. Must be unique per camera. |
| `--source` | `STREAM_SOURCE` | `auto` | `auto`, `picamera`, `usb`, `ffmpeg` or `test`. Auto picks a Pi camera module if there is one, otherwise USB: with PyAV if it loads, else with the `ffmpeg` program. |
| `--device` | `STREAM_DEVICE` | first USB camera | For example `/dev/video2` on Linux or `1` on a Mac. |
| `--size` | `STREAM_SIZE` | `640x480` | Frame size. A camera that cannot deliver it is scaled down to fit. |
| `--fps` | `STREAM_FPS` | `10` | Frames per second. |
| `--quality` | `STREAM_QUALITY` | `75` | JPEG quality, 1 to 100. |

Bandwidth at the defaults is about 1.5 Mbit/s while someone is watching at
full rate (measured with the test pattern; real scenes vary), and nothing
while nobody is.

## When the camera runs

The streamer holds one idle connection to the server with the camera closed.

- The server sends `start` when the first viewer opens the stream.
- The server sends `heartbeat` every 30 seconds while anyone is watching.
- The server sends `stop` a few seconds after the last viewer leaves.

The camera also closes by itself if the connection drops or no heartbeat has
arrived for 5 minutes. The connection is re-established automatically, with
a pause that grows to at most 30 seconds.

If the server refuses the secret, the streamer exits with code 78 instead of
retrying.

## Run it at boot

`tiny-http-streamer.service` is a systemd template. The steps are in the
comment at the top of the file.

## Platform notes

- **Raspberry Pi camera module:** written against the picamera2 API but not yet run on a Pi.
- **USB on Linux:** cameras that deliver JPEG are passed through without re-encoding. Not yet run on Linux hardware.
- **USB through ffmpeg:** Linux only. Run with a generated picture only, not yet with a real camera.
- **Mac:** the terminal needs camera permission (System Settings > Privacy & Security > Camera). Without it the camera fails to open after 20 seconds.

## Protocol

For anyone writing another client, for example on a microcontroller:

1. Open a WebSocket to `wss://<server>/api/devices/camera?name=<name>` with the header `Authorization: Bearer <STREAM_SECRET>`.
2. Receive JSON text messages: `{"type": "start"}`, `{"type": "heartbeat"}`, `{"type": "stop"}`.
3. While started, send each frame as one binary message holding a complete JPEG.
4. Optionally report a problem as `{"type": "error", "message": "..."}`.

The server closes with code 4409 if the name is already connected.

## Development

```sh
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
```
