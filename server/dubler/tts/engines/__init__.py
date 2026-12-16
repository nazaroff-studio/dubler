"""Engine registry. Imports are lazy: each engine's deps live only in its own venv
($DUBLER_HOME/venvs/tts-<name>)."""
from __future__ import annotations

import importlib

ENGINES: dict[str, str] = {
    "qwen3tts": "dubler.tts.engines.qwen3tts",
    "f5ru": "dubler.tts.engines.f5ru",
    "silero": "dubler.tts.engines.silero",
    "voxcpm2": "dubler.tts.engines.voxcpm2",
}


def get_engine_class(name: str):
    if name not in ENGINES:
        raise KeyError(f"unknown TTS engine {name!r}; known: {sorted(ENGINES)}")
    return importlib.import_module(ENGINES[name]).Engine


def load_engine(name: str, device: str = "cuda", **cfg):
    return get_engine_class(name)(device=device, **cfg)
