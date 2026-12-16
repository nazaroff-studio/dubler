#!/usr/bin/env bash
# Runs ON the GPU server. Starts the Dubler API on 127.0.0.1:${DUBLER_PORT:-8765} in tmux; the API spawns the TTS worker.
# The port is bound to localhost only: the Mac reaches it through the helper's SSH tunnel, nothing is exposed.
#   scripts/gpu_server.sh start|stop|restart|status
# Optional /etc or ~/.config/dubler/dubler.env: DUBLER_HOME, DUBLER_LLM_URL, DUBLER_LLM_MODEL, DUBLER_LLM_CONTAINER.
set -euo pipefail
CONF="${DUBLER_CONFIG:-$HOME/.config/dubler/dubler.env}"
# shellcheck disable=SC1090
if [ -f "$CONF" ]; then set -a; . "$CONF"; set +a; fi
D="${DUBLER_HOME:-$HOME/dubler}"
ENGINE="${DUBLER_TTS_ENGINE:-f5ru}"
PORT="${DUBLER_PORT:-8765}"
S=dubler-server
mkdir -p "$D/logs" "$D/tmp"

envs() {
  local v
  for v in "DUBLER_HOME=$D" "HF_HOME=$D/hf" "TMPDIR=$D/tmp" "PYTHONPATH=$D/app/server" \
           "DUBLER_HOST=127.0.0.1" "DUBLER_PORT=$PORT" "DUBLER_TTS_ENGINE=$ENGINE" \
           "DUBLER_TTS_PYTHON=$D/venvs/tts-$ENGINE/bin/python" "DUBLER_TTS_URL=http://127.0.0.1:8771" \
           "DUBLER_LLM_URL=${DUBLER_LLM_URL:-http://127.0.0.1:11434}" \
           "DUBLER_LLM_MODEL=${DUBLER_LLM_MODEL:-gemma4:12b-it-qat}" "DUBLER_LLM_CONTAINER=${DUBLER_LLM_CONTAINER:-}"; do
    printf 'export %s=%q\n' "${v%%=*}" "${v#*=}"
  done
}

start() {
  tmux has-session -t "$S" 2>/dev/null && { echo "already running"; return; }
  envs > "$D/app/env.sh"
  local dq; dq="$(printf '%q' "$D")"
  tmux new-session -d -s "$S" "source $dq/app/env.sh; cd $dq/app/server; $dq/venv/bin/python -m dubler.app 2>&1 | tee -a $dq/logs/server.log"
  echo "started $S (engine=$ENGINE, port=$PORT)"
}

stop() {
  tmux kill-session -t "$S" 2>/dev/null || true
  pkill -f "dubler.tts.worker" 2>/dev/null || true
  echo "stopped"
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; sleep 2; start ;;
  status) tmux has-session -t "$S" 2>/dev/null && echo "running" || echo "not running"
          curl -s -m 5 "127.0.0.1:$PORT/api/health" || true; echo ;;
  *) echo "usage: $0 start|stop|restart|status"; exit 2 ;;
esac
