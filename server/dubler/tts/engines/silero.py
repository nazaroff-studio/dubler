"""Silero TTS v5 (Russian, no voice cloning) — fast fallback / baseline.

Model package: https://models.silero.ai/models/tts/ru/<model>.pt (torch.package), cached in
$HF_HOME/../silero or cfg['cache_dir']. Natively understands '+' before the stressed vowel and
auto-places stress / ё (put_accent, put_yo, put_stress_homo). ref_wav/ref_text are ignored.
License: Silero ru models are CC BY-NC (repo LICENSE: CC BY-NC-SA 4.0) — non-commercial only.
"""
from __future__ import annotations

import os
import urllib.request

import numpy as np

from dubler.tts.engines.base import BaseEngine

_URL = "https://models.silero.ai/models/tts/ru/{model}.pt"


class Engine(BaseEngine):
    name = "silero"
    sample_rate = 48000
    supports_stress_plus = True
    supports_speed = False      # done via atempo post-processing (BaseEngine)
    supports_target_duration = False
    max_ref_sec = 0.0           # no cloning
    stress_mode = "plus"

    def __init__(self, device: str = "cuda", model: str = "v5_6_ru", speaker: str = "eugene",
                 sample_rate: int = 48000, cache_dir: str | None = None, **cfg):
        super().__init__(device=device, **cfg)
        import torch

        cache_dir = cache_dir or os.path.join(
            os.path.dirname(os.environ.get("HF_HOME", os.path.expanduser("~/.cache/hf"))), "silero")
        os.makedirs(cache_dir, exist_ok=True)
        path = os.path.join(cache_dir, f"{model}.pt")
        if not os.path.exists(path):
            tmp = path + ".part"
            urllib.request.urlretrieve(_URL.format(model=model), tmp)
            os.replace(tmp, path)
        imp = torch.package.PackageImporter(path)
        self.model = imp.load_pickle("tts_models", "model")
        self.model.to(torch.device(device))
        self.speaker = speaker
        self.sample_rate = sample_rate
        self.speakers = list(getattr(self.model, "speakers", []))

    def _synth(self, text, ref_wav, ref_text, speed, target_dur, seed):
        import torch

        with torch.inference_mode():
            audio = self.model.apply_tts(
                text=text, speaker=self.speaker, sample_rate=self.sample_rate,
                put_accent=True, put_yo=True, put_stress_homo=True, put_yo_homo=True,
            )
        return np.asarray(audio.detach().cpu().numpy() if hasattr(audio, "detach") else audio,
                          dtype=np.float32), self.sample_rate
