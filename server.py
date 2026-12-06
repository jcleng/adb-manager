#!/usr/bin/env python3
"""ADB Manager — a local web dashboard for managing adb devices and driving
Android/redroid screens from the browser.

Design mirrors the Waydroid Manager dashboard: a single-file stdlib HTTP server,
a token-guarded JSON API, and a zero-build HTML/JS front end. No dependencies.

Run:
    python3 server.py                     # http://127.0.0.1:8770
    python3 server.py --host 0.0.0.0 --port 8770 --token mysecret

Security model
  * A per-launch token (or --token / ADBMAN_TOKEN) is required for every /api
    call, sent as `X-Token`. The token is printed on startup and injected into
    the page so the browser can use it.
  * Optional --auth "user:pass" enables HTTP Basic auth for the whole site,
    which is what you want when binding to 0.0.0.0 / behind a reverse proxy.
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import adbman

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
INDEX = STATIC / "index.html"
SERIAL_RE = re.compile(r"[A-Za-z0-9._:\[\]-]{1,64}")
SHOT_TTL = 0.45          # seconds a screenshot stays cached (~2 fps per device)
INFO_TTL = 6.0           # device health cache


# --------------------------------------------------------------------------
# State / caching layer
# --------------------------------------------------------------------------
class FrameHub:
    """One on-device screencap loop per device, fanned out to many viewers.

    Each subscriber gets the latest frame only (latest-wins) so slow clients
    never build a backlog; the producer thread stops when the last viewer leaves.
    """

    def __init__(self, serial: str, max_fps: float = 18.0):
        self.serial = serial
        self.max_fps = max_fps
        self.subs: set["queue.Queue[bytes]"] = set()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.latest: bytes | None = None

    def subscribe(self) -> "queue.Queue[bytes]":
        q: "queue.Queue[bytes]" = queue.Queue(maxsize=1)
        with self.lock:
            self.subs.add(q)
            if self.latest is not None:
                _put_latest(q, self.latest)
            if self.thread is None or not self.thread.is_alive():
                self.stop.clear()
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()
        return q

    def unsubscribe(self, q: "queue.Queue[bytes]") -> None:
        with self.lock:
            self.subs.discard(q)
            if not self.subs:
                self.stop.set()

    def _run(self) -> None:
        try:
            for frame in adbman.screencap_frames(self.serial, stop=self.stop, max_fps=self.max_fps):
                with self.lock:
                    self.latest = frame
                    targets = list(self.subs)
                for q in targets:
                    _put_latest(q, frame)
        except (adbman.AdbError, OSError, subprocess.SubprocessError):
            pass


def _put_latest(q: "queue.Queue[bytes]", frame: bytes) -> None:
    try:
        q.get_nowait()
    except queue.Empty:
        pass
    try:
        q.put_nowait(frame)
    except queue.Full:
        pass


class Manager:
    def __init__(self, token: str, auth: str | None):
        self.token = token
        self.auth = auth
        self._shot: dict[str, tuple[float, bytes | None]] = {}
        self._info: dict[str, tuple[float, dict]] = {}
        self._hubs: dict[str, FrameHub] = {}
        self._lock = threading.Lock()
        self.started = time.time()

    def hub(self, serial: str) -> FrameHub:
        with self._lock:
            hub = self._hubs.get(serial)
            if hub is None:
                hub = FrameHub(serial)
                self._hubs[serial] = hub
            return hub

    # -- device discovery ---------------------------------------------------
    def devices(self) -> list[dict]:
        now = time.time()
        result = []
        for dev in adbman.list_devices():
            serial = dev["serial"]
            entry = dict(dev)
            entry["tcp"] = adbman.is_tcp(serial)
            entry["host"] = adbman.host_of(serial)
            if dev["state"] == "device":
                info = self.info(serial)
                entry["online"] = True
                entry["info"] = info
            else:
                entry["online"] = False
                entry["info"] = {}
            result.append(entry)
        return result

    def info(self, serial: str, force: bool = False) -> dict:
        now = time.time()
        cached = self._info.get(serial)
        if cached and not force and now - cached[0] < INFO_TTL:
            return cached[1]
        try:
            data = adbman.health(serial)
        except (adbman.AdbError, OSError, subprocess.SubprocessError):
            data = {"error": "unreachable"}
        self._info[serial] = (now, data)
        return data

    def invalidate(self, serial: str) -> None:
        self._info.pop(serial, None)
        self._shot.pop(serial, None)

    # -- screenshots --------------------------------------------------------
    def screenshot(self, serial: str, force: bool = False) -> bytes | None:
        now = time.time()
        cached = self._shot.get(serial)
        if cached and not force and now - cached[0] < SHOT_TTL:
            return cached[1]
        data = adbman.screenshot(serial)
        self._shot[serial] = (now, data)
        return data


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "AdbManager"
    protocol_version = "HTTP/1.1"  # required for browser chunked streaming (live video)
    manager: Manager

    # keep the console quiet
    def log_message(self, *_args):
        pass

    # -- helpers ------------------------------------------------------------
    def _deny_basic(self):
        realm = "ADB Manager"
        self.send_response(401)
        self.send_header("WWW-Authenticate", f'Basic realm="{realm}"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def basic_ok(self) -> bool:
        if not self.manager.auth:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
        return secrets.compare_digest(decoded, self.manager.auth)

    def token_ok(self) -> bool:
        supplied = self.headers.get("X-Token", "")
        return secrets.compare_digest(supplied.encode(), self.manager.token.encode())

    def token_ok_query(self, query: dict) -> bool:
        supplied = query.get("token", [""])[0]
        return bool(supplied) and secrets.compare_digest(supplied.encode(), self.manager.token.encode())

    def send(self, status: int, body, content_type="application/json", extra=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        elif body is None:
            body = b""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 8 * 1024 * 1024:
            raise ValueError("request body too large")
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("invalid JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        return value

    def serial_from(self, parts: list[str]) -> str:
        if len(parts) >= 2 and parts[0] == "devices" and SERIAL_RE.fullmatch(parts[1]):
            return parts[1]
        raise ValueError("bad device path")

    # -- routing ------------------------------------------------------------
    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        path = url.path
        query = parse_qs(url.query)

        if not self.basic_ok():
            self._deny_basic()
            return

        # static/index
        if path in ("/", "/index.html"):
            if not INDEX.exists():
                self.send(500, "index.html missing", "text/plain")
                return
            html = INDEX.read_text(encoding="utf-8")
            html = html.replace("__ADBMAN_TOKEN__", self.manager.token)
            csp = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                   "img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self' ws: wss:; "
                   "base-uri 'none'; "
                   "form-action 'none'; frame-ancestors 'none'")
            self.send(200, html, "text/html; charset=utf-8",
                      extra=(("Content-Security-Policy", csp),))
            return

        if path.startswith("/static/"):
            target = (STATIC / path[len("/static/"):]).resolve()
            if STATIC not in target.parents and target != STATIC:
                self.send(404, {"error": "not found"})
                return
            if not target.is_file():
                self.send(404, {"error": "not found"})
                return
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self.send(200, target.read_bytes(), ctype)
            return

        if not path.startswith("/api/"):
            self.send(404, {"error": "not found"})
            return
        # Accept the token from header or ?token= (needed for <img> multipart).
        if not (self.token_ok() or self.token_ok_query(query)):
            self.send(401, {"error": "unauthorized"})
            return

        parts = path[len("/api/"):].split("/")
        try:
            self.route_get(parts, query)
        except ValueError as exc:
            self.send(400, {"error": str(exc)})
        except adbman.AdbError as exc:
            self.send(502, {"error": f"adb: {exc}"})
        except (OSError, subprocess.SubprocessError) as exc:
            self.send(500, {"error": str(exc)})

    def route_get(self, parts: list[str], query: dict):
        m = self.manager
        if parts == ["state"]:
            self.send(200, {"devices": m.devices(), "server_time": int(time.time()),
                            "uptime": int(time.time() - m.started)})
            return
        if parts == ["devices"]:
            self.send(200, {"devices": m.devices()})
            return

        if len(parts) < 2 or parts[0] != "devices" or not SERIAL_RE.fullmatch(parts[1]):
            self.send(404, {"error": "not found"})
            return
        serial = parts[1]
        action = parts[2] if len(parts) > 2 else None

        if action == "screenshot":
            force = query.get("force", ["0"])[0] in ("1", "true")
            data = m.screenshot(serial, force=force)
            if not data:
                self.send(204, b"", "image/png")
                return
            self.send(200, data, "image/png")
            return
        if action == "info":
            self.send(200, m.info(serial, force=True))
            return
        if action == "packages":
            third = query.get("third", ["1"])[0] not in ("0", "false")
            self.send(200, {"packages": adbman.installed_packages(serial, third_party_only=third)})
            return
        if action == "apps":
            self.send(200, self.app_list(serial))
            return
        if action == "stream":
            self.stream_video(serial, query)
            return
        if action == "mjpeg":
            self.stream_mjpeg(serial)
            return
        if action == "touch":
            self.send(404, {"error": "use POST"})
            return
        self.send(404, {"error": "not found"})

    def app_list(self, serial: str) -> dict:
        """Third-party packages with a resolvable launcher label."""
        pkgs = adbman.installed_packages(serial, third_party_only=True)
        return {"apps": [{"package": p} for p in pkgs]}

    # -- live H.264 video stream -------------------------------------------
    def stream_video(self, serial: str, query: dict):
        """Stream a live fragmented-MP4 of the device screen (chunked).

        Pipeline: `screenrecord` (H.264) -> ffmpeg stream-copy remux to fMP4.
        The browser feeds the chunks straight into MediaSource + SourceBuffer,
        which is the same low-latency approach scrcpy-style viewers use. The
        connection is closed when the client navigates away.
        """
        if not shutil.which("ffmpeg"):
            self.send(501, {"error": "ffmpeg not found on server; live stream unavailable"})
            return
        try:
            bit_rate = int(query.get("bit_rate", ["6000000"])[0])
        except ValueError:
            bit_rate = 6_000_000
        bit_rate = max(500_000, min(bit_rate, 30_000_000))
        try:
            frag_ms = int(query.get("frag", ["80"])[0])
        except ValueError:
            frag_ms = 80
        size = query.get("size", [None])[0]

        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")  # disable nginx buffering
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()

        stop = threading.Event()

        def write_chunk(data: bytes):
            self.wfile.write(f"{len(data):X}\r\n".encode())
            self.wfile.write(data)
            self.wfile.write(b"\r\n")
            self.wfile.flush()

        try:
            for chunk in adbman.fmp4_stream(serial, bit_rate=bit_rate, size=size,
                                            frag_ms=frag_ms, stop=stop):
                write_chunk(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            stop.set()
        except (subprocess.SubprocessError, adbman.AdbError):
            pass
        finally:
            stop.set()
            try:
                self.wfile.write(b"0\r\n\r\n")
            except OSError:
                pass
            self.close_connection = True

    # -- live MJPEG (multipart/x-mixed-replace) ------------------------------
    def stream_mjpeg(self, serial: str):
        """Stream the device screen as `multipart/x-mixed-replace` JPEGs/PNGs.

        Browsers render this natively in an `<img>` tag — no JS decoding, no
        fragment alignment issues. One shared on-device screencap loop feeds all
        viewers of a device via a FrameHub (latest-frame-wins).
        """
        hub = self.manager.hub(serial)
        boundary = "adbmframe"
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        q = hub.subscribe()
        try:
            while True:
                try:
                    frame = q.get(timeout=10)
                except queue.Empty:
                    # no new frame for a while: keep the connection alive
                    try:
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                    except OSError:
                        break
                    continue
                header = (f"--{boundary}\r\n"
                          f"Content-Type: image/png\r\n"
                          f"Content-Length: {len(frame)}\r\n\r\n").encode()
                try:
                    self.wfile.write(header)
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break
        finally:
            hub.unsubscribe(q)

    # -- mutations ----------------------------------------------------------
    def do_POST(self):  # noqa: N802
        if not self.basic_ok():
            self._deny_basic()
            return
        url = urlparse(self.path)
        if not url.path.startswith("/api/"):
            self.send(404, {"error": "not found"})
            return
        if not self.token_ok():
            self.send(401, {"error": "unauthorized"})
            return
        parts = url.path[len("/api/"):].split("/")
        try:
            if len(parts) == 3 and parts[0] == "devices" and parts[2] == "install":
                self.upload_apk(parts[1])
                return
            body = self.read_json()
            self.route_post(parts, body)
        except ValueError as exc:
            self.send(400, {"error": str(exc)})
        except adbman.AdbError as exc:
            self.send(502, {"error": f"adb: {exc}"})
        except (OSError, subprocess.SubprocessError) as exc:
            self.send(500, {"error": str(exc)})

    def upload_apk(self, serial: str):
        """Stream a raw application/vnd.android.package-archive body to adb install."""
        if not SERIAL_RE.fullmatch(serial):
            raise ValueError("bad device")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise ValueError("empty upload")
        if length > 512 * 1024 * 1024:
            raise ValueError("APK too large (max 512 MB)")
        remaining = length
        tmp = tempfile.NamedTemporaryFile(prefix="adbman-", suffix=".apk", delete=False)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                tmp.write(chunk)
                remaining -= len(chunk)
            tmp.close()
            result = adbman.install_apk(serial, tmp.name)
            self.manager.invalidate(serial)
            self.send(200, result)
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

    def route_post(self, parts: list[str], body: dict):
        m = self.manager

        if parts == ["connect"]:
            target = str(body.get("target", "")).strip()
            if not adbman.is_tcp(target):
                raise ValueError("target must be host:port")
            self.send(200, adbman.connect(target))
            return
        if parts == ["disconnect"]:
            target = str(body.get("target", "")).strip()
            if not adbman.is_tcp(target):
                raise ValueError("target must be host:port")
            self.send(200, adbman.disconnect(target))
            return
        if parts == ["install"]:
            raise ValueError("use POST /api/devices/<serial>/install with the APK body")

        serial = self.serial_from(parts)
        action = parts[2] if len(parts) > 2 else None
        if not action:
            raise ValueError("missing action")

        if action == "tap":
            adbman.tap(serial, int(body["x"]), int(body["y"]))
        elif action == "swipe":
            adbman.swipe(serial, int(body["x1"]), int(body["y1"]),
                         int(body["x2"]), int(body["y2"]), int(body.get("ms", 300)))
        elif action == "touch":
            # Low-latency raw touch injection for live drag: DOWN/MOVE.../UP.
            ev = str(body.get("event", "")).upper()
            adbman.motion_event(serial, ev, int(body["x"]), int(body["y"]))
        elif action == "key":
            adbman.key(serial, str(body.get("key", "home")))
        elif action == "text":
            adbman.send_text(serial, str(body.get("text", "")))
        elif action == "shell":
            command = str(body.get("command", "")).strip()
            if not command or len(command) > 4000:
                raise ValueError("provide a shell command")
            res = adbman.shell(serial, command, timeout=60)
            self.send(200, {"output": ((res.stdout or "") + (res.stderr or "")).rstrip(),
                            "status": res.returncode})
            return
        elif action == "launch":
            result = adbman.launch_package(serial, str(body.get("package", "")))
            m.invalidate(serial)
            self.send(200, result)
            return
        elif action == "stop":
            adbman.stop_package(serial, str(body.get("package", "")))
            m.invalidate(serial)
            self.send(200, {"ok": True})
            return
        elif action == "uninstall":
            result = adbman.uninstall(serial, str(body.get("package", "")))
            m.invalidate(serial)
            self.send(200, result)
            return
        elif action == "reboot":
            result = adbman.reboot(serial)
            m.invalidate(serial)
            self.send(200, result)
            return
        elif action == "settings":
            self.apply_settings(serial, body)
        elif action == "wake":
            adbman.key(serial, "wakeup")
        elif action == "refresh":
            m.invalidate(serial)
        else:
            raise ValueError(f"unknown action {action!r}")
        m.invalidate(serial)
        self.send(200, {"ok": True, "info": m.info(serial, force=True)})

    def apply_settings(self, serial: str, body: dict):
        if "rotation" in body:
            rotation = int(body["rotation"]) % 4
            adbman.sh(serial, "settings put system accelerometer_rotation 0")
            adbman.sh(serial, f"settings put system user_rotation {rotation}")
        if "brightness" in body:
            level = max(0, min(255, int(body["brightness"])))
            adbman.sh(serial, f"settings put system screen_brightness {level}")
        if "volume" in body:
            vol = max(0, min(15, int(body["volume"])))
            adbman.sh(serial, f"cmd media_session volume --set {vol}")
        if "resolution" in body:
            size = str(body["resolution"]).strip()
            if not re.fullmatch(r"\d{2,5}x\d{2,5}", size):
                raise ValueError("resolution must be WIDTHxHEIGHT")
            adbman.sh(serial, f"wm size {size}")
        if body.get("reset_resolution"):
            adbman.sh(serial, "wm size reset")


# --------------------------------------------------------------------------
# Boot
# --------------------------------------------------------------------------
def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="ADB Manager web dashboard")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8770, help="bind port (default 8770)")
    parser.add_argument("--token", default=os.environ.get("ADBMAN_TOKEN"),
                        help="API token (random if omitted)")
    parser.add_argument("--auth", default=os.environ.get("ADBMAN_AUTH"),
                        help="optional HTTP Basic auth as user:password for the whole site")
    return parser.parse_args(argv)


def _ws_handler_factory(manager):
    """Return an async handler for the WebSocket live-video endpoint."""
    import asyncio

    async def handler(websocket):
        req = getattr(websocket, "request", None)
        path = req.path if req else "/"
        query = parse_qs(urlparse(path).query)
        tok = query.get("token", [""])[0]
        if not secrets.compare_digest(tok.encode(), manager.token.encode()):
            await websocket.close(code=4401)
            return
        m = re.match(r"/stream/([A-Za-z0-9._:\[\]-]{1,64})", path)
        if not m:
            await websocket.close(code=4404)
            return
        serial = m.group(1)
        loop = asyncio.get_running_loop()
        stop = threading.Event()

        def pump():
            try:
                # Send complete Annex-B NAL units one per WS message. The client
                # parses SPS/PPS/slices and feeds WebCodecs (AVCC) — no ffmpeg,
                # no MSE, lowest possible latency.
                for nal in adbman.h264_nal_stream(serial, bit_rate=6_000_000, stop=stop):
                    if stop.is_set():
                        break
                    fut = asyncio.run_coroutine_threadsafe(websocket.send(nal), loop)
                    try:
                        fut.result(timeout=10)
                    except Exception:
                        stop.set()
                        break
            except (adbman.AdbError, subprocess.SubprocessError, OSError):
                pass
            finally:
                stop.set()

        threading.Thread(target=pump, daemon=True).start()
        try:
            async for _ in websocket:
                pass
        except Exception:
            pass
        finally:
            stop.set()

    return handler


def main(argv=None) -> int:
    if not shutil.which("adb"):
        print("adb not found in PATH", file=sys.stderr)
        return 1
    args = parse_args(argv)
    token = args.token or secrets.token_urlsafe(24)
    auth = args.auth.strip() if args.auth else None
    if auth and ":" not in auth:
        print("--auth must look like user:password", file=sys.stderr)
        return 2

    manager = Manager(token, auth)
    Handler.manager = manager

    try:
        httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        print(f"cannot bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1
    httpd.daemon_threads = True

    displayed = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    print(f"ADB Manager listening on http://{displayed}:{args.port}")
    if args.host in ("0.0.0.0", "::") and not auth:
        print("WARNING: bound to all interfaces without --auth; the token is the only gate.",
              file=sys.stderr)
    print(f"token: {token}")
    if auth:
        print(f"basic auth: {auth.split(':', 1)[0]}:****")

    # Optional WebSocket live-video server on port+1 (used by the front end when
    # available; the HTTP /stream endpoint remains as a fallback).
    try:
        import asyncio
        import websockets
        ws_port = args.port + 1

        async def run_ws():
            async with websockets.serve(_ws_handler_factory(manager), args.host, ws_port,
                                        max_size=None):
                print(f"live video (ws) on ws://{displayed}:{ws_port}")
                await asyncio.Future()

        threading.Thread(target=lambda: asyncio.run(run_ws()), daemon=True).start()
    except ImportError:
        print("note: websockets not installed; live video uses HTTP streaming only", file=sys.stderr)
    except OSError as exc:
        print(f"ws port {args.port + 1} unavailable: {exc}", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
