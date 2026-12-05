"""adb helpers for the ADB Manager dashboard.

Thin, dependency-free wrapper around the `adb` CLI. Every call is bounded by a
timeout so a wedged device can never freeze the web server.
"""

from __future__ import annotations

import re
import subprocess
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
    _run(["shell", f"input tap {int(x)} {int(y)}"], serial=serial, timeout=timeout)


def swipe(serial: str, x1: int, y1: int, x2: int, y2: int, ms: int = 300,
          timeout: float = 15) -> None:
    ms = max(30, min(ms, 5000))
    _run(["shell", f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}"],
         serial=serial, timeout=timeout)


def key(serial: str, name: str, timeout: float = 10) -> str:
    code = KEYS.get(name.lower(), name.upper())
    if not re.fullmatch(r"KEYCODE_[A-Z0-9_]+|\d+", code):
        raise ValueError(f"unknown key {name!r}")
    res = _run(["shell", f"input keyevent {code}"], serial=serial, timeout=timeout)
    return code


def send_text(serial: str, text: str, timeout: float = 15) -> None:
    # `input text` wants %s for spaces and no shell metachars. Escape conservatively.
    safe = text.replace("%", "\\%").replace(" ", "%s")
    safe = re.sub(r"[^A-Za-z0-9%s_.@,:/+#*()!?'\-]", "", safe)
    if safe:
        _run(["shell", f"input text {safe}"], serial=serial, timeout=timeout)


# ------------------------------------------------------------- screenshot
def screenshot(serial: str, timeout: float = 12) -> bytes | None:
    try:
        res = _run(["exec-out", "screencap", "-p"], serial=serial, timeout=timeout, text=False)
    except (OSError, subprocess.SubprocessError):
        return None
    data = res.stdout or b""
    return data if data.startswith(b"\x89PNG") else None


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
