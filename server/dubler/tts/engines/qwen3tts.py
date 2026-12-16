"""Qwen3-TTS Base (voice clone), Apache-2.0. pip: qwen-tts (Python 3.12).

cfg: model ("Qwen/Qwen3-TTS-12Hz-1.7B-Base" | "...-0.6B-Base"), language ("Russian"),
     x_vector_only (bool: speaker embedding only, no ref transcript / ICL), attn ("sdpa"),
     temperature/top_k/top_p (sampling), dtype ("bfloat16").
No native speed / duration control -> BaseEngine applies atempo post-stretch.
"""
from __future__ import annotations

import logging

from dubler.tts.engines.base import BaseEngine

log = logging.getLogger(__name__)


class Engine(BaseEngine):
    name = "qwen3tts"
    sample_rate = 24000
    supports_stress_plus = False
    supports_speed = False
    supports_target_duration = False
    max_ref_sec = 15.0
    stress_mode = "strip"

    TOKENS_PER_SEC = 12.5  # 12 Hz codec

    def __init__(self, device: str = "cuda", model: str = "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
                 language: str = "Russian", x_vector_only: bool = False, attn: str = "sdpa",
                 dtype: str = "bfloat16", max_batch: int = 2, **cfg):
        gen = {k: cfg.pop(k) for k in ("temperature", "top_k", "top_p", "repetition_penalty") if k in cfg}
        super().__init__(device=device, **cfg)
        import torch
        from qwen_tts import Qwen3TTSModel

        self.model = Qwen3TTSModel.from_pretrained(
            model, device_map=device if device != "cuda" else "cuda:0",
            dtype=getattr(torch, dtype), attn_implementation=attn)
        self.language = language
        self.x_vector_only = x_vector_only
        self.gen = gen
        self._prompts: dict = {}
        self.model_id = model
        self.max_batch = int(max_batch)

    def _prompt(self, ref_wav: str, ref_text: str | None):
        xvec = self.x_vector_only or not ref_text
        key = (ref_wav, None if xvec else ref_text, xvec)
        if key not in self._prompts:
            self._prompts[key] = self.model.create_voice_clone_prompt(
                ref_audio=ref_wav, ref_text=None if xvec else ref_text, x_vector_only_mode=xvec)
        return self._prompts[key]

    def _synth(self, text, ref_wav, ref_text, speed, target_dur, seed):
        if not ref_wav:
            raise ValueError("qwen3tts Base needs ref_wav (voice clone model)")
        self.seed_all(seed)
        # cap generation: >= 5 chars/s speaking rate + 3 s slack (prevents runaway loops)
        max_new = int(self.TOKENS_PER_SEC * (len(text) / 5.0 + 3.0))
        wavs, sr = self.model.generate_voice_clone(
            text=text, language=self.language, voice_clone_prompt=self._prompt(ref_wav, ref_text),
            max_new_tokens=max_new, **self.gen)
        if len(wavs[0]) / sr >= max_new / self.TOKENS_PER_SEC - 0.3:
            log.warning("qwen3tts hit max_new_tokens=%d (output likely truncated/looping): %r", max_new, text)
        return wavs[0], sr

    def synth_batch(self, items: list[dict]) -> list:
        """True GPU batching: one generate() call per (ref_wav, ref_text) group, chunks of max_batch.
        Per-step overhead dominates Qwen3-TTS, so batching raises throughput almost linearly."""
        out: list = [None] * len(items)
        groups: dict = {}
        for i, it in enumerate(items):
            text, ref_text = self._prep(it["text"], it.get("ref_text"))
            groups.setdefault((it.get("ref_wav"), ref_text, it.get("seed", 0)), []).append((i, text, it))
        for (ref_wav, ref_text, seed), members in groups.items():
            if not ref_wav:
                raise ValueError("qwen3tts Base needs ref_wav (voice clone model)")
            prompt = self._prompt(ref_wav, ref_text)
            for k in range(0, len(members), self.max_batch):
                chunk = members[k:k + self.max_batch]
                texts = [t for _, t, _ in chunk]
                self.seed_all(seed)
                max_new = int(self.TOKENS_PER_SEC * (max(len(t) for t in texts) / 5.0 + 3.0))
                wavs, sr = self.model.generate_voice_clone(
                    text=texts, language=[self.language] * len(texts), voice_clone_prompt=prompt * len(texts),
                    max_new_tokens=max_new, **self.gen)
                for (i, _, it), w in zip(chunk, wavs):
                    out[i] = (self._post(w, sr, it.get("speed", 1.0), it.get("target_dur")), sr)
        return out
