"""Offline end-to-end run without HTTP:  python -m dubler.cli dub AUDIO --video-id X [--limit 120]

Produces <out>/job.json (manifest), clips/*.ogg and mix.m4a (original ducked + dub) for listening.
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import threading
import time
from pathlib import Path

from .config import settings


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dub")
    d.add_argument("audio")
    d.add_argument("--video-id", required=True)
    d.add_argument("--title", default="")
    d.add_argument("--limit", type=float, default=0, help="only the first N seconds")
    d.add_argument("--spawn-tts", action="store_true", help="spawn the TTS worker from DUBLER_TTS_PYTHON")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    from .audio import probe_duration
    from .pipeline import Job, Pipeline, copy_source, render_mix
    from .translate import Translator
    from .tts_client import TTSClient

    settings.ensure()
    src = Path(args.audio)
    job_id = f"cli_{args.video_id}_{int(time.time())}"
    jdir = settings.jobs_dir / job_id
    if args.limit:
        jdir.mkdir(parents=True, exist_ok=True)
        cut = jdir / "source.ogg"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-t", str(args.limit),
                        "-ac", "1", "-ar", "24000", "-c:a", "libopus", "-b:a", "48k", str(cut)], check=True)
        src_in = cut
    else:
        src_in = copy_source(src, jdir)
    job = Job(job_id, args.video_id, args.title, src_in, probe_duration(src_in))

    tts = TTSClient()
    if args.spawn_tts:
        (settings.home / "logs").mkdir(exist_ok=True)
        tts.start(); tts.wait_ready(900)
    if not tts.healthy():
        raise SystemExit(f"TTS worker not reachable at {tts.url}")
    tr = Translator()

    stop = threading.Event()

    def reporter():
        while not stop.wait(5):
            s = job.summary()
            print(f"[{time.strftime('%X')}] {s['status']} ready_until={s['ready_until']:.1f}/"
                  f"{job.duration:.0f}s progress={s['progress']} vowel_rate={job.vowel_rate}", flush=True)
    threading.Thread(target=reporter, daemon=True).start()
    Pipeline(job, tr, tts).run(wait=True)
    stop.set()
    job.save(force=True)
    out = render_mix(job, jdir / "mix.m4a")
    segs = job.segments
    ready = [s for s in segs if s["status"] == "ready"]
    rates = sorted(s["rate"] for s in ready)
    report = {
        "job_dir": str(jdir), "duration": job.duration, "segments": len(segs), "ready": len(ready),
        "failed": sum(1 for s in segs if s["status"] == "failed"),
        "skipped": sum(1 for s in segs if s["status"] == "skipped"),
        "timings": job.timings, "rtf_total": round(job.timings.get("total_s", 0) / max(job.duration, 1), 3),
        "rate_p50": rates[len(rates) // 2] if rates else None,
        "rate_p90": rates[int(len(rates) * 0.9)] if rates else None,
        "rate_max": rates[-1] if rates else None,
        "stretched_gt_1_15": sum(1 for r in rates if r > 1.15),
        "shortened": sum(1 for s in ready if s.get("shortened")),
        "overflow_into_next": sum(1 for a, b in zip(segs, segs[1:])
                                  if a["status"] == "ready" and a["end"] > b["src_start"] + 0.05),
        "vowel_rate": job.vowel_rate, "llm": tr.stats, "mix": str(out),
    }
    (jdir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
