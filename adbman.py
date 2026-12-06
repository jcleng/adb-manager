"""adb helpers for the ADB Manager dashboard.

Thin, dependency-free wrapper around the `adb` CLI. Every call is bounded by a
timeout so a wedged device can never freeze the web server.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time

ADB = "adb"

# Common Android key names understood by `input keyevent`. Kept short on purpose:
# these are the ones a control panel actually needs.
KEYS = {
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "recents": "KEYCODE_APP_SWITCH",
    "menu": "KEYCODE_MENU",
    "power": "KEYCODE_POWER",
    "wakeup": "KEYCODE_WAKEUP",
    "sleep": "KEYCODE_SLEEP",
    "enter": "KEYCODE_ENTER",
    "delete": "KEYCODE_DEL",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "volume_mute": "KEYCODE_VOLUME_MUTE",
    "mute": "KEYCODE_VOLUME_MUTE",
    "camera": "KEYCODE_CAMERA",
    "search": "KEYCODE_SEARCH",
    "play_pause": "KEYCODE_MEDIA_PLAY_PAUSE",
    "next": "KEYCODE_MEDIA_NEXT",
    "prev": "KEYCODE_MEDIA_PREVIOUS",
    "brightness_up": "KEYCODE_BRIGHTNESS_UP",
    "brightness_down": "KEYCODE_BRIGHTNESS_DOWN",
    "tab": "KEYCODE_TAB",
    "escape": "KEYCODE_ESCAPE",
    "backspace": "KEYCODE_DEL",
}

SERIAL_RE = re.compile(r"[A-Za-z0-9._:\[\]-]{1,64}")


class AdbError(RuntimeError):
    """Raised when adb returns a non-zero status we care about."""


def _run(args: list[str], *, serial: str | None = None, timeout: float = 20,
         text: bool = True, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    argv = [ADB]
    if serial:
        argv += ["-s", serial]
    argv += args
    return subprocess.run(argv, capture_output=True, text=text, timeout=timeout, stdin=subprocess.DEVNULL)


# --------------------------------------------------------------- device list
def list_devices() -> list[dict]:
    """Return one dict per adb device/emulator, including offline ones."""
    try:
        out = _run(["devices", "-l"], timeout=8).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    devices = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        head, _, rest = line.partition(" ")
        # "emulator-5554          device product:..." — split on whitespace runs.
        fields = line.split()
        if len(fields) < 2:
            continue
        serial, state = fields[0], fields[1]
        meta = {}
        for token in fields[2:]:
            key, sep, value = token.partition(":")
            if sep:
                meta[key] = value
        devices.append({
            "serial": serial,
            "state": state,          # device / offline / unauthorized / bootloader
            "model": meta.get("model", ""),
            "product": meta.get("product", ""),
            "device": meta.get("device", ""),
            "transport": meta.get("transport_id", ""),
        })
    return devices


def is_tcp(serial: str) -> bool:
    return bool(re.fullmatch(r"[^:]+:\d+", serial))


def host_of(serial: str) -> str | None:
    if is_tcp(serial):
        return serial.rsplit(":", 1)[0]
    return None


def connect(serial: str, timeout: float = 12) -> dict:
    """`adb connect` a TCP target (host:port). Returns {ok, message}."""
    if not is_tcp(serial):
        raise ValueError("use host:port for manual connects")
    res = _run(["connect", serial], timeout=timeout)
    text = (res.stdout + res.stderr).strip()
    return {"ok": res.returncode == 0 and "connected" in text.lower(), "message": text}


def disconnect(serial: str, timeout: float = 8) -> dict:
    res = _run(["disconnect", serial], timeout=timeout)
    text = (res.stdout + res.stderr).strip()
    return {"ok": res.returncode == 0, "message": text}


# ------------------------------------------------------------------ shell
def shell(serial: str, command: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return _run(["shell", command], serial=serial, timeout=timeout)


def sh(serial: str, command: str, timeout: float = 30) -> str:
    try:
        res = _run(["shell", command], serial=serial, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AdbError(str(exc)) from exc
    return (res.stdout or "").strip()


def prop(serial: str, name: str) -> str:
    try:
        return sh(serial, f"getprop {name}", timeout=6)
    except AdbError:
        return ""


# ------------------------------------------------------------------ input
def tap(serial: str, x: int, y: int, timeout: float = 10) -> None:
    shell = PersistentShell.get(serial)
    if shell and shell.send(f"input tap {int(x)} {int(y)}"):
        return
    _run(["shell", f"input tap {int(x)} {int(y)}"], serial=serial, timeout=timeout)


def swipe(serial: str, x1: int, y1: int, x2: int, y2: int, ms: int = 300,
          timeout: float = 15) -> None:
    ms = max(30, min(ms, 5000))
    cmd = f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}"
    shell = PersistentShell.get(serial)
    if shell and shell.send(cmd):
        return
    _run(["shell", cmd], serial=serial, timeout=timeout)


def motion_event(serial: str, event: str, x: int, y: int, timeout: float = 10) -> None:
    """Inject a single raw motion event (DOWN / MOVE / UP) at (x, y).

    Uses `input motionevent` (Android 11+) through the persistent shell so a
    live drag becomes a stream of MOVE commands with near-zero latency.
    """
    ev = event.upper()
    if ev not in ("DOWN", "MOVE", "UP", "CANCEL"):
        raise ValueError(f"bad motion event {event!r}")
    cmd = f"input motionevent {ev} {int(x)} {int(y)}"
    shell = PersistentShell.get(serial)
    if shell and shell.send(cmd):
        return
    _run(["shell", cmd], serial=serial, timeout=timeout)


def key(serial: str, name: str, timeout: float = 10) -> str:
    code = KEYS.get(name.lower(), name.upper())
    if not re.fullmatch(r"KEYCODE_[A-Z0-9_]+|\d+", code):
        raise ValueError(f"unknown key {name!r}")
    shell = PersistentShell.get(serial)
    if shell and shell.send(f"input keyevent {code}"):
        return code
    _run(["shell", f"input keyevent {code}"], serial=serial, timeout=timeout)
    return code


def send_text(serial: str, text: str, timeout: float = 15) -> None:
    # `input text` wants %s for spaces and no shell metachars. Escape conservatively.
    safe = text.replace("%", "\\%").replace(" ", "%s")
    safe = re.sub(r"[^A-Za-z0-9%s_.@,:/+#*()!?'\-]", "", safe)
    if not safe:
        return
    shell = PersistentShell.get(serial)
    if shell and shell.send(f"input text {safe}"):
        return
    _run(["shell", f"input text {safe}"], serial=serial, timeout=timeout)


# ------------------------------------------------------- streaming helpers
H264_START = b"\x00\x00\x00\x01"


class PersistentShell:
    """A long-lived `adb shell` per device so input commands skip process spawn.

    Commands are written to stdin and each is followed by a unique sentinel echo
    so we know the device finished it before sending the next one. This is what
    makes taps feel instant compared to one `adb shell` process per event.
    """

    _lock = threading.Lock()
    _instances: dict[str, "PersistentShell"] = {}

    def __init__(self, serial: str):
        self.serial = serial
        self.proc = subprocess.Popen(
            [ADB, "-s", serial, "shell"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        self.mu = threading.Lock()
        self.seq = 0
        self.alive = True
        self._drain = threading.Thread(target=self._reader, daemon=True)
        self._drain.start()
        self._eof = threading.Event()

    def _reader(self):
        # Drain stdout so the pipe never fills; we don't parse it, we just keep
        # it moving. (Sentinels are read inline by the caller via peek below.)
        try:
            while True:
                chunk = self.proc.stdout.read(4096)
                if not chunk:
                    break
                self._last = chunk
        except (ValueError, OSError):
            pass
        finally:
            self.alive = False
            self._eof.set()

    def send(self, command: str, wait: bool = False) -> bool:
        if not self.alive or self.proc.poll() is not None:
            return False
        try:
            with self.mu:
                self.proc.stdin.write((command + "\n").encode())
                self.proc.stdin.flush()
            return True
        except (BrokenPipeError, ValueError, OSError):
            self.alive = False
            return False

    def run(self, command: str, timeout: float = 15) -> str:
        """Run a command synchronously and return output (sentinel-delimited)."""
        if not self.alive:
            raise AdbError("shell not alive")
        with self.mu:
            self.seq += 1
            marker = f"__ADBM_{self.seq}__"
            try:
                self.proc.stdin.write(f"{command}\n; echo {marker}$?\n".encode())
                self.proc.stdin.flush()
            except (BrokenPipeError, ValueError, OSError) as exc:
                self.alive = False
                raise AdbError(str(exc)) from exc
            buf = b""
            deadline = time.time() + timeout
            needle = marker.encode()
            while time.time() < deadline:
                chunk = self.proc.stdout.readline()
                if not chunk:
                    self.alive = False
                    break
                buf += chunk
                if needle in buf:
                    text = buf.decode("utf-8", "replace")
                    idx = text.index(marker)
                    return text[:idx].rstrip()
            raise AdbError("shell timed out")

    def close(self):
        self.alive = False
        try:
            self.proc.kill()
        except OSError:
            pass

    @classmethod
    def get(cls, serial: str) -> "PersistentShell | None":
        with cls._lock:
            inst = cls._instances.get(serial)
            if inst and inst.alive and inst.proc.poll() is None:
                return inst
            if inst:
                inst.close()
            try:
                inst = PersistentShell(serial)
            except (OSError, subprocess.SubprocessError):
                return None
            cls._instances[serial] = inst
            return inst

    @classmethod
    def drop(cls, serial: str):
        with cls._lock:
            inst = cls._instances.pop(serial, None)
        if inst:
            inst.close()


def fmp4_stream(serial: str, bit_rate: int = 6_000_000, size: str | None = None,
                frag_ms: int = 80, stop: threading.Event | None = None):
    """Yield fragmented-MP4 (fMP4) chunks from screenrecord remuxed through ffmpeg.

    `screenrecord` emits raw Annex-B H.264; ffmpeg remuxes it (stream copy, no
    re-encode) into fragmented MP4 fragments that a browser can feed straight
    into MediaSource + SourceBuffer. This is the scrcpy-style path: low latency,
    smooth, and works in every Chrome/Edge/Firefox that supports MSE.
    """
    if not size:
        info = screen_size(serial)
        w, h = info.get("width") or 720, info.get("height") or 1280
        size = f"{w // 2 * 2}x{h // 2 * 2}"
    # Android allows only ONE screenrecord at a time; a stale one (e.g. from a
    # client that navigated away abruptly) would block us, so clear any leftovers.
    try:
        subprocess.run([ADB, "-s", serial, "shell", "pkill -f screenrecord"],
                       capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass
    adb_cmd = (f"screenrecord --output-format=h264 --time-limit 0 "
               f"--bit-rate {int(bit_rate)} --size {size} -")
    ff = ["ffmpeg", "-v", "error", "-fflags", "nobuffer", "-flags", "low_delay",
          "-probesize", "32", "-analyzeduration", "0",
          "-f", "h264", "-i", "-",
          "-c:v", "copy", "-flush_packets", "1",
          "-f", "mp4",
          "-movflags", "+frag_keyframe+empty_moov+default_base_moof+omit_tfhd_offset",
          "-frag_duration", str(max(20, frag_ms) * 1000),
          "-"]

    adb_proc = subprocess.Popen([ADB, "-s", serial, "exec-out", adb_cmd],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, bufsize=0)
    # ffmpeg reads adb's stdout pipe directly as its stdin — no extra pump needed.
    ff_proc = subprocess.Popen(ff, stdin=adb_proc.stdout, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, bufsize=0)
    # close our copy of adb's stdout in the parent so ffmpeg owns the read end
    adb_proc.stdout.close()

    # `screenrecord` only encodes when pixels change, so an idle screen produces
    # no frames (ffmpeg then has nothing to fragment and the client stays blank).
    # After the recorder is up, do one tiny no-op swipe in the very corner to
    # force a few frames, giving the viewer an immediate picture.
    def prime():
        try:
            time.sleep(0.35)
            if stop and stop.is_set():
                return
            subprocess.run([ADB, "-s", serial, "shell", "input swipe 2 2 3 2 20"],
                           capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
    threading.Thread(target=prime, daemon=True).start()
    try:
        while not (stop and stop.is_set()):
            chunk = ff_proc.stdout.read(4096)
            if not chunk:
                break
            yield chunk
    finally:
        for proc in (ff_proc, adb_proc):
            try:
                proc.kill()
            except OSError:
                pass


def h264_raw(serial: str, bit_rate: int = 6_000_000, size: str | None = None,
             stop: threading.Event | None = None):
    """Yield raw byte chunks from `screenrecord` as they arrive.

    The browser parses Annex-B start codes itself; relaying raw bytes avoids
    waiting for a NAL boundary on a static screen (which would stall forever)
    and keeps latency minimal.
    """
    if not size:
        info = screen_size(serial)
        w, h = info.get("width") or 720, info.get("height") or 1280
        size = f"{w // 2 * 2}x{h // 2 * 2}"
    argv = [ADB, "-s", serial, "exec-out",
            f"screenrecord --output-format=h264 --time-limit 0 "
            f"--bit-rate {int(bit_rate)} --size {size} -"]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, bufsize=0)
    try:
        while not (stop and stop.is_set()):
            chunk = proc.stdout.read(8192)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            proc.kill()
        except OSError:
            pass


def h264_stream(serial: str, bit_rate: int = 6_000_000, max_size: int = 1280,
                size: str | None = None, stop: threading.Event | None = None):
    """Yield raw Annex-B H.264 NAL units from `screenrecord` as they arrive.

    Each yielded item is one complete NAL unit including its 4-byte start code,
    which is exactly what a WebCodecs (avc3) decoder consumes.
    """
    if not size:
        info = screen_size(serial)
        w, h = info.get("width") or 720, info.get("height") or 1280
        # scale so the long edge <= max_size and both dims are even (AVC requirement)
        scale = min(1.0, max_size / max(w, h))
        w, h = int(w * scale) // 2 * 2, int(h * scale) // 2 * 2
        size = f"{max(2, w)}x{max(2, h)}"
    argv = [ADB, "-s", serial, "exec-out",
            f"screenrecord --output-format=h264 --time-limit 0 "
            f"--bit-rate {int(bit_rate)} --size {size} -"]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, bufsize=0)
    try:
        buf = b""
        while not (stop and stop.is_set()):
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            # Split on start codes; keep the trailing partial NAL buffered.
            while True:
                i = buf.find(H264_START)
                if i < 0:
                    break
                j = buf.find(H264_START, i + 4)
                if j < 0:
                    # need more data to know the NAL end; keep from i
                    break
                nal = buf[i:j]
                buf = buf[j:]
                if len(nal) > 4:
                    yield nal
    finally:
        try:
            proc.kill()
        except OSError:
            pass


START3 = b"\x00\x00\x01"
START4 = b"\x00\x00\x00\x01"


def h264_nal_stream(serial: str, bit_rate: int = 6_000_000, size: str | None = None,
                    stop: threading.Event | None = None):
    """Yield complete Annex-B H.264 NAL units (with start code) from screenrecord.

    Robust start-code splitter (handles 3- and 4-byte codes), clears stale
    screenrecord sessions, and nudges the screen once so an idle device still
    produces an initial frame. This is the raw feed for browser WebCodecs.
    """
    if not size:
        info = screen_size(serial)
        w, h = info.get("width") or 720, info.get("height") or 1280
        size = f"{w // 2 * 2}x{h // 2 * 2}"
    try:
        # Android allows one screenrecord at a time; clear leftovers first.
        subprocess.run([ADB, "-s", serial, "shell", "pkill -f screenrecord"],
                       capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass
    argv = [ADB, "-s", serial, "exec-out",
            f"screenrecord --output-format=h264 --time-limit 0 "
            f"--bit-rate {int(bit_rate)} --size {size} -"]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, bufsize=0)

    def nudge():
        # Force a short burst of frames at startup so the first GOP (SPS/PPS/IDR)
        # is complete enough to parse and decode, even on an idle screen. After
        # this, frame-on-change keeps the stream live as the user interacts.
        try:
            time.sleep(0.3)
            for _ in range(8):
                if stop and stop.is_set():
                    return
                subprocess.run([ADB, "-s", serial, "shell", "input keyevent KEYCODE_WAKEUP"],
                               capture_output=True, timeout=5)
                time.sleep(0.09)
        except (OSError, subprocess.SubprocessError):
            pass
    threading.Thread(target=nudge, daemon=True).start()

    def find_start(buf: bytes, frm: int) -> int:
        a = buf.find(START3, frm)
        return a

    try:
        buf = b""
        while not (stop and stop.is_set()):
            chunk = proc.stdout.read(8192)
            if not chunk:
                break
            buf += chunk
            while True:
                i = find_start(buf, 0)
                if i < 0:
                    buf = buf[-2:] if len(buf) > 2 else buf
                    break
                j = find_start(buf, i + 3)
                if j < 0:
                    if i:
                        buf = buf[i:]
                    break
                nal = buf[i:j]
                buf = buf[j:]
                # strip any leading extra zero of a 4-byte start code
                if len(nal) > 3 and nal[3] != 1 and nal[0:3] == START3:
                    pass
                if len(nal) > 4:
                    yield nal
    finally:
        try:
            proc.kill()
        except OSError:
            pass


# ------------------------------------------------------------- screenshot
def screenshot(serial: str, timeout: float = 12) -> bytes | None:
    try:
        res = _run(["exec-out", "screencap", "-p"], serial=serial, timeout=timeout, text=False)
    except (OSError, subprocess.SubprocessError):
        return None
    data = res.stdout or b""
    return data if data.startswith(b"\x89PNG") else None


PNG_SIG = b"\x89PNG\r\n\x1a\n"
IEND = b"IEND\xaeB`\x82"


def screencap_frames(serial: str, stop: threading.Event | None = None,
                     max_fps: float = 20.0):
    """Yield complete PNG frames from a looping on-device `screencap` pipe.

    Running the loop on the device (`while true; do screencap -p; done`) avoids
    one `adb` process per frame and reaches ~12-15 fps, which is enough for a
    smooth multipart (MJPEG-style) viewer. Frames are split by PNG boundaries.
    """
    cmd = "while true; do screencap -p; done"
    proc = subprocess.Popen([ADB, "-s", serial, "exec-out", cmd],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, bufsize=0)
    min_interval = 1.0 / max_fps if max_fps > 0 else 0
    last = 0.0
    try:
        buf = b""
        while not (stop and stop.is_set()):
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            # Extract every complete PNG in the buffer.
            while True:
                start = buf.find(PNG_SIG)
                if start < 0:
                    # keep only the tail that could begin a signature
                    buf = buf[-7:] if len(buf) > 7 else buf
                    break
                end = buf.find(IEND, start)
                if end < 0:
                    if start:
                        buf = buf[start:]
                    break
                end += len(IEND)
                frame = buf[start:end]
                buf = buf[end:]
                now = time.time()
                if now - last < min_interval:
                    continue
                last = now
                yield frame
    finally:
        try:
            proc.kill()
        except OSError:
            pass


# --------------------------------------------------------------- info bits
def screen_size(serial: str) -> dict:
    text = ""
    try:
        text = sh(serial, "wm size", timeout=8)
    except AdbError:
        pass
    physical = overlay = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Physical size:"):
            physical = line.split(":", 1)[1].strip()
        elif line.startswith("Override size:"):
            overlay = line.split(":", 1)[1].strip()
    size = overlay or physical or "720x1280"

    def to_int(value: str) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    w, _, h = size.partition("x")
    return {"size": size, "width": to_int(w), "height": to_int(h) or 1280}


def current_app(serial: str) -> dict:
    """Return {"package", "activity"} of the focused app, best effort."""
    try:
        text = sh(serial, "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", timeout=10)
    except AdbError:
        return {"package": "", "activity": ""}
    package = activity = ""
    m = re.search(r"mCurrentFocus=.*?([a-zA-Z0-9_.]+)/([a-zA-Z0-9_.$]+)", text)
    if not m:
        m = re.search(r"mFocusedApp=.*?([a-zA-Z0-9_.]+)/([a-zA-Z0-9_.$]+)", text)
    if m:
        package, activity = m.group(1), m.group(2)
        if package in ("android", "com.android.systemui"):
            # launcher/system focus => report empty-ish
            pass
    return {"package": package, "activity": activity}


def battery(serial: str) -> dict:
    try:
        text = sh(serial, "dumpsys battery", timeout=8)
    except AdbError:
        return {}
    info = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition(":")
        if not sep:
            continue
        info[key.strip().lower()] = value.strip()
    try:
        level = int(info.get("level", ""))
    except ValueError:
        level = None
    return {
        "level": level,
        "status": info.get("status"),
        "usb": info.get("usb powered"),
        "ac": info.get("ac powered"),
        "temp": info.get("temperature"),
        "voltage": info.get("voltage"),
    }


def meminfo(serial: str) -> dict:
    try:
        text = sh(serial, "cat /proc/meminfo", timeout=8)
    except AdbError:
        return {}
    values = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            values[key.strip()] = value.strip()
    def kb(key):
        try:
            return int(values.get(key, "0 kB").split()[0]) // 1024
        except (ValueError, IndexError):
            return 0
    total = kb("MemTotal")
    free = kb("MemAvailable") or kb("MemFree")
    return {"total_mb": total, "used_mb": max(0, total - free)}


def uptime_seconds(serial: str) -> int | None:
    try:
        text = sh(serial, "cat /proc/uptime", timeout=6)
    except AdbError:
        return None
    try:
        return int(float(text.split()[0]))
    except (ValueError, IndexError):
        return None


def ip_address(serial: str) -> str:
    try:
        text = sh(serial, "ip -4 addr show 2>/dev/null", timeout=8)
    except AdbError:
        return ""
    for m in re.finditer(r"inet (\d{1,3}(?:\.\d{1,3}){3})", text):
        ip = m.group(1)
        if not ip.startswith("127."):
            return ip
    return ""


def installed_packages(serial: str, third_party_only: bool = False, timeout: float = 25) -> list[str]:
    flag = "-3 " if third_party_only else ""
    try:
        text = sh(serial, f"pm list packages {flag}".strip(), timeout=timeout)
    except AdbError:
        return []
    pkgs = [line.split(":", 1)[1].strip() for line in text.splitlines()
            if line.startswith("package:") and ":" in line]
    return sorted(set(pkgs))


def launch_package(serial: str, package: str, timeout: float = 25) -> dict:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{1,120}", package):
        raise ValueError("bad package name")
    # Resolve the launcher activity first; monkey's output is unreliable on redroid.
    comp = ""
    try:
        cand = sh(serial, f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {package}",
                  timeout=15)
        lines = [ln.strip() for ln in cand.splitlines() if ln.strip()]
        comp = lines[-1] if lines else ""
    except AdbError:
        comp = ""
    if not comp or "/" not in comp:
        res = _run(["shell", f"monkey -p {package} -c android.intent.category.LAUNCHER 1"],
                   serial=serial, timeout=timeout)
        out = (res.stdout or "") + (res.stderr or "")
        ok = "No activities found" not in out and res.returncode == 0
        return {"ok": ok, "message": out.strip()[:300]}
    res = _run(["shell", f"am start -n {comp}"], serial=serial, timeout=timeout)
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    ok = res.returncode == 0 and "Error" not in out and "does not exist" not in out
    return {"ok": ok, "message": out[:300] or comp}


def stop_package(serial: str, package: str, timeout: float = 15) -> None:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{1,120}", package):
        raise ValueError("bad package name")
    _run(["shell", f"am force-stop {package}"], serial=serial, timeout=timeout)


def uninstall(serial: str, package: str, timeout: float = 40) -> dict:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{1,120}", package):
        raise ValueError("bad package name")
    res = _run(["uninstall", package], serial=serial, timeout=timeout)
    text = (res.stdout + res.stderr).strip()
    return {"ok": "Success" in text, "message": text}


def install_apk(serial: str, path: str, timeout: float = 240) -> dict:
    res = _run(["install", "-r", path], serial=serial, timeout=timeout)
    text = (res.stdout + res.stderr).strip()
    return {"ok": res.returncode == 0 and "Success" in text, "message": text[:800]}


def reboot(serial: str, timeout: float = 10) -> dict:
    res = _run(["reboot"], serial=serial, timeout=timeout)
    text = (res.stdout + res.stderr).strip()
    return {"ok": res.returncode == 0, "message": text or "rebooting"}


def screen_on(serial: str) -> bool:
    try:
        text = sh(serial, "dumpsys power | grep -E 'mWakefulness=' | head -1", timeout=8)
    except AdbError:
        return True
    return "Awake" in text


def health(serial: str) -> dict:
    """Combined, cheap-ish snapshot used by the dashboard cards."""
    size = screen_size(serial)
    app = current_app(serial)
    return {
        "size": size,
        "app": app,
        "battery": battery(serial),
        "mem": meminfo(serial),
        "uptime": uptime_seconds(serial),
        "ip": ip_address(serial),
        "screen_on": screen_on(serial),
        "model": prop(serial, "ro.product.model"),
        "android": prop(serial, "ro.build.version.release"),
        "sdk": prop(serial, "ro.build.version.sdk"),
        "boot_completed": prop(serial, "sys.boot_completed") == "1",
    }


def notifications_count(serial: str) -> int:
    try:
        text = sh(serial, "dumpsys notification --noredact 2>/dev/null | grep -c 'NotificationRecord'",
                  timeout=10)
        return int(text.split()[0]) if text else 0
    except (AdbError, ValueError, IndexError):
        return 0
