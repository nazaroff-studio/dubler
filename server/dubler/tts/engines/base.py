"""Common engine scaffolding (CONTRACT section 4 interface).

Subclasses implement `_synth(text, ref_wav, ref_text, speed, target_dur, seed) -> (wav, sr)`.
`synth()` adds:
  * stress-mark normalization: callers may use '+' before the stressed vowel or U+0301 after it;
    the engine receives them in the form it understands (`stress_mode`), or stripped;
  * time-fit fallback: if the engine has no native speed / target-duration control, the result is
    tempo-stretched with ffmpeg atempo (pitch preserved). The caps flags stay False in that case so
    the orchestrator knows the control is post-processing, not native.
"""
from __future__ import annotations

import numpy as np

from dubler.tts.common import normalize_stress, peak_normalize, time_stretch, to_mono_float32, trim_silence


class BaseEngine:
    name = "base"
    sample_rate = 24000
    supports_stress_plus = False
    supports_speed = False
    supports_target_duration = False
    max_ref_sec = 15.0
    stress_mode = "strip"  # how marks are passed to the model: plus | acute | strip | raw

    def __init__(self, device: str = "cuda", **cfg):
        self.device = device
        self.cfg = cfg
        self.stress_mode = cfg.pop("stress_mode", self.stress_mode)
        self.trim = cfg.pop("trim", True)
        self.post_stretch = cfg.pop("post_stretch", True)

    # ---- to implement
    def _synth(self, text, ref_wav, ref_text, speed, target_dur, seed):
        raise NotImplementedError

    # ---- public API
    def _prep(self, text: str, ref_text: str | None) -> tuple[str, str | None]:
        text = normalize_stress(text.strip(), self.stress_mode)
        if ref_text:
            ref_text = normalize_stress(ref_text.strip(), "strip")
        return text, ref_text

    def _post(self, wav, sr: int, speed: float, target_dur: float | None) -> np.ndarray:
        wav = to_mono_float32(wav)
        if self.trim:
            wav = trim_silence(wav, sr, thresh_db=-45.0, pad_ms=60)
        if self.post_stretch:
            if target_dur and not self.supports_target_duration and wav.size:
                wav = time_stretch(wav, sr, (len(wav) / sr) / target_dur)
            elif speed and abs(speed - 1.0) > 1e-3 and not self.supports_speed:
                wav = time_stretch(wav, sr, speed)
        return peak_normalize(wav).astype(np.float32)

    def synth(self, text: str, ref_wav: str | None, ref_text: str | None,
              speed: float = 1.0, target_dur: float | None = None, seed: int = 0) -> tuple[np.ndarray, int]:
        text, ref_text = self._prep(text, ref_text)
        native_speed = speed if self.supports_speed else 1.0
        native_target = target_dur if self.supports_target_duration else None
        wav, sr = self._synth(text, ref_wav, ref_text, native_speed, native_target, seed)
        return self._post(wav, sr, speed, target_dur), sr

    def synth_batch(self, items: list[dict]) -> list[tuple[np.ndarray, int]]:
        """items: dicts with synth() kwargs. Default: sequential; engines may batch on GPU."""
        return [self.synth(**it) for it in items]

    @staticmethod
    def seed_all(seed: int) -> None:
        import random

        import torch

        random.seed(seed)
        np.random.seed(seed % 2**32)
        torch.manual_seed(seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(seed)
