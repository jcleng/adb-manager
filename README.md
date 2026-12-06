# ADB Manager

A small, dependency-free web dashboard for managing **adb devices** and driving their screens
from the browser — in the spirit of [waydroid-manager](https://github.com/afzlwtu-2/waydroid-manager),
but targeting anything the Android Debug Bridge can see (redroid containers, emulators, USB phones).

It is built for **managing existing devices** — there is deliberately no container/device creation
step. Point adb at your redroid instances (or `adb connect` them in the UI) and manage them here.

<p align="center">
  <img src="docs/screenshots/dashboard-dark.png" alt="ADB Manager dashboard showing a live redroid device with battery, memory, resolution and uptime" width="100%">
</p>

<p align="center"><sub>Live dashboard — click any card to open the full control drawer.</sub></p>

## 📸 Screenshots

| Control | Apps |
| --- | --- |
| ![Control](docs/screenshots/control.png) | ![Apps](docs/screenshots/apps.png) |
| **Shell** | **System** |
| ![Shell](docs/screenshots/shell.png) | ![System](docs/screenshots/system.png) |

<p align="center"><sub>Light theme:</sub><br>
  <img src="docs/screenshots/dashboard-light.png" alt="ADB Manager light theme" width="100%">
</p>

## Features

| | Feature | What you get |
| --- | --- | --- |
| 🖥️ | **Live dashboard** | Every adb device as a card with a refreshing screen capture plus battery, memory, resolution, uptime, IP and foreground app. |
| 📱 | **Web control** | Click/tap, drag, and **mouse-wheel to scroll** directly on the live screen at ~30 fps (H.264 + WebCodecs), with near-zero input latency via a persistent `adb shell`. Hardware keys, text input and edge gestures too. |
| 📦 | **App management** | List third-party packages, launch / force-stop / uninstall, and drag-drop an `.apk` to install (streams straight to `adb install`). |
| 🛠️ | **Shell** | Run `adb shell` commands with quick snippets (model, packages, battery, network, logcat…). |
| ⚙️ | **System** | Set rotation, override resolution (and reset it), brightness, media volume, reboot. |
| 🔌 | **Connect devices** | Add redroid/emulator endpoints by `host:port` (`adb connect`) without leaving the page. |
| 🎨 | **waydroid-manager look** | Dark-first UI with a light theme, glassy cards, live metrics bars — no build step, no framework. |
| 🔒 | **Local by default** | Binds `127.0.0.1`, token-guarded API, optional HTTP Basic auth for remote/reverse-proxy use. |
| 🐍 | **Zero dependencies** | Pure Python standard library + the `adb` binary. Single-file server, single-file front end. |

## Requirements

- Python 3.11+
- `adb` on your `PATH` (Android platform-tools)
- Devices reachable by adb: redroid containers, `emulator-*`, or USB phones

## Quick start

```sh
# manage devices already known to the local adb server, plus ones you connect in the UI
./run.sh
# => ADB Manager listening on http://127.0.0.1:8770
#    token: <printed, also stored in ./.token>
```

Open the URL. For redroid instances, either:

- start the container publishing adb, then `adb connect 127.0.0.1:5555` (the **Connect** button does this for you), **or**
- let the container register itself with a shared adb server (`ADB_SERVER_SOCKET`) and it shows up automatically.

### Options

```sh
./run.sh --host 0.0.0.0 --port 8770            # expose on the network (add auth!)
./run.sh --auth admin:secret                   # HTTP Basic auth for the whole site
./run.sh --token MyFixedToken                  # fixed API token
# env equivalents: ADBMAN_HOST, ADBMAN_PORT, ADBMAN_TOKEN, ADBMAN_AUTH
```

When binding to all interfaces, always pass `--auth` — the token alone gates the API, but Basic auth
keeps the page itself private.

## How it works

- `adbman.py` — thin, timeout-bounded wrapper around the `adb` CLI. Every helper (device list,
  screenshot, tap/swipe/key, shell, packages, battery/mem, connect) is a small function over
  `subprocess`. Nothing can hang the server: each call has a hard timeout.
- `server.py` — `http.server`-based JSON API. Caches screenshots (~2 fps/device) and device health
  (6 s) so a fast-polling UI doesn't hammer adb. Routes:

  | Method | Path | Purpose |
  | --- | --- | --- |
  | GET | `/api/state` | all devices + live info |
  | GET | `/api/devices/<serial>/screenshot` | single PNG frame (cards / fallback) |
  | GET | `/api/devices/<serial>/mjpeg` | **live screen** as `multipart/x-mixed-replace` |
  | GET | `/api/devices/<serial>/info` | forced health refresh |
  | GET | `/api/devices/<serial>/packages?third=1` | installed packages |
  | POST | `/api/devices/<serial>/{tap,swipe,key,text,shell}` | input / shell |
  | POST | `/api/devices/<serial>/{launch,stop,uninstall,reboot,settings,refresh}` | app & system control |
  | POST | `/api/devices/<serial>/install` | raw APK body → `adb install -r` |
  | POST | `/api/{connect,disconnect}` | `adb connect`/`disconnect` `host:port` |
- `static/index.html` — the whole UI: vanilla JS, polls `/api/state` every 5 s, and shows the live
  screen in the drawer via a native `<img src=…/mjpeg>` (no JS decoding).

### Live screen (scrcpy-style, ~30 fps)

The control drawer streams the device screen as **raw H.264 over WebSocket**, decoded in the browser
with **WebCodecs** to a `<canvas>` — the same approach [ws-scrcpy](https://github.com/NetrisTV/ws-scrcpy)
uses for its WebCodecs player. Measured end-to-end at **~30 fps**.

How it works:

- **Server:** `screenrecord --output-format=h264` (raw Annex-B) → complete NAL units pushed one per
  WebSocket message. No ffmpeg remux, no MSE, minimal latency.
- **Client:** accumulates `SPS` + `PPS` into an `avcC` *description*, configures `VideoDecoder`, then
  decodes **every slice** as an AVCC sample (4-byte length prefix). Decoding each frame (not only
  IDRs) is what gives full frame rate.
- **Touch input:** pointer drags are injected as a live stream of `input motionevent DOWN/MOVE/UP`
  through a **persistent `adb shell`** (one per device), so the finger tracks the cursor at ~0 ms
  send latency instead of one process (and one `swipe` command) per gesture. The **mouse wheel /
  trackpad** scrolls the device on both axes (vertical wheel and trackpad two-finger horizontal
  scroll); notches are coalesced into one proportional swipe, and the dominant axis picks the swipe
  direction.
- **Fallbacks:** if WebCodecs is unavailable (non-secure context / old browser) or the stream stalls,
  it degrades automatically to a shared **MJPEG** (`multipart/x-mixed-replace`) view, and then to
  screenshot polling — the drawer is never blank.
- Each open drawer uses one `screenrecord` session; the MJPEG fallback shares one on-device
  `screencap` loop per device across all viewers.

| Path | Endpoint | Notes |
| --- | --- | --- |
| H.264 / WebCodecs (default) | `ws://host:(port+1)/stream/<serial>?token=…` | ~30 fps, lowest latency |
| MJPEG fallback | `GET /api/devices/<serial>/mjpeg` | native `<img>`, ~10–15 fps |
| Screenshot polling | `GET /api/devices/<serial>/screenshot` | last resort |

### Deep links

The URL fragment can open a specific view directly (handy for bookmarks and screenshots):

```
/#device=emulator-5554                 open a device's control drawer
/#device=emulator-5554&tab=apps        jump to a tab (control | apps | shell | system)
/#device=emulator-5554&tab=shell&cmd=getprop%20ro.product.model   run a shell command once
/?theme=light                          force the light theme (&theme=dark for dark)
```

## Security model

- API calls require the `X-Token` header (injected into the page). A wrong/missing token → `401`.
- Optional `--auth user:pass` adds HTTP Basic auth to the entire site.
- The server sends a strict CSP; static file paths are sandboxed against traversal.
- Designed for a trusted host / private network. Don't expose it to the open internet without
  TLS in front of it (a reverse proxy with Basic auth is the easy path).

## Notes on redroid / emulators

- Screenshots use `adb exec-out screencap -p` (stable PNG on redroid second-generation images).
- App launch resolves the launcher activity via `cmd package resolve-activity` then `am start`,
  because `monkey` output is truncated on some redroid builds.
- Older Android images without `ip`/`cmd media_session` simply report blank values for those fields.
