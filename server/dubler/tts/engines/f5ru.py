"""Russian F5-TTS fine-tunes (flow matching, voice clone with ref transcript). pip: f5-tts ruaccent.

cfg: variant — one of VARIANTS below (default "espeech_rl_v2"),
     nfe_step (32), cfg_strength (2.0), sway (-1.0), rate_vps (5.0: vowels/s used to pick the
     duration when no target is given; measured output ~0.4-0.8 vowels/s above the setting because
     of silence trimming; intelligible up to ~8 vowels/s), accent (True: RUAccent auto-stress for unmarked words).

Stress: model trained with '+' before the stressed vowel. U+0301 is converted to '+'.
Words the caller already marked keep their marks; RUAccent fills in the rest.

Duration: F5 is non-autoregressive — the output length is an input. Upstream estimates it from
ref text bytes/s, which breaks for cross-lingual cloning (English ref = 1 byte/char, Cyrillic =
2 bytes/char -> ~2x too slow). We always pass fix_duration = ref_len + gen_len, where gen_len is
target_dur, or vowels / (rate_vps * speed).
"""
from __future__ import annotations

import re

from dubler.tts.common import count_vowels, time_stretch
from dubler.tts.engines.base import BaseEngine

V1_BASE = dict(dim=1024, depth=22, heads=16, ff_mult=2, text_dim=512, conv_layers=4)
VARIANTS = {
    # repo, ckpt, vocab, license
    "espeech_rl_v2": ("ESpeech/ESpeech-TTS-1_RL-V2", "espeech_tts_rlv2.pt", "vocab.txt", "apache-2.0"),
    "espeech_sft256k": ("ESpeech/ESpeech-TTS-1_SFT-256K", "espeech_tts_256k.pt", "vocab.txt", "apache-2.0"),
    "misha_v4_winter": ("Misha24-10/F5-TTS_RUSSIAN", "F5TTS_v1_Base_v4_winter/model_212000.safetensors",
                        "F5TTS_v1_Base/vocab.txt", "cc-by-nc-4.0"),
    "misha_v2": ("Misha24-10/F5-TTS_RUSSIAN", "F5TTS_v1_Base_v2/model_last_inference.safetensors",
                 "F5TTS_v1_Base/vocab.txt", "cc-by-nc-4.0"),
}


class Engine(BaseEngine):
    name = "f5ru"
    sample_rate = 24000
    supports_stress_plus = True
    supports_speed = True
    supports_target_duration = True
    max_ref_sec = 12.0
    stress_mode = "plus"

    def __init__(self, device: str = "cuda", variant: str = "espeech_rl_v2", nfe_step: int = 32,
                 cfg_strength: float = 2.0, sway: float = -1.0, rate_vps: float = 5.0,
                 accent: bool = True, target_pad: float = 1.1, **cfg):
        super().__init__(device=device, **cfg)
        from f5_tts.infer.utils_infer import load_model, load_vocoder
        from f5_tts.model import DiT
        from huggingface_hub import hf_hub_download

        repo, ckpt, vocab, self.license = VARIANTS[variant]
        ckpt_path = hf_hub_download(repo, ckpt)
        vocab_path = hf_hub_download(repo, vocab)
        self.model = load_model(DiT, V1_BASE, ckpt_path, vocab_file=vocab_path, device=device)
        self.vocoder = load_vocoder(device=device)
        self.variant = variant
        self.nfe_step, self.cfg_strength, self.sway = nfe_step, cfg_strength, sway
        self.rate_vps = rate_vps
        self.target_pad = target_pad
        self.accentizer = None
        if accent:
            from ruaccent import RUAccent

            self.accentizer = RUAccent()
            self.accentizer.load(omograph_model_size="turbo3.1", use_dictionary=True, tiny_mode=False)
        self._refs: dict = {}

    # -- stress
    def accentize(self, text: str) -> str:
        if self.accentizer is None:
            return text
        if "+" not in text:
            return self.accentizer.process_all(text)
        # keep caller's marks on marked words, auto-stress the rest
        auto = self.accentizer.process_all(text.replace("+", ""))
        src, dst = text.split(), auto.split()
        if len(src) != len(dst):
            return text
        return " ".join(s if "+" in s else d for s, d in zip(src, dst))

    def _post(self, wav, sr, speed, target_dur):
        wav = super()._post(wav, sr, speed, target_dur)
        if target_dur and len(wav) / sr > target_dur * 1.01:
            wav = time_stretch(wav, sr, (len(wav) / sr) / target_dur)
        return wav

    def _ref(self, ref_wav: str, ref_text: str):
        key = (ref_wav, ref_text)
        if key not in self._refs:
            import torchaudio
            from f5_tts.infer.utils_infer import preprocess_ref_audio_text

            path, text = preprocess_ref_audio_text(ref_wav, ref_text, show_info=lambda *a, **k: None)
            a, sr = torchaudio.load(path)
            self._refs[key] = (path, text, a.shape[-1] / sr)
        return self._refs[key]

    def _synth(self, text, ref_wav, ref_text, speed, target_dur, seed):
        if not ref_wav or not ref_text:
            raise ValueError("f5ru needs ref_wav and ref_text")
        from f5_tts.infer.utils_infer import infer_process

        self.seed_all(seed)
        path, rtext, ref_sec = self._ref(ref_wav, ref_text)
        gen = self.accentize(text)
        if target_dur:
            # model output carries ~0.2-0.4 s of edge silence that _post trims; over-ask slightly,
            # _post then tempo-corrects the rare overshoot (bench: 0.88-0.96 x target without this)
            gen_sec = float(target_dur) * self.target_pad
        else:
            # Cyrillic vowels + Latin vowels + ~2 syllables per digit, in case MT leaks them through
            nv = count_vowels(gen) + len(re.findall(r"[aeiouyAEIOUY]", gen)) + 2 * len(re.findall(r"\d", gen))
            gen_sec = max(0.6, nv / (self.rate_vps * max(speed, 0.1)))
            gen_sec += 0.15 * len(re.findall(r"[,;:—–-]\s", gen))  # room for phrase pauses
            if nv < 8:  # very short phrases get swallowed at full rate (bench: "Спасибо вам всем.")
                gen_sec *= 1.25
        wav, sr, _ = infer_process(
            path, rtext, gen, self.model, self.vocoder, show_info=lambda *a, **k: None,
            progress=None, nfe_step=self.nfe_step, cfg_strength=self.cfg_strength,
            sway_sampling_coef=self.sway, speed=1.0, fix_duration=ref_sec + gen_sec, device=self.device)
        return wav, sr
