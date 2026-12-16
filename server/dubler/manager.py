"""Job registry: create/lookup/resume jobs, run one pipeline at a time per job."""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
from pathlib import Path

from .config import settings
from .pipeline import Job, Pipeline, copy_source

log = logging.getLogger("dubler.manager")

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


class Manager:
    def __init__(self, translator, tts):
        self.tr = translator
        self.tts = tts
        self.jobs: dict[str, Job] = {}
        self.by_video: dict[str, str] = {}
        self.lock = threading.Lock()
        settings.ensure()

    def load_existing(self) -> None:
        for f in sorted(settings.jobs_dir.glob("*/job.json")):
            try:
                j = Job.from_dict(json.loads(f.read_text(encoding="utf-8")))
            except Exception as e:  # noqa: BLE001
                log.warning("skip broken job %s: %s", f, e); continue
            self.jobs[j.job_id] = j
            if j.status != "error":
                self.by_video[j.video_id] = j.job_id
            if j.status not in ("done", "error"):
                log.info("resuming job %s (%s)", j.job_id, j.status)
                for s in j.segments:  # in-flight states are not persisted reliably
                    if s["status"] == "synth":
                        s["status"] = "translated"
                self._start(j)

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def find_video(self, video_id: str) -> Job | None:
        jid = self.by_video.get(video_id)
        return self.jobs.get(jid) if jid else None

    def create(self, *, video_id: str, title: str, upload: Path, duration: float, source_url: str,
               options: dict | None, force: bool) -> Job:
        if not VIDEO_ID_RE.match(video_id):
            raise ValueError("bad video_id")
        with self.lock:
            old = self.find_video(video_id)
            if old and not force and old.status != "error":
                upload.unlink(missing_ok=True)
                return old
            if old:
                old.cancelled = True
            n = 1 + sum(1 for j in self.jobs.values() if j.video_id == video_id)
            job_id = f"j_{video_id}_{n}"
            jdir = settings.jobs_dir / job_id
            src = copy_source(upload, jdir)
            upload.unlink(missing_ok=True)
            if duration <= 0:
                from .audio import probe_duration
                duration = probe_duration(src)
            j = Job(job_id, video_id, title, src, duration, source_url, options)
            self.jobs[job_id] = j
            self.by_video[video_id] = job_id
        j.save(force=True)
        self._start(j)
        return j

    def _start(self, j: Job) -> None:
        p = Pipeline(j, self.tr, self.tts)
        threading.Thread(target=p.run, kwargs={"wait": True}, name=f"job-{j.job_id}", daemon=True).start()

    def delete(self, job_id: str) -> bool:
        with self.lock:
            j = self.jobs.pop(job_id, None)
            if not j:
                return False
            j.cancelled = True
            if self.by_video.get(j.video_id) == job_id:
                self.by_video.pop(j.video_id, None)
        time.sleep(0.2)
        shutil.rmtree(j.dir, ignore_errors=True)
        return True
