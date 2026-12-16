"""Runtime settings (env-overridable).

The same code runs on a remote Linux GPU server (CUDA) and directly on a Mac (Apple Silicon:
Metal for TTS, CPU int8 for ASR). See README, "Where the models run"."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _envf(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


@dataclass
class Settings:
    home: Path = field(default_factory=lambda: Path(_env("DUBLER_HOME", str(Path.home() / ".dubler"))).expanduser())
    host: str = field(default_factory=lambda: _env("DUBLER_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(_env("DUBLER_PORT", "8765")))

    # ASR (faster-whisper)
    asr_model: str = field(default_factory=lambda: _env("DUBLER_ASR_MODEL", "large-v3-turbo"))
    # auto: CUDA if ctranslate2 sees a GPU, else CPU (Apple Silicon has no CUDA; CTranslate2 has no Metal backend)
    asr_device: str = field(default_factory=lambda: _env("DUBLER_ASR_DEVICE", "auto"))
    # auto: float16 on CUDA, int8 on CPU
    asr_compute_type: str = field(default_factory=lambda: _env("DUBLER_ASR_COMPUTE", "auto"))
    asr_beam: int = field(default_factory=lambda: int(_env("DUBLER_ASR_BEAM", "5")))

    # MT (Ollama chat API)
    llm_url: str = field(default_factory=lambda: _env("DUBLER_LLM_URL", "http://127.0.0.1:11434"))
    llm_model: str = field(default_factory=lambda: _env("DUBLER_LLM_MODEL", "gemma4:12b-it-qat"))
    llm_temperature: float = field(default_factory=lambda: _envf("DUBLER_LLM_TEMP", 0.3))
    mt_batch: int = field(default_factory=lambda: int(_env("DUBLER_MT_BATCH", "8")))
    mt_context: int = field(default_factory=lambda: int(_env("DUBLER_MT_CONTEXT", "4")))

    # TTS worker (separate venv / process, see dubler.tts.worker)
    tts_engine: str = field(default_factory=lambda: _env("DUBLER_TTS_ENGINE", "f5ru"))
    tts_url: str = field(default_factory=lambda: _env("DUBLER_TTS_URL", "http://127.0.0.1:8771"))
    tts_python: str = field(default_factory=lambda: _env("DUBLER_TTS_PYTHON", ""))  # empty → don't spawn
    # auto: cuda → mps (Apple Silicon) → cpu
    tts_device: str = field(default_factory=lambda: _env("DUBLER_TTS_DEVICE", "auto"))
    tts_timeout: float = field(default_factory=lambda: _envf("DUBLER_TTS_TIMEOUT", 180.0))

    # Russian speech-rate prior for translation budgets (vowels ≈ syllables per second).
    # Calibrated per job at runtime with an EMA from real TTS output.
    vowel_rate: float = field(default_factory=lambda: _envf("DUBLER_VOWEL_RATE", 5.0))

    # Time fitting (consensus from prior art: ≤1.15 inaudible, ≤1.3 acceptable, >1.4 bad)
    fit_accept: float = field(default_factory=lambda: _envf("DUBLER_FIT_ACCEPT", 1.15))
    fit_max: float = field(default_factory=lambda: _envf("DUBLER_FIT_MAX", 1.35))
    fit_hard_max: float = field(default_factory=lambda: _envf("DUBLER_FIT_HARD_MAX", 1.6))
    borrow_max: float = field(default_factory=lambda: _envf("DUBLER_BORROW_MAX", 1.5))
    borrow_frac: float = field(default_factory=lambda: _envf("DUBLER_BORROW_FRAC", 0.7))
    gap_guard: float = 0.08

    clip_bitrate: str = "64k"

    @property
    def jobs_dir(self) -> Path:
        return self.home / "jobs_v1"

    def ensure(self) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
