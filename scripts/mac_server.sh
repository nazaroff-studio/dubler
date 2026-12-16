#!/usr/bin/env bash
# Run the Dubler server directly on this Mac (DUBLER_BACKEND=local): 127.0.0.1:18765, no GPU server, no ssh.
# Apple Silicon: TTS on the GPU through Metal (MPS), ASR on the CPU (int8), translation in Ollama (Metal).
# Expect the fans and ~15 GB of RAM in use while a video is being dubbed; the server idles quietly otherwise.
#   scripts/mac_server.sh start [--no-wait]|stop|restart|status|logs
# First time: scripts/install_server.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CONF="${DUBLER_CONFIG:-$HOME/.config/dubler/dubler.env}"
# shellcheck disable=SC1090
if [ -f "$CONF" ]; then set -a; . "$CONF"; set +a; fi
B="${DUBLER_HOME:-$HOME/.dubler}"
PORT="${DUBLER_TUNNEL_PORT:-18765}"
PIDF="$B/server.pid"
LOG="$B/logs/server.log"
mkdir -p "$B/logs" "$B/tmp"

running() { [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; }

start() {
  if running; then echo "running (pid $(cat "$PIDF"))"; return; fi
  [ -x "$B/venv/bin/python" ] || { echo "not installed: run scripts/install_server.sh"; exit 1; }
  if ! curl -s -m 2 "${DUBLER_LLM_URL:-http://127.0.0.1:11434}/api/tags" >/dev/null; then
    open -ga Ollama 2>/dev/null || (command -v ollama >/dev/null && nohup ollama serve >>"$B/logs/ollama.log" 2>&1 &)
  fi
  (
    export DUBLER_HOME="$B" HF_HOME="$B/hf" TMPDIR="$B/tmp" PYTHONPATH="$ROOT/server"
    export DUBLER_HOST=127.0.0.1 DUBLER_PORT="$PORT"
    export DUBLER_TTS_ENGINE="${DUBLER_TTS_ENGINE:-f5ru}" DUBLER_TTS_PYTHON="$B/venvs/tts-${DUBLER_TTS_ENGINE:-f5ru}/bin/python"
    export DUBLER_TTS_URL="${DUBLER_TTS_URL:-http://127.0.0.1:8771}" DUBLER_TTS_DEVICE="${DUBLER_TTS_DEVICE:-auto}"
    export DUBLER_LLM_URL="${DUBLER_LLM_URL:-http://127.0.0.1:11434}" DUBLER_LLM_MODEL="${DUBLER_LLM_MODEL:-gemma4:12b-it-qat}"
    export PYTORCH_ENABLE_MPS_FALLBACK=1 PYTHONDONTWRITEBYTECODE=1
    cd "$ROOT/server"
    nohup "$B/venv/bin/python" -m dubler.app >>"$LOG" 2>&1 &
    echo $! > "$PIDF"
  )
  if [ "${1:-}" = "--no-wait" ]; then echo "starting (pid $(cat "$PIDF")), log $LOG"; return; fi
  for _ in $(seq 1 120); do
    curl -s -m 2 "127.0.0.1:$PORT/api/health" >/dev/null && { echo "started on 127.0.0.1:$PORT (pid $(cat "$PIDF"))"; return; }
    running || { echo "server exited, see $LOG"; tail -n 20 "$LOG"; exit 1; }
    sleep 5
  done
  echo "still starting (first start downloads ~6 GB of weights), see $LOG"
}

stop() {
  if running; then kill "$(cat "$PIDF")" 2>/dev/null || true; fi
  pkill -f "dubler.tts.worker" 2>/dev/null || true
  rm -f "$PIDF"; echo "stopped"
}

case "${1:-status}" in
  start) start "${2:-}" ;;
  stop) stop ;;
  restart) stop; sleep 2; start ;;
  status) running && echo "running (pid $(cat "$PIDF"))" || echo "not running"
          curl -s -m 3 "127.0.0.1:$PORT/api/health" || true; echo ;;
  logs) tail -n "${2:-80}" "$LOG" ;;
  *) echo "usage: $0 start|stop|restart|status|logs"; exit 2 ;;
esac
