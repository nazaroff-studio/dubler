"""HTTP API (docs/CONTRACT.md §1). Run: python -m dubler.app  (binds 127.0.0.1 only)."""
from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import __version__
from .config import settings
from .manager import Manager
from .translate import Translator
from .tts_client import TTSClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("dubler.app")

state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.ensure()
    (settings.home / "logs").mkdir(exist_ok=True)
    tts = TTSClient()
    tts.start()
    if settings.tts_python:
        tts.wait_ready(900)
    tr = Translator()
    from .llm_guard import LLMGuard
    guard = LLMGuard()
    guard.start()
    mgr = Manager(tr, tts)
    mgr.load_existing()
    state.update(tts=tts, tr=tr, mgr=mgr, guard=guard)
    # warm the ASR model in the background so the first job starts fast
    import threading
    from .asr import get_model
    threading.Thread(target=get_model, daemon=True).start()

    def _warm_gender():  # first /gender call loads a 0.6 GB classifier; do it before any live phrase
        import numpy as np
        from . import audio as _a
        p = settings.home / "tmp" / "warm_gender.wav"
        p.parent.mkdir(exist_ok=True)
        t = np.arange(16000) / 16000
        _a.save_wav(p, 0.1 * np.sin(2 * np.pi * 150 * t), 16000)
        tts.gender(str(p))
    threading.Thread(target=_warm_gender, daemon=True).start()
    yield
    tts.stop()


app = FastAPI(title="dubler", version=__version__, lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "DELETE"],
                   allow_headers=["*"])


def _mgr() -> Manager:
    return state["mgr"]


def _job(job_id: str):
    j = _mgr().get(job_id)
    if not j:
        raise HTTPException(404, "job not found")
    return j


def _gpu() -> dict:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.total",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
        used, total = (int(v) for v in out.stdout.strip().split(","))
        return {"used_mb": used, "total_mb": total}
    except Exception:  # noqa: BLE001
        return {}


@app.get("/api/health")
def health():
    tts: TTSClient = state["tts"]
    return {"ok": True, "version": __version__,
            "engines": {"asr": settings.asr_model, "mt": state["tr"].health() | {"guard": state["guard"].state},
                        "tts": {"engine": tts.engine, "ok": tts.healthy(), **tts.caps}},
            "gpu": _gpu()}


@app.get("/api/videos/{video_id}")
def video(video_id: str):
    j = _mgr().find_video(video_id)
    if not j:
        raise HTTPException(404, "not found")
    return {"job_id": j.job_id, "status": j.status}


@app.post("/api/jobs")
async def create_job(audio: UploadFile = File(...), video_id: str = Form(...), title: str = Form(""),
                     duration: float = Form(0.0), source_url: str = Form(""), options: str = Form(""),
                     force: str = Form("")):
    suffix = Path(audio.filename or "a.ogg").suffix[:8] or ".ogg"
    tmpdir = settings.home / "tmp"
    tmpdir.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(delete=False, dir=tmpdir, suffix=suffix) as f:
        while chunk := await audio.read(1 << 20):
            f.write(chunk)
        up = Path(f.name)
    try:
        opts = json.loads(options) if options else {}
    except json.JSONDecodeError:
        raise HTTPException(400, "options must be JSON")
    try:
        j = _mgr().create(video_id=video_id, title=title, upload=up, duration=float(duration or 0),
                          source_url=source_url, options=opts, force=force in ("1", "true", "yes"))
    except ValueError as e:
        up.unlink(missing_ok=True)
        raise HTTPException(400, str(e))
    return {"job_id": j.job_id, "status": j.status}


@app.get("/api/jobs/{job_id}")
def job(job_id: str):
    j = _job(job_id)
    return j.summary() | {"timings": j.timings, "vowel_rate": j.vowel_rate}


@app.get("/api/jobs/{job_id}/manifest")
def manifest(job_id: str, since_rev: int | None = None):
    return _job(job_id).manifest(since_rev)


@app.get("/api/jobs/{job_id}/clips/{name}")
def clip(job_id: str, name: str):
    j = _job(job_id)
    if not name.endswith(".ogg") or not name[:-4].isdigit():
        raise HTTPException(400, "bad clip name")
    p = j.dir / "clips" / name
    if not p.exists():
        raise HTTPException(404, "clip not ready")
    return FileResponse(p, media_type="audio/ogg", headers={"Cache-Control": "public, max-age=86400"})


class Focus(BaseModel):
    t: float


@app.post("/api/jobs/{job_id}/focus")
def focus(job_id: str, body: Focus):
    j = _job(job_id)
    with j.cond:
        j.focus_t = max(0.0, float(body.t))
        j.cond.notify_all()
    return {"ok": True, "focus": j.focus_t}


@app.get("/api/jobs/{job_id}/mix.m4a")
def mix(job_id: str):
    from .pipeline import render_mix
    j = _job(job_id)
    out = j.dir / f"mix_rev{j.rev}.m4a"
    if not out.exists():
        for old in j.dir.glob("mix_rev*.m4a"):
            old.unlink(missing_ok=True)
        render_mix(j, out)
    return FileResponse(out, media_type="audio/mp4")


@app.delete("/api/jobs/{job_id}")
def delete(job_id: str):
    if not _mgr().delete(job_id):
        raise HTTPException(404, "job not found")
    return {"ok": True}


@app.websocket("/api/live")
async def live(ws: WebSocket):
    """CONTRACT §5: binary PCM16 16 kHz in, JSON segment/audio/status out."""
    import asyncio
    import queue as _q

    from .live import LiveSession
    await ws.accept()
    sess = None
    try:
        first = await ws.receive_json()
        if first.get("type") != "start" or int(first.get("sample_rate", 16000)) != 16000:
            await ws.send_json({"type": "error", "message": "first message must be start @16000"})
            await ws.close(); return
        sess = LiveSession(state["tr"], state["tts"], title=first.get("title", ""), app=first.get("app", ""))
        sess.start()
        log.info("live session %s started (app=%s)", sess.id, sess.app)

        async def pump_out():
            while True:
                try:
                    msg = sess.out.get_nowait()
                except _q.Empty:
                    await asyncio.sleep(0.05); continue
                await ws.send_json(msg)
                if msg.get("type") == "stopped":
                    return

        sender = asyncio.create_task(pump_out())
        while True:
            m = await ws.receive()
            if m.get("type") == "websocket.disconnect":
                break
            if m.get("bytes") is not None:
                sess.feed(m["bytes"])
            elif m.get("text"):
                msg = json.loads(m["text"])
                if msg.get("type") == "ping":
                    await ws.send_json({"type": "pong"})
                elif msg.get("type") == "stop":
                    sess.stop()
                    await asyncio.wait_for(sender, timeout=120)
                    break
        sender.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        if sess:
            sess.stop()
            log.info("live session %s ended", sess.id)


def main() -> None:
    import uvicorn
    if settings.host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("refusing to bind a non-loopback address; use the SSH tunnel")
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
