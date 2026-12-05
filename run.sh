#!/usr/bin/env bash
# Launch the ADB Manager web dashboard.
set -euo pipefail
cd "$(dirname "$0")"

HOST="${ADBMAN_HOST:-127.0.0.1}"
PORT="${ADBMAN_PORT:-8770}"
ARGS=(--host "$HOST" --port "$PORT")

# Persist a token across restarts in .token unless one is supplied.
if [[ -z "${ADBMAN_TOKEN:-}" ]]; then
  if [[ -f .token ]]; then
    export ADBMAN_TOKEN="$(cat .token)"
  else
    umask 077
    head -c 24 /dev/urandom | base64 | tr -d '/+=' | head -c 32 > .token
    export ADBMAN_TOKEN="$(cat .token)"
  fi
fi

if command -v adb >/dev/null 2>&1; then
  adb start-server >/dev/null 2>&1 || true
else
  echo "warning: adb not found in PATH" >&2
fi

exec python3 server.py "${ARGS[@]}" "$@"
