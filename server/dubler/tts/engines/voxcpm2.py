"""VoxCPM2 (openbmb/VoxCPM2), Apache-2.0, 2B diffusion-AR, 48 kHz output. pip: voxcpm.

cfg: model ("openbmb/VoxCPM2"), cfg_value (2.0), timesteps (10), optimize (torch.compile, False),
     mode: "ultimate" (ref audio + transcript as continuation prompt + reference; best similarity)
           | "reference" (reference audio only, no transcript needed).
No numeric speed control -> BaseEngine applies atempo post-stretch.
"""
from __future__ import annotations

from dubler.tts.engines.base import BaseEngine


class Engine(BaseEngine):
    name = "voxcpm2"
    sample_rate = 48000
    supports_stress_plus = False
    supports_speed = False
    supports_target_duration = False
    max_ref_sec = 15.0
    stress_mode = "strip"

    def __init__(self, device: str = "cuda", model: str = "openbmb/VoxCPM2", cfg_value: float = 2.0,
                 timesteps: int = 10, optimize: bool = False, mode: str = "ultimate", **cfg):
        super().__init__(device=device, **cfg)
        from voxcpm import VoxCPM

        self.model = VoxCPM.from_pretrained(model, load_denoiser=False, optimize=optimize, device=device)
        self.sample_rate = int(self.model.tts_model.sample_rate)
        self.cfg_value, self.timesteps, self.mode = cfg_value, timesteps, mode

    def _synth(self, text, ref_wav, ref_text, speed, target_dur, seed):
        self.seed_all(seed)  # installed voxcpm 2.0.3 generate() has no seed kwarg
        kw = {}
        if ref_wav:
            kw["reference_wav_path"] = ref_wav
            if self.mode == "ultimate" and ref_text:
                kw.update(prompt_wav_path=ref_wav, prompt_text=ref_text)
        wav = self.model.generate(text=text, cfg_value=self.cfg_value, inference_timesteps=self.timesteps, **kw)
        return wav, self.sample_rate
