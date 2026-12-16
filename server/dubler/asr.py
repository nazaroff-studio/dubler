"""English ASR with word timestamps (faster-whisper). Yields words progressively."""
from __future__ import annotations

import logging
import re
import threading
from typing import Iterator

from .config import settings
from .segment import Word

log = logging.getLogger("dubler.asr")

_model = None
_lock = threading.Lock()


def _preload_cuda_libs() -> None:
    """ctranslate2 needs cuBLAS/cuDNN; when installed as pip wheels, load them explicitly."""
    import ctypes
    import glob
    import os
    import site
    for sp in site.getsitepackages():
        for pat in ("nvidia/cublas/lib/libcublas*.so*", "nvidia/cudnn/lib/libcudnn*.so*"):
            for f in sorted(glob.glob(os.path.join(sp, pat))):
                try:
                    ctypes.CDLL(f, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass


def resolve_device() -> tuple[str, str]:
    """(device, compute_type) for faster-whisper from DUBLER_ASR_DEVICE / DUBLER_ASR_COMPUTE ("auto" allowed)."""
    device = settings.asr_device
    if device == "auto":
        try:
            import ctranslate2
            device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        except Exception:  # noqa: BLE001 — no CUDA build / no driver
            device = "cpu"
    compute = settings.asr_compute_type
    if compute == "auto":
        compute = "float16" if device == "cuda" else "int8"
    return device, compute


def get_model():
    global _model
    with _lock:
        if _model is None:
            device, compute = resolve_device()
            if device == "cuda":
                _preload_cuda_libs()
            from faster_whisper import WhisperModel
            log.info("loading ASR model %s on %s/%s", settings.asr_model, device, compute)
            _model = WhisperModel(settings.asr_model, device=device,
                                  compute_type=compute,
                                  download_root=str(settings.home / "hf" / "whisper"))
        return _model


_JUNK = {"[music]", "[applause]", "[laughter]", "(music)", "(applause)", "♪"}

# Phrases Whisper is known to invent on music / applause / silence (outros especially).
STOCK = {"thank you", "thanks", "thank you very much", "thank you so much", "thanks for watching",
         "thank you for watching", "please subscribe", "subscribe", "like and subscribe", "bye",
         "bye bye", "you", "okay", "ok", "so", "music", "applause", "oh", "uh", "um", "hmm", "yeah",
         "thanks so much", "see you next time", "i'll see you next time"}


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9' ]", " ", text.lower())).strip()


def _sentences(text: str) -> list[str]:
    return [t for t in (norm(x) for x in re.split(r"(?<=[.!?…])\s+|,\s+", text)) if t]


def is_stock(text: str) -> bool:
    """True if every sentence of the text is a stock filler phrase (e.g. 'Thank you. Thank you.')."""
    sents = _sentences(text)
    return bool(sents) and all(x in STOCK for x in sents)


def is_hallucination(text: str, *, avg_logprob: float, no_speech_prob: float,
                     compression_ratio: float = 1.0, word_probs: list[float] | None = None) -> bool:
    if not norm(text):
        return True
    if compression_ratio > 2.4:                       # repetition loop
        return True
    if no_speech_prob > 0.6 and avg_logprob < -0.7:
        return True
    if is_stock(text):
        mean_p = sum(word_probs) / len(word_probs) if word_probs else 1.0
        if no_speech_prob > 0.25 or avg_logprob < -0.5 or mean_p < 0.65 or len(_sentences(text)) > 2:
            return True
    return False


def collapse_repeats(words: list) -> list:
    """Drop sentences that repeat the previous sentence verbatim ('Thank you. Thank you. Thank you.').
    `words` items expose `.w` (Word) or are (text, start, end) tuples."""
    def get(x) -> str:
        for attr in ("w", "word"):
            v = getattr(x, attr, None)
            if isinstance(v, str):
                return v
        return x[0]
    out, cur, prev = [], [], None
    for x in words:
        cur.append(x)
        if re.search(r"[.!?…][\"')\]]*$", get(x).strip()):
            key = norm("".join(get(y) for y in cur))
            if key != prev:
                out.extend(cur)
            prev, cur = key, []
    if cur:
        key = norm("".join(get(y) for y in cur))
        if key != prev:
            out.extend(cur)
    return out


def transcribe_words(wav16k: str, progress_cb=None) -> Iterator[Word]:
    """Stream words from a 16 kHz mono WAV. progress_cb(t_seconds) is called per segment."""
    model = get_model()
    segments, info = model.transcribe(
        wav16k, language="en", task="transcribe", beam_size=settings.asr_beam,
        word_timestamps=True, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 400, "speech_pad_ms": 200},
        condition_on_previous_text=False, temperature=[0.0, 0.2, 0.4],
        no_speech_threshold=0.6, log_prob_threshold=-1.0, compression_ratio_threshold=2.4,
    )
    last_key, last_end = None, -1e9
    for seg in segments:
        if progress_cb:
            progress_cb(seg.end)
        txt = seg.text.strip()
        if not txt or txt.lower() in _JUNK:
            continue
        ws = [w for w in (seg.words or []) if w.word.strip() and w.word.strip().lower() not in _JUNK]
        if is_hallucination(txt, avg_logprob=seg.avg_logprob, no_speech_prob=seg.no_speech_prob,
                            compression_ratio=seg.compression_ratio, word_probs=[w.probability for w in ws]):
            continue
        key = norm(txt)
        if key == last_key and seg.start - last_end < 15:  # same line again → repetition loop
            continue
        last_key, last_end = key, seg.end
        for w in collapse_repeats(ws):
            yield Word(w=w.word, s=float(w.start), e=float(w.end), p=float(w.probability))
