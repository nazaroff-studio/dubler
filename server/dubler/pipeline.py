"""Job state + the per-job processing pipeline (ASR → MT → TTS/fit), run as three cooperating threads.

ASR streams words; finished sentences become segments immediately, so translation and synthesis
of the beginning start while the rest is still being transcribed. TTS picks the next segment by
priority (after the viewer's focus position first), which keeps `ready_until` ahead of playback.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
import traceback
from dataclasses import asdict
from pathlib import Path

import numpy as np

from . import audio
from .config import settings
from .normalize_ru import has_problems, normalize
from .segment import Segment, Word, assign_slots, build_segments, count_vowels

log = logging.getLogger("dubler.pipeline")

TTS_BATCH = int(__import__("os").environ.get("DUBLER_TTS_BATCH", "4"))

SEG_FIELDS = ("id", "src_start", "src_end", "slot_end", "text_en", "max_chars", "text_ru", "tts_text",
              "status", "start", "end", "audio", "audio_dur", "rate", "natural_dur", "shortened", "error", "ref_wav",
              "ref_text", "gender")


class Job:
    def __init__(self, job_id: str, video_id: str, title: str, src_path: Path, duration: float,
                 source_url: str = "", options: dict | None = None):
        self.job_id = job_id
        self.video_id = video_id
        self.title = title
        self.dir = settings.jobs_dir / job_id
        self.src_path = src_path
        self.duration = duration
        self.source_url = source_url
        self.options = options or {}
        self.status = "queued"
        self.error: str | None = None
        self.segments: list[dict] = []
        self.asr_done = False
        self.asr_t = 0.0
        self.rev = 0
        self.created = time.time()
        self.focus_t = 0.0
        self.vowel_rate = settings.vowel_rate
        self.ref: dict | None = None
        self.timings: dict = {}
        self.cond = threading.Condition()
        self._dirty_at = 0.0
        self.cancelled = False

    # ------------------------------------------------------------ persistence
    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("job_id", "video_id", "title", "duration", "source_url",
                                              "options", "status", "error", "asr_done", "rev",
                                              "created", "vowel_rate", "ref", "timings")} | {
            "src_path": str(self.src_path), "segments": self.segments}

    @classmethod
    def from_dict(cls, d: dict) -> "Job":
        j = cls(d["job_id"], d["video_id"], d.get("title", ""), Path(d["src_path"]), d["duration"],
                d.get("source_url", ""), d.get("options"))
        for k in ("status", "error", "asr_done", "rev", "created", "vowel_rate", "ref", "timings"):
            if k in d:
                setattr(j, k, d[k])
        j.segments = d.get("segments", [])
        return j

    def save(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._dirty_at < 1.0:
            return
        self._dirty_at = now
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / "job.json.tmp"
        with self.cond:
            data = json.dumps(self.to_dict(), ensure_ascii=False)
        tmp.write_text(data, encoding="utf-8")
        tmp.replace(self.dir / "job.json")

    # ------------------------------------------------------------ views
    def ready_until(self) -> float:
        for s in self.segments:
            if s["status"] not in ("ready", "failed", "skipped"):
                return s["src_start"]
        return self.duration if self.asr_done else (self.segments[-1]["slot_end"] if self.segments else 0.0)

    def progress(self) -> dict:
        n = len(self.segments) or 1
        mt = sum(1 for s in self.segments if s["status"] not in ("asr",)) / n
        tts = sum(1 for s in self.segments if s["status"] in ("ready", "failed", "skipped")) / n
        asr = 1.0 if self.asr_done else min(0.99, self.asr_t / max(self.duration, 1))
        if not self.asr_done:
            mt *= asr; tts *= asr
        return {"asr": round(asr, 3), "mt": round(mt, 3), "tts": round(tts, 3)}

    def summary(self) -> dict:
        with self.cond:
            return {"job_id": self.job_id, "video_id": self.video_id, "title": self.title,
                    "status": self.status, "duration": self.duration,
                    "ready_until": round(self.ready_until(), 2), "progress": self.progress(),
                    "error": self.error, "rev": self.rev}

    def manifest(self, since_rev: int | None = None) -> dict:
        m = self.summary()
        if since_rev is not None and since_rev >= m["rev"]:
            return m | {"segments": [], "unchanged": True}
        with self.cond:
            segs = [{"id": s["id"], "start": s.get("start") or s["src_start"],
                     "end": s.get("end") or s["slot_end"], "src_start": s["src_start"],
                     "src_end": s["src_end"], "text_en": s["text_en"], "text_ru": s.get("text_ru"),
                     "status": "ready" if s["status"] == "ready" else
                               ("failed" if s["status"] in ("failed", "skipped") else "pending"),
                     "audio": s.get("audio"), "audio_dur": s.get("audio_dur"), "rate": s.get("rate")}
                    for s in self.segments]
        return m | {"segments": segs}

    def bump(self) -> None:
        """Call with self.cond held."""
        self.rev += 1
        self.cond.notify_all()


# ====================================================================== pipeline
class Pipeline:
    def __init__(self, job: Job, translator, tts, asr_fn=None):
        self.job = job
        self.tr = translator
        self.tts = tts
        self.asr_fn = asr_fn
        self.threads: list[threading.Thread] = []
        self.clips = job.dir / "clips"
        self.work = job.dir / "work"

    # ---------------------------------------------------------------- driver
    def run(self, wait: bool = True) -> None:
        j = self.job
        self.clips.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)
        j.timings.setdefault("t_start", time.time())
        for name, fn in (("asr", self._asr_loop), ("mt", self._mt_loop), ("tts", self._tts_loop)):
            t = threading.Thread(target=self._guard(fn), name=f"{j.job_id}-{name}", daemon=True)
            t.start(); self.threads.append(t)
        if wait:
            for t in self.threads:
                t.join()

    def _guard(self, fn):
        def wrapped():
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                log.error("job %s %s crashed: %s", self.job.job_id, fn.__name__, traceback.format_exc())
                with self.job.cond:
                    self.job.status = "error"
                    self.job.error = f"{fn.__name__}: {e}"
                    self.job.cancelled = True
                    self.job.bump()
                self.job.save(force=True)
        return wrapped

    # ---------------------------------------------------------------- ASR
    def _asr_loop(self) -> None:
        j = self.job
        if j.asr_done:
            return
        with j.cond:
            j.status = "asr"; j.segments = []; j.bump()
        wav16 = self.work / "audio16k.wav"
        if not wav16.exists():
            audio.decode(j.src_path, wav16, 16000)
        if not (self.work / "audio24k.wav").exists():
            audio.decode(j.src_path, self.work / "audio24k.wav", 24000)
        t0 = time.time()
        pending: list[Word] = []
        next_id = 0

        def finalize(segs: list[Segment], nxt_start: float | None) -> None:
            nonlocal next_id
            if not segs:
                return
            total = nxt_start if nxt_start is not None else j.duration
            assign_slots(segs, total, borrow_max=settings.borrow_max, borrow_frac=settings.borrow_frac,
                         gap_guard=settings.gap_guard, vowel_rate=j.vowel_rate, accept=settings.fit_accept)
            with j.cond:
                for s in segs:
                    d = {k: None for k in SEG_FIELDS}
                    d.update(id=next_id, src_start=round(s.src_start, 3), src_end=round(s.src_end, 3),
                             slot_end=round(s.slot_end, 3), text_en=s.text_en, max_chars=s.max_chars,
                             status="asr", shortened=0)
                    next_id += 1
                    j.segments.append(d)
                if j.status == "asr":
                    j.status = "translating"
                j.bump()

        def on_progress(t: float) -> None:
            j.asr_t = t

        words_iter = (self.asr_fn or _default_asr)(str(wav16), on_progress)
        for w in words_iter:
            if j.cancelled:
                return
            pending.append(w)
            # every few words, finalize all complete sentences except the last (it may continue)
            if len(pending) >= 12 and (pending[-1].w.strip()[-1:] in ".?!" or len(pending) % 25 == 0):
                segs = build_segments(pending)
                if len(segs) >= 2:
                    done = segs[:-1]
                    keep_from = segs[-1].words[0]
                    finalize(done, keep_from.s)
                    pending = pending[pending.index(keep_from):]
        segs = build_segments(pending)
        finalize(segs, None)
        # the last segment of each finalize batch had no knowledge of the true next start; fix slots
        self._fix_boundary_slots()
        with j.cond:
            j.asr_done = True
            j.timings["asr_s"] = round(time.time() - t0, 2)
            j.bump()
        j.save(force=True)
        log.info("job %s ASR done: %d segments in %.1fs", j.job_id, len(j.segments), time.time() - t0)

    def _fix_boundary_slots(self) -> None:
        j = self.job
        with j.cond:
            for a, b in zip(j.segments, j.segments[1:]):
                lim = b["src_start"] - settings.gap_guard
                if a["slot_end"] > lim:
                    a["slot_end"] = round(max(a["src_end"], lim), 3)

    # ---------------------------------------------------------------- MT
    def _mt_loop(self) -> None:
        j = self.job
        t0 = time.time()
        while not j.cancelled:
            with j.cond:
                todo = [s for s in j.segments if s["status"] == "asr"]
                if not todo:
                    if j.asr_done:
                        break
                    j.cond.wait(1.0)
                    continue
                if len(todo) < settings.mt_batch and not j.asr_done and \
                        (todo[0]["src_start"] > 20 or len(todo) < 3):
                    # wait for a fuller batch, except at the very start (low start-up latency)
                    j.cond.wait(0.7)
                    todo = [s for s in j.segments if s["status"] == "asr"]
                    if len(todo) < settings.mt_batch and not j.asr_done and len(todo) < 3:
                        continue
                batch = todo[: settings.mt_batch]
                done = [s for s in j.segments if s.get("text_ru") is not None]
                ctx = [(s["text_en"], s["text_ru"]) for s in done[-settings.mt_context:]]
                rate = j.vowel_rate
            items = []
            for s in batch:
                self._voice(s)
                avail = s["slot_end"] - s["src_start"]
                max_chars = max(8, int(avail * rate * settings.fit_accept * 2.35))
                s["max_chars"] = max_chars
                items.append({"id": s["id"], "en": s["text_en"], "max_chars": max_chars, "dur": avail,
                              "speaker": s.get("gender")})
            res = self.tr.translate_batch(items, ctx, title=j.title,
                                          glossary=j.options.get("glossary"))
            with j.cond:
                for s in batch:
                    ru = res.get(s["id"], "")
                    s["text_ru"] = ru
                    tts_text = normalize(ru, j.options.get("glossary")) if ru else ""
                    s["tts_text"] = tts_text
                    s["status"] = "translated" if re.search(r"[а-яА-ЯёЁ]", tts_text) else "skipped"
                if j.status == "translating":
                    j.status = "synthesizing"
                j.bump()
            j.save()
        j.timings["mt_s"] = round(time.time() - t0, 2)

    # ---------------------------------------------------------------- reference voice
    def _pick_reference(self) -> bool:
        j = self.job
        if j.ref:
            return True
        with j.cond:
            cands = [s for s in j.segments[:40] if 4.0 <= s["src_end"] - s["src_start"] <= 12.0
                     and len(s["text_en"]) > 25]
            enough = j.asr_done or (j.segments and j.segments[-1]["src_end"] > 40) or len(cands) >= 3
        if not enough:
            return False
        if not cands:
            with j.cond:
                cands = sorted(j.segments[:40], key=lambda s: -(s["src_end"] - s["src_start"]))[:1]
        if not cands:
            j.ref = {"wav": None, "text": None}
            return True
        # prefer ~6-10 s phrases from the first minutes
        best = min(cands, key=lambda s: abs((s["src_end"] - s["src_start"]) - 8.0) + s["src_start"] / 120)
        a, b = max(0.0, best["src_start"] - 0.1), min(best["src_end"] + 0.2, best["src_start"] + 12.0)
        ref = self.work / "ref.wav"
        audio.cut(self.work / "audio24k.wav", a, b, ref, 24000)
        x, sr = audio.load(ref)
        audio.save_wav(ref, audio.normalize_rms(x, -20.0), sr)
        j.ref = {"wav": str(ref), "text": best["text_en"], "start": a, "end": b}
        log.info("job %s reference voice %.1f-%.1f: %s", j.job_id, a, b, best["text_en"][:80])
        return True

    # ---------------------------------------------------------------- TTS + fit
    def _next_tts(self, k: int = 1) -> list[dict]:
        j = self.job
        cands = [s for s in j.segments if s["status"] == "translated"]
        if not cands:
            return []
        after = sorted((s for s in cands if s["slot_end"] >= j.focus_t), key=lambda s: s["src_start"])
        before = sorted((s for s in cands if s["slot_end"] < j.focus_t), key=lambda s: s["src_start"])
        return (after + before)[:k]

    def _tts_loop(self) -> None:
        j = self.job
        t0 = time.time()
        while not j.cancelled and not self._pick_reference():
            with j.cond:
                j.cond.wait(1.0)
        while not j.cancelled:
            with j.cond:
                batch = self._next_tts(TTS_BATCH)
                if not batch:
                    if j.asr_done and not any(s["status"] in ("asr", "translated") for s in j.segments):
                        break
                    j.cond.wait(1.0)
                    continue
                for seg in batch:
                    seg["status"] = "synth"
            # first pass for the whole batch in one worker call (autoregressive TTS batches well)
            first: dict[int, tuple] = {}
            try:
                outs = [str(self.work / f"tts_{s['id']}_a.wav") for s in batch]
                res = self.tts.synth_batch([self._req(s["tts_text"], o, s["id"]) for s, o in zip(batch, outs)])
                for s, o, r in zip(batch, outs, res):
                    try:
                        first[s["id"]] = self._load_trim(r.get("out_path", o))
                    except Exception as e:  # noqa: BLE001
                        log.warning("segment %s first pass unusable: %s", s["id"], e)
            except Exception as e:  # noqa: BLE001
                log.warning("batch synth failed, falling back per segment: %s", e)
            for seg in batch:
                try:
                    self._synth_fit(seg, first.get(seg["id"]))
                except Exception as e:  # noqa: BLE001 — one bad line must not kill the job
                    log.warning("segment %s failed: %s", seg["id"], e)
                    with j.cond:
                        seg["status"] = "failed"; seg["error"] = str(e)[:300]; j.bump()
                if "first_ready_s" not in j.timings and seg["status"] == "ready":
                    j.timings["first_ready_s"] = round(time.time() - j.timings["t_start"], 2)
            j.save()
        with j.cond:
            if not j.cancelled:
                j.status = "done"
                j.timings["tts_s"] = round(time.time() - t0, 2)
                j.timings["total_s"] = round(time.time() - j.timings["t_start"], 2)
            j.bump()
        j.save(force=True)

    # ---------------------------------------------------------------- per-speaker voice
    REF_MIN, REF_MAX = 2.5, 10.0

    def _voice(self, s: dict) -> None:
        """Per-segment voice reference cut from the segment itself (so every speaker keeps their own
        voice — no diarization needed) + speaker gender from pitch for grammatical agreement.
        Short segments inherit from the previous one (usually the same speaker)."""
        if s.get("ref_wav") is not None:
            return
        if not hasattr(self, "_a24"):
            self._a24 = audio.load(self.work / "audio24k.wav")
            self._prev_voice = (None, None, None)
        x, sr = self._a24
        a, b = s["src_start"], s["src_end"]
        clip = x[int(max(0, a - 0.05) * sr): int((b + 0.1) * sr)]
        prev_wav, prev_text, prev_g = self._prev_voice
        ref = self.work / f"ref_{s['id']}.wav"
        audio.save_wav(ref, audio.normalize_rms(clip[: int(self.REF_MAX * sr)], -20.0), sr)
        g = self.tts.gender(str(ref)) if hasattr(self.tts, "gender") else None
        if self.REF_MIN <= b - a <= self.REF_MAX:
            wav, text = str(ref), s["text_en"]
        else:
            ref.unlink(missing_ok=True)
            wav, text = prev_wav, prev_text
        g = g or prev_g
        s["ref_wav"], s["ref_text"], s["gender"] = wav, text, g
        self._prev_voice = (wav, text, g)

    def _req(self, text: str, out: str, seg_id: int) -> dict:
        j = self.job
        seg = next((s for s in j.segments if s["id"] == seg_id), {})
        wav = seg.get("ref_wav") or (j.ref.get("wav") if j.ref else None)
        rtext = seg.get("ref_text") if seg.get("ref_wav") else (j.ref.get("text") if j.ref else None)
        return {"text": text, "out_path": out, "ref_wav": wav, "ref_text": rtext, "speed": 1.0,
                "target_dur": None, "seed": seg_id}

    @staticmethod
    def _load_trim(path: str) -> tuple[np.ndarray, int, float]:
        x, sr = audio.load(path)
        x = audio.trim_silence(x, sr)
        if x.size < sr * 0.15:
            raise RuntimeError("TTS produced (near) silence")
        return x, sr, x.size / sr

    def _synth(self, text: str, seg_id: int, tag: str) -> tuple[np.ndarray, int, float]:
        out = str(self.work / f"tts_{seg_id}_{tag}.wav")
        r = self.tts.synth_batch([self._req(text, out, seg_id)])[0]
        return self._load_trim(r.get("out_path", out))

    def _synth_fit(self, seg: dict, first: tuple | None = None) -> None:
        j = self.job
        text = seg["tts_text"]
        avail = max(0.3, seg["slot_end"] - seg["src_start"])
        x, sr, dur = first if first else self._synth(text, seg["id"], "a")
        natural = dur
        # calibrate speech rate (vowels per second) with an EMA — feeds future MT budgets
        v = count_vowels(text)
        if v >= 6 and dur > 0.8:
            j.vowel_rate = round(0.8 * j.vowel_rate + 0.2 * (v / dur), 3)
        ratio = dur / avail
        shortened = 0
        while ratio > settings.fit_accept and shortened < 2 and self.tr is not None:
            target = int(len(text) / ratio * 0.95)
            try:
                new_ru = self.tr.shorten(seg["text_en"], text, target, ratio=ratio)
            except Exception as e:  # noqa: BLE001
                log.warning("shorten failed: %s", e); break
            new_text = normalize(new_ru, j.options.get("glossary"))
            shortened += 1
            if not new_text or len(new_text) >= len(text) or has_problems(new_text) \
                    or not re.search(r"[а-яА-ЯёЁ]", new_text):
                continue
            x2, sr2, d2 = self._synth(new_text, seg["id"], f"s{shortened}")
            if d2 < dur:
                x, sr, dur, text = x2, sr2, d2, new_text
                with j.cond:
                    seg["text_ru"] = new_ru
                ratio = dur / avail
        rate = 1.0
        caps = (getattr(self.tts, "caps", None) or {}).get("caps", {})
        if ratio > 1.0 and caps.get("target_duration"):
            # engine can speak faster natively (no waveform stretch); cap like the stretch path
            target = max(avail, dur / settings.fit_hard_max)
            out = str(self.work / f"tts_{seg['id']}_td.wav")
            req = self._req(text, out, seg["id"]) | {"target_dur": round(target, 3)}
            try:
                r = self.tts.synth_batch([req])[0]
                x2, sr2, d2 = self._load_trim(r.get("out_path", out))
                if d2 < dur:
                    rate = dur / d2
                    x, sr, dur = x2, sr2, d2
                    ratio = dur / avail
            except Exception as e:  # noqa: BLE001
                log.warning("target_dur resynth failed for %s: %s", seg["id"], e)
        x = audio.normalize_rms(x, -19.0)
        base = self.work / f"fit_{seg['id']}.wav"
        audio.save_wav(base, x, sr)
        if ratio > 1.0:
            extra = max(1.0, min(ratio * 1.01, settings.fit_hard_max / rate))
            rate *= extra
            stretched = self.work / f"fit_{seg['id']}_r.wav"
            audio.stretch(base, stretched, extra)
            base = stretched
            dur = audio.probe_duration(base) or dur / rate
        clip = self.clips / f"{seg['id']}.ogg"
        audio.encode_opus(base, clip, settings.clip_bitrate)
        with j.cond:
            seg.update(tts_text=text, status="ready", start=seg["src_start"],
                       end=round(seg["src_start"] + dur, 3), audio=f"clips/{seg['id']}.ogg",
                       audio_dur=round(dur, 3), rate=round(rate, 3), natural_dur=round(natural, 3),
                       shortened=shortened)
            j.bump()


def _default_asr(wav: str, cb):
    from .asr import transcribe_words
    return transcribe_words(wav, cb)


# ====================================================================== offline rendering
def render_mix(job: Job, out_path: Path, duck: float = 0.2, dub_gain: float = 1.0) -> Path:
    """Original (ducked under dub) + dub clips → one file, for listening/QA."""
    src, sr = audio.load(job.dir / "work" / "audio24k.wav")
    dub = np.zeros_like(src)
    mask = np.zeros_like(src)
    for s in job.segments:
        if s["status"] != "ready":
            continue
        tmp = job.dir / "work" / f"_dec_{s['id']}.wav"
        audio.decode(job.dir / s["audio"], tmp, sr)
        x, _ = audio.load(tmp)
        tmp.unlink(missing_ok=True)
        a = int(s["start"] * sr)
        b = min(len(dub), a + len(x))
        if b <= a:
            continue
        dub[a:b] += x[: b - a] * dub_gain
        mask[max(0, a - int(0.15 * sr)): min(len(mask), b + int(0.3 * sr))] = 1.0
    # smooth the duck envelope (≈80 ms)
    k = int(0.08 * sr)
    env = np.convolve(mask, np.ones(k) / k, mode="same")
    gain = 1.0 - (1.0 - duck) * env
    mix = src * gain + dub
    pk = float(np.abs(mix).max() or 1.0)
    if pk > 0.98:
        mix *= 0.98 / pk
    wav = out_path.with_suffix(".wav")
    audio.save_wav(wav, mix, sr)
    if out_path.suffix != ".wav":
        audio._run(["-i", str(wav), "-c:a", "aac", "-b:a", "128k", str(out_path)])
        wav.unlink(missing_ok=True)
    return out_path


def copy_source(src: Path, job_dir: Path) -> Path:
    job_dir.mkdir(parents=True, exist_ok=True)
    dst = job_dir / ("source" + src.suffix)
    if src.resolve() != dst.resolve():
        shutil.copyfile(src, dst)
    return dst
