"""Per-engine TTS worker (CONTRACT section 4).

    PYTHONPATH=$DUBLER_HOME/app/server \
      $DUBLER_HOME/venvs/tts-<engine>/bin/python -m dubler.tts.worker --engine <engine> --port <p> [--device auto]

GET  /health -> {engine, sample_rate, caps:{stress_plus, speed, target_duration}, vram_mb}
POST /synth  {text, ref_wav, ref_text, speed, target_dur, seed, out_path}
          -> {out_path, dur, sr, elapsed}   (16-bit mono WAV at the engine's native rate)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import threading
import time

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from dubler.tts.common import cuda_mem_mb, resample, write_wav16
from dubler.tts.engines import load_engine

log = logging.getLogger("dubler.tts.worker")


class SynthReq(BaseModel):
    text: str
    ref_wav: str | None = None
    ref_text: str | None = None
    speed: float = 1.0
    target_dur: float | None = None
    seed: int = 0
    out_path: str


class SynthBatchReq(BaseModel):
    items: list[SynthReq]


class GenderReq(BaseModel):
    wav: str


def create_app(engine) -> FastAPI:
    app = FastAPI(title=f"dubler-tts-{engine.name}")
    lock = threading.Lock()  # one GPU job at a time

    @app.get("/health")
    def health():
        return {
            "engine": engine.name,
            "sample_rate": engine.sample_rate,
            "caps": {
                "stress_plus": engine.supports_stress_plus,
                "speed": engine.supports_speed,
                "target_duration": engine.supports_target_duration,
            },
            "max_ref_sec": engine.max_ref_sec,
            "vram_mb": cuda_mem_mb(),
        }

    @app.post("/synth")
    def synth(req: SynthReq):  # sync def -> runs in threadpool, lock serializes GPU use
        if not req.text.strip():
            raise HTTPException(400, "empty text")
        if req.ref_wav and not os.path.exists(req.ref_wav):
            raise HTTPException(400, f"ref_wav not found: {req.ref_wav}")
        if req.target_dur is not None and req.target_dur <= 0:
            raise HTTPException(400, "target_dur must be > 0")
        t0 = time.perf_counter()
        try:
            with lock:
                wav, sr = engine.synth(
                    req.text, req.ref_wav, req.ref_text,
                    speed=req.speed, target_dur=req.target_dur, seed=req.seed,
                )
        except Exception as e:  # surface engine errors to the caller
            log.exception("synth failed")
            raise HTTPException(500, f"{type(e).__name__}: {e}")
        if sr != engine.sample_rate:
            wav, sr = resample(wav, sr, engine.sample_rate), engine.sample_rate
        os.makedirs(os.path.dirname(os.path.abspath(req.out_path)), exist_ok=True)
        write_wav16(req.out_path, wav, sr)
        return {
            "out_path": req.out_path,
            "dur": round(len(wav) / sr, 3),
            "sr": sr,
            "elapsed": round(time.perf_counter() - t0, 3),
        }

    @app.post("/synth_batch")
    def synth_batch(req: SynthBatchReq):
        """Extension (not in CONTRACT v1): several segments in one GPU pass where the engine
        supports it (qwen3tts batches; others loop). -> {results:[{out_path,dur,sr}], elapsed}"""
        if not req.items:
            return {"results": [], "elapsed": 0.0}
        for it in req.items:
            if not it.text.strip():
                raise HTTPException(400, f"empty text for {it.out_path}")
        t0 = time.perf_counter()
        try:
            with lock:
                outs = engine.synth_batch([
                    dict(text=it.text, ref_wav=it.ref_wav, ref_text=it.ref_text, speed=it.speed,
                         target_dur=it.target_dur, seed=it.seed) for it in req.items])
        except Exception as e:
            log.exception("synth_batch failed")
            raise HTTPException(500, f"{type(e).__name__}: {e}")
        results = []
        for it, (wav, sr) in zip(req.items, outs):
            if sr != engine.sample_rate:
                wav, sr = resample(wav, sr, engine.sample_rate), engine.sample_rate
            os.makedirs(os.path.dirname(os.path.abspath(it.out_path)), exist_ok=True)
            write_wav16(it.out_path, wav, sr)
            results.append({"out_path": it.out_path, "dur": round(len(wav) / sr, 3), "sr": sr})
        return {"results": results, "elapsed": round(time.perf_counter() - t0, 3)}

    gender_lock = threading.Lock()
    gender_model: dict = {}

    @app.post("/gender")
    def gender(req: GenderReq):
        """Speaker gender of a speech clip: {gender: 'm'|'f'|None, p_male, elapsed}.
        wav2vec2 classifier (lazy-loaded, ~0.6 GB fp16); used for Russian grammatical gender."""
        import numpy as np
        import soundfile as sf
        import torch
        if not os.path.exists(req.wav):
            raise HTTPException(400, "wav not found")
        t0 = time.perf_counter()
        with gender_lock:
            if not gender_model:
                from transformers import AutoFeatureExtractor, AutoModelForAudioClassification
                name = os.environ.get("DUBLER_GENDER_MODEL",
                                      "alefiury/wav2vec2-large-xlsr-53-gender-recognition-librispeech")
                dev = "cuda" if torch.cuda.is_available() else "cpu"
                m = AutoModelForAudioClassification.from_pretrained(name).to(dev).eval()
                if dev == "cuda":
                    m = m.half()
                labels = {i: l.lower() for i, l in m.config.id2label.items()}
                gender_model.update(m=m, fe=AutoFeatureExtractor.from_pretrained(name), dev=dev,
                                    male=next(i for i, l in labels.items() if l.startswith("m")))
            x, sr = sf.read(req.wav, dtype="float32", always_2d=False)
            if x.ndim > 1:
                x = x.mean(axis=1)
            if sr != 16000:
                x, sr = resample(x, sr, 16000), 16000
            x = x[: 16000 * 8]
            gm = gender_model
            inp = gm["fe"](x, sampling_rate=16000, return_tensors="pt")
            iv = inp["input_values"].to(gm["dev"])
            if gm["dev"] == "cuda":
                iv = iv.half()
            with torch.no_grad():
                p = torch.softmax(gm["m"](iv).logits.float(), dim=-1)[0].cpu().numpy()
        pm = float(p[gm["male"]])
        g = "m" if pm >= 0.7 else ("f" if pm <= 0.3 else None)
        return {"gender": g, "p_male": round(pm, 3), "elapsed": round(time.perf_counter() - t0, 3)}

    return app


def resolve_device(device: str) -> str:
    """'auto' → cuda (NVIDIA), mps (Apple Silicon GPU through Metal) or cpu."""
    if device != "auto":
        return device
    import torch
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--device", default="auto", help="auto (cuda → mps → cpu), cuda, mps or cpu")
    ap.add_argument("--cfg", default="{}", help='engine kwargs as JSON, e.g. \'{"model": "..."}\'')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    t0 = time.perf_counter()
    device = resolve_device(args.device)
    log.info("TTS device: %s", device)
    engine = load_engine(args.engine, device=device, **json.loads(args.cfg))
    log.info("engine %s loaded in %.1fs, vram %s MB", args.engine, time.perf_counter() - t0, cuda_mem_mb())

    import uvicorn

    uvicorn.run(create_app(engine), host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
