#!/usr/bin/env bash
# Copy the server code to your GPU server and (re)start it there (tmux session "dubler-server").
#   scripts/deploy.sh [all|sync|install|restart|status|logs|stop]     (default: all = sync + restart)
# Target: DUBLER_SSH_HOST (e.g. a Host alias from ~/.ssh/config) and DUBLER_REMOTE_HOME (default: ~/dubler
# on the server), from ~/.config/dubler/dubler.env or the environment. SSH key auth only.
# Also forwarded: DUBLER_REMOTE_PORT (server port), DUBLER_LLM_URL, DUBLER_LLM_MODEL, DUBLER_LLM_CONTAINER.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CONF="${DUBLER_CONFIG:-$HOME/.config/dubler/dubler.env}"
# shellcheck disable=SC1090
if [ -f "$CONF" ]; then set -a; . "$CONF"; set +a; fi
HOST="${DUBLER_SSH_HOST:?set DUBLER_SSH_HOST (user@host or a ~/.ssh/config alias)}"
D="${DUBLER_REMOTE_HOME:-dubler}"   # relative = under the remote user's home
ENGINE="${DUBLER_TTS_ENGINE:-f5ru}"
q() { printf '%q' "$1"; }
DQ="$(q "$D")"
# Settings from this Mac's dubler.env go to the server on every call; the server's own copy is not read
# (DUBLER_CONFIG=/dev/null), so one file on the Mac is the only place to change them.
REMOTE_ENV="DUBLER_CONFIG=/dev/null DUBLER_HOME=\$(cd ~ && mkdir -p $DQ && cd $DQ && pwd)"
REMOTE_ENV="$REMOTE_ENV DUBLER_TTS_ENGINE=$(q "$ENGINE") DUBLER_PORT=$(q "${DUBLER_REMOTE_PORT:-8765}")"
for v in DUBLER_LLM_URL DUBLER_LLM_MODEL DUBLER_LLM_CONTAINER; do
  eval "val=\${$v:-}"
  if [ -n "$val" ]; then REMOTE_ENV="$REMOTE_ENV $v=$(q "$val")"; fi
done

sync() {
  ssh "$HOST" "mkdir -p $DQ/app"
  rsync -az --delete --exclude '__pycache__' "$ROOT/server/" "$HOST:$DQ/app/server/"
  rsync -az --delete --exclude '__pycache__' "$ROOT/scripts/" "$HOST:$DQ/app/scripts/"
  echo "synced → $HOST:$D/app"
}

case "${1:-all}" in
  sync) sync ;;
  install) sync; ssh "$HOST" "$REMOTE_ENV bash $DQ/app/scripts/install_server.sh" ;;
  restart) ssh "$HOST" "$REMOTE_ENV bash $DQ/app/scripts/gpu_server.sh restart" ;;
  status) ssh "$HOST" "$REMOTE_ENV bash $DQ/app/scripts/gpu_server.sh status" ;;
  logs) ssh "$HOST" "tail -n $(q "${2:-80}") $DQ/logs/server.log" ;;
  stop) ssh "$HOST" "$REMOTE_ENV bash $DQ/app/scripts/gpu_server.sh stop" ;;
  all) sync; ssh "$HOST" "$REMOTE_ENV bash $DQ/app/scripts/gpu_server.sh restart" ;;
  *) echo "usage: $0 [all|sync|install|restart|status|logs|stop]"; exit 2 ;;
esac
