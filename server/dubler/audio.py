"""ffmpeg/numpy audio helpers: decode, cut, trim silence, time-stretch, loudness, Opus encode."""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf

FFMPEG = "ffmpeg"


def _run(args: list[str]) -> None:
    p = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {' '.join(args)}\n{p.stderr[-2000:]}")


def decode(src: str | Path, dst: str | Path, sr: int = 16000) -> Path:
    """Any input → mono PCM16 WAV at `sr`."""
    _run(["-i", str(src), "-vn", "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le", str(dst)])
    return Path(dst)


def probe_duration(path: str | Path) -> float:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 0.0


def load(path: str | Path) -> tuple[np.ndarray, int]:
    x, sr = sf.read(str(path), dtype="float32", always_2d=False)
    if x.ndim > 1:
        x = x.mean(axis=1)
    return x, sr


def save_wav(path: str | Path, x: np.ndarray, sr: int) -> Path:
    sf.write(str(path), np.clip(x, -1, 1), sr, subtype="PCM_16")
    return Path(path)


def cut(src_wav: str | Path, start: float, end: float, dst: str | Path, sr: int = 24000) -> Path:
    _run(["-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(src_wav), "-ac", "1", "-ar", str(sr),
          "-c:a", "pcm_s16le", str(dst)])
    return Path(dst)


def trim_silence(x: np.ndarray, sr: int, thresh_db: float = -42.0, pad: float = 0.03) -> np.ndarray:
    """Strip leading/trailing low-energy padding that TTS engines tend to add."""
    if x.size == 0:
        return x
    win = max(1, int(sr * 0.01))
    n = x.size // win
    if n == 0:
        return x
    frames = x[: n * win].reshape(n, win)
    rms = np.sqrt((frames ** 2).mean(axis=1) + 1e-12)
    peak = rms.max()
    if peak <= 0:
        return x[:0]
    db = 20 * np.log10(rms / peak + 1e-12)
    idx = np.where(db > thresh_db)[0]
    if idx.size == 0:
        return x[:0]
    p = int(pad * sr)
    a = max(0, idx[0] * win - p)
    b = min(x.size, (idx[-1] + 1) * win + p)
    return x[a:b]


def normalize_rms(x: np.ndarray, target_dbfs: float = -20.0, peak_limit: float = 0.95) -> np.ndarray:
    if x.size == 0:
        return x
    rms = float(np.sqrt((x ** 2).mean() + 1e-12))
    g = 10 ** (target_dbfs / 20) / rms
    y = x * g
    pk = float(np.abs(y).max())
    if pk > peak_limit:
        y *= peak_limit / pk
    return y


def median_f0(x: np.ndarray, sr: int, fmin: float = 65.0, fmax: float = 400.0,
               thresh: float = 0.15) -> float | None:
    """Median F0 of voiced frames with YIN (cumulative-mean-normalised difference, first dip
    under `thresh`) — avoids the octave errors of plain autocorrelation. None if mostly unvoiced."""
    win, hop = int(0.04 * sr), int(0.01 * sr)
    tmax, tmin = int(sr / fmin), int(sr / fmax)
    if x.size < win + tmax + hop * 5:
        return None
    energy = np.sqrt(np.mean(x ** 2) + 1e-12)
    f0s = []
    for i in range(0, x.size - win - tmax, hop):
        fr = x[i:i + win + tmax]
        if np.sqrt(np.mean(fr[:win] ** 2)) < 0.6 * energy:
            continue
        base = fr[:win]
        d = np.array([np.sum((base - fr[t:t + win]) ** 2) for t in range(1, tmax + 1)])
        cmnd = d * np.arange(1, tmax + 1) / (np.cumsum(d) + 1e-12)
        cand = np.where(cmnd[tmin - 1:] < thresh)[0]
        if cand.size == 0:
            continue
        t = cand[0] + tmin - 1
        while t + 1 < tmax and cmnd[t + 1] < cmnd[t]:   # walk to the bottom of the dip
            t += 1
        f0s.append(sr / (t + 1))
    if len(f0s) < 8:
        return None
    return float(np.median(f0s))


def speaker_gender(x: np.ndarray, sr: int) -> str | None:
    """'m' / 'f' from median pitch (threshold ~165 Hz); None when unsure."""
    if sr != 16000:  # analysis at 16 kHz keeps the autocorrelation cheap
        idx = np.linspace(0, x.size - 1, int(x.size * 16000 / sr)).astype(int)
        x, sr = x[idx], 16000
    f0 = median_f0(x[: sr * 8], sr)
    if f0 is None:
        return None
    if f0 < 150:
        return "m"
    if f0 > 180:
        return "f"
    return None


def stretch(src: str | Path, dst: str | Path, tempo: float) -> Path:
    """Pitch-preserving tempo change (>1 = faster). rubberband if available, else chained atempo."""
    tempo = float(tempo)
    try:
        _run(["-i", str(src), "-af", f"rubberband=tempo={tempo:.4f}:pitchq=quality:transients=smooth",
              str(dst)])
    except RuntimeError:
        chain, t = [], tempo
        while t > 2.0:
            chain.append("atempo=2.0"); t /= 2.0
        while t < 0.5:
            chain.append("atempo=0.5"); t /= 0.5
        chain.append(f"atempo={t:.4f}")
        _run(["-i", str(src), "-af", ",".join(chain), str(dst)])
    return Path(dst)


def encode_opus(src: str | Path, dst: str | Path, bitrate: str = "64k") -> Path:
    _run(["-i", str(src), "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", bitrate,
          "-application", "voip", str(dst)])
    return Path(dst)
