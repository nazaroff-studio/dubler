#!/usr/bin/env bash
# Install the Dubler server: main venv (ASR + API) and the f5ru TTS venv, under $DUBLER_HOME.
# Runs on a Linux GPU server (NVIDIA, CUDA 12.x) or on an Apple Silicon Mac. Needs uv, ffmpeg, Ollama.
#   DUBLER_HOME=/srv/dubler scripts/install_server.sh        # on the GPU server (after scripts/deploy.sh sync)
#   scripts/install_server.sh                                 # on a Mac: ~/.dubler
# Re-running is safe: existing venvs are updated.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CONF="${DUBLER_CONFIG:-$HOME/.config/dubler/dubler.env}"
# shellcheck disable=SC1090
if [ -f "$CONF" ]; then set -a; . "$CONF"; set +a; fi
B="${DUBLER_HOME:-$HOME/.dubler}"
MODEL="${DUBLER_LLM_MODEL:-gemma4:12b-it-qat}"
mkdir -p "$B"/{venvs,hf,tmp,logs,cache}
export TMPDIR="$B/tmp" HF_HOME="$B/hf" UV_CACHE_DIR="${UV_CACHE_DIR:-$B/cache/uv}"
command -v uv >/dev/null || { echo "uv not found: curl -LsSf https://astral.sh/uv/install.sh | sh"; exit 1; }
command -v ffmpeg >/dev/null || { echo "ffmpeg not found (Mac: brew install ffmpeg; Debian/Ubuntu: apt install ffmpeg)"; exit 1; }

TORCH=()
if [ "$(uname -s)" = "Linux" ]; then
  # Pin the CUDA build of torch: plain `pip install torch` may pull CUDA 13 wheels that an older driver can't run.
  TORCH=(--torch-backend "${DUBLER_TORCH_BACKEND:-cu128}")
fi

echo "== main venv ($B/venv)"
uv venv -q --allow-existing -p 3.11 "$B/venv"
uv pip install -q -p "$B/venv/bin/python" -r "$ROOT/server/requirements.txt"

echo "== TTS venv f5ru ($B/venvs/tts-f5ru)"
COMMON=(fastapi uvicorn soundfile numpy scipy)
uv venv -q --allow-existing -p 3.11 "$B/venvs/tts-f5ru"
uv pip install -q -p "$B/venvs/tts-f5ru/bin/python" ${TORCH[@]+"${TORCH[@]}"} f5-tts ruaccent transformers "${COMMON[@]}"
# ruaccent breaks on transformers 5.x; transformers<5 needs an older datasets.
uv pip install -q -p "$B/venvs/tts-f5ru/bin/python" "transformers<5" "huggingface_hub<1" "datasets<4.4"
if [ "$(uname -s)" = "Linux" ]; then
  # The CUDA torchcodec build wants libnppicc; torchaudio only needs it to read files, the CPU build is enough.
  uv pip install -q -p "$B/venvs/tts-f5ru/bin/python" --reinstall-package torchcodec \
    --index-url https://pypi.org/simple torchcodec==0.11.1 || true
fi

echo "== translation model ($MODEL)"
if command -v ollama >/dev/null && ollama list >/dev/null 2>&1; then
  ollama pull "$MODEL"
else
  echo "Ollama is not running here. Install it (https://ollama.com), start it, then: ollama pull $MODEL"
  echo "If Ollama runs in Docker or on another port, set DUBLER_LLM_URL (default http://127.0.0.1:11434)."
fi
echo "done. Model weights (Whisper, F5-TTS, RUAccent) download on first start into $B/hf (~6 GB)."
