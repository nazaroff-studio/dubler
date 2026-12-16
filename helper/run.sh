#!/bin/sh
# Run the Dubler Mac helper (the tray app calls this too).
# Settings: ~/.config/dubler/dubler.env (see config/dubler.env.example), then the environment.
#   DUBLER_BACKEND=remote  helper keeps `ssh -L 18765:127.0.0.1:8765 $DUBLER_SSH_HOST` (GPU server, quiet Mac)
#   DUBLER_BACKEND=local   server runs on this Mac at 127.0.0.1:18765 (scripts/mac_server.sh), no ssh
# Extra args are passed through, e.g. ./run.sh -v
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
CONF="${DUBLER_CONFIG:-$HOME/.config/dubler/dubler.env}"
# shellcheck disable=SC1090
if [ -f "$CONF" ]; then set -a; . "$CONF"; set +a; fi
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
# The helper's own venv with a fresh yt-dlp (YouTube changes often; a stale yt-dlp gets HTTP 403).
# Created on first start, yt-dlp updated at most once a week. DUBLER_HELPER_PYTHON pins another interpreter.
HV="${DUBLER_HELPER_VENV:-${DUBLER_HOME:-$HOME/.dubler}/helper-venv}"
if [ -n "${DUBLER_HELPER_PYTHON:-}" ]; then
  PY="$DUBLER_HELPER_PYTHON"
else
  PY="$HV/bin/python"
  STAMP="$HV/.ytdlp-updated"
  if [ ! -x "$PY" ] || [ -z "$(find "$STAMP" -mtime -7 2>/dev/null)" ]; then
    echo "run.sh: preparing yt-dlp in $HV" >&2
    if command -v uv >/dev/null; then
      { [ -x "$PY" ] || uv venv -q -p 3.11 "$HV"; } && uv pip install -q -U -p "$PY" "yt-dlp[default]" && touch "$STAMP"
    else
      { [ -x "$PY" ] || /usr/bin/env python3 -m venv "$HV"; } && "$PY" -m pip install -q -U "yt-dlp[default]" && touch "$STAMP"
    fi || echo "run.sh: could not update yt-dlp, using what is there" >&2
  fi
  [ -x "$PY" ] || PY="$(command -v python3)"
fi
# YouTube's challenges need a JS runtime: yt-dlp prefers Deno; fall back to Node if that is what you have.
if ! command -v deno >/dev/null && command -v node >/dev/null; then
  export DUBLER_YTDLP_ARGS="${DUBLER_YTDLP_ARGS:---js-runtimes node}"
fi
export DUBLER_SSH_HOST="${DUBLER_SSH_HOST:-}"
# Inside Dubler.app the code is part of the signed bundle: never write .pyc next to it.
export PYTHONDONTWRITEBYTECODE=1
PORT="${DUBLER_TUNNEL_PORT:-18765}"
case "${DUBLER_BACKEND:-remote}" in
  local)
    if [ "${DUBLER_AUTOSTART_SERVER:-1}" = "1" ]; then
      "$ROOT/scripts/mac_server.sh" start --no-wait >/dev/null || echo "run.sh: local server did not start, see scripts/mac_server.sh logs" >&2
    fi
    exec "$PY" "$HERE/dubler_helper.py" --no-tunnel --upstream "http://127.0.0.1:$PORT" "$@" ;;
  remote)
    exec "$PY" "$HERE/dubler_helper.py" "$@" ;;
  *) echo "run.sh: DUBLER_BACKEND must be remote or local" >&2; exit 2 ;;
esac
