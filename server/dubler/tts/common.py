"""Shared helpers for TTS engines and the worker (numpy/scipy/soundfile only)."""
from __future__ import annotations

import re
import unicodedata

import numpy as np

RU_VOWELS = "аеёиоуыэюяАЕЁИОУЫЭЮЯ"
ACUTE = "́"
_V = f"[{RU_VOWELS}aeiouyAEIOUY]"


def strip_stress(text: str) -> str:
    """Remove '+' stress marks (before a vowel) and combining acute accents."""
    return re.sub(rf"\+(?={_V})", "", text).replace(ACUTE, "")


def acute_to_plus(text: str) -> str:
    """'за́мок' -> 'з+амок' (acute after vowel -> '+' before vowel)."""
    text = unicodedata.normalize("NFD", text)
    # NFD also splits й/ё; recompose them before matching.
    text = text.replace("й", "й").replace("Й", "Й")
    text = text.replace("ё", "ё").replace("Ё", "Ё")
    text = re.sub(rf"({_V}){ACUTE}", r"+\1", text)
    return unicodedata.normalize("NFC", text.replace(ACUTE, ""))


def plus_to_acute(text: str) -> str:
    """'з+амок' -> 'за́мок'."""
    return re.sub(rf"\+({_V})", rf"\1{ACUTE}", text)


def normalize_stress(text: str, mode: str) -> str:
    """mode: 'raw' (pass through), 'plus' (all marks -> '+'), 'acute', 'strip'."""
    if mode == "raw":
        return text
    if mode == "plus":
        return acute_to_plus(text)
    if mode == "acute":
        return plus_to_acute(acute_to_plus(text))
    if mode == "strip":
        return strip_stress(text)
    raise ValueError(f"unknown stress mode {mode!r}")


def count_vowels(text: str) -> int:
    return sum(1 for ch in strip_stress(text) if ch in RU_VOWELS)


def to_mono_float32(wav) -> np.ndarray:
    """Accepts torch tensors, lists or arrays; (C,N) or (N,C) -> (N,)."""
    if hasattr(wav, "detach"):
        wav = wav.detach().float().cpu().numpy()
    a = np.asarray(wav, dtype=np.float32)
    if a.ndim == 2:
        a = a.mean(axis=0 if a.shape[0] < a.shape[1] else 1)
    return a.reshape(-1)


def resample(wav: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if int(sr_in) == int(sr_out):
        return wav
    from math import gcd

    from scipy.signal import resample_poly

    g = gcd(int(sr_in), int(sr_out))
    return resample_poly(wav, int(sr_out) // g, int(sr_in) // g).astype(np.float32)


def load_wav(path: str, sr: int | None = None) -> tuple[np.ndarray, int]:
    import soundfile as sf

    a, s = sf.read(path, dtype="float32", always_2d=True)
    a = a.mean(axis=1)
    if sr and s != sr:
        a, s = resample(a, s, sr), sr
    return a.astype(np.float32), s


def trim_silence(wav: np.ndarray, sr: int, thresh_db: float = -40.0, pad_ms: int = 30) -> np.ndarray:
    """Trim leading/trailing silence relative to the clip peak (20 ms frames)."""
    hop = max(1, int(sr * 0.02))
    n = len(wav) // hop
    if n == 0:
        return wav
    frames = wav[: n * hop].reshape(n, hop)
    rms = np.sqrt((frames**2).mean(axis=1) + 1e-12)
    db = 20 * np.log10(rms / (rms.max() + 1e-12) + 1e-12)
    idx = np.where(db > thresh_db)[0]
    if idx.size == 0:
        return wav[:0]
    pad = int(sr * pad_ms / 1000)
    return wav[max(0, idx[0] * hop - pad) : min(len(wav), (idx[-1] + 1) * hop + pad)]


def peak_normalize(wav: np.ndarray, peak: float = 0.95) -> np.ndarray:
    m = float(np.abs(wav).max()) if wav.size else 0.0
    return wav * (peak / m) if m > peak else wav


def write_wav16(path: str, wav: np.ndarray, sr: int) -> None:
    import soundfile as sf

    sf.write(path, np.clip(wav, -1.0, 1.0), int(sr), subtype="PCM_16")


def time_stretch(wav: np.ndarray, sr: int, factor: float) -> np.ndarray:
    """Pitch-preserving tempo change via ffmpeg atempo (factor > 1 = faster/shorter)."""
    import os
    import subprocess
    import tempfile

    if abs(factor - 1.0) < 1e-3 or wav.size == 0:
        return wav
    chain, f = [], factor
    while f > 2.0:
        chain.append("atempo=2.0")
        f /= 2.0
    while f < 0.5:
        chain.append("atempo=0.5")
        f /= 0.5
    chain.append(f"atempo={f:.5f}")
    with tempfile.TemporaryDirectory() as d:
        i, o = os.path.join(d, "i.wav"), os.path.join(d, "o.wav")
        sf_path = i
        write_wav16(sf_path, wav, sr)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", i, "-filter:a", ",".join(chain), o], check=True)
        out, _ = load_wav(o)
    return out


def cuda_mem_mb() -> float | None:
    try:
        import torch

        if torch.cuda.is_available():
            return round(torch.cuda.memory_allocated() / 2**20, 1)
    except Exception:
        pass
    return None
