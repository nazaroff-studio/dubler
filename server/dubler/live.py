"""Live (streaming) dubbing session for captured audio — CONTRACT §5.

Phrase cutting uses *rolling ASR*: every TICK the open (uncommitted) audio is re-transcribed with word
timestamps; a phrase is committed at a sentence end (. ? !) that is followed by more audio, or — once
the open audio is longer than SOFT_MAX — at the best clause break (comma / longest inter-word gap),
or when trailing silence shows the speaker stopped. Committed phrases go to a second thread that runs
MT → TTS (sized to the phrase) so cutting never waits for synthesis.
"""
from __future__ import annotations

import base64
import logging
import queue
import re
import threading
import time
import uuid
from pathlib import Path

import numpy as np

from . import audio
from .config import settings
from .normalize_ru import normalize
from .segment import count_vowels

log = logging.getLogger("dubler.live")

SR = 16000
TICK = 0.5            # s between rolling ASR passes
MIN_OPEN = 1.2        # s of open audio before we try to cut
SOFT_MAX = 6.0        # s: after this, cut at a clause break

TAIL_GUARD = 0.35     # s: a sentence end must be followed by this much audio (word may continue)
END_SIL = 0.6         # s of trailing silence (no words) that closes the phrase
FIT_MAX = 1.25        # dub may be at most this × phrase duration
LIVE_MT_TIMEOUT = 10.0  # s per LLM attempt in live mode
STALE_TTS = 12.0      # s: phrase older than this vs the live stream → subtitle only (client drops >15 s)
STALE_MT = 14.0       # s: predicted arrival lag above this → don't translate either, just catch up
EST_MT = 2.5          # s: typical live translation time (Gemma 12B)
EST_TTS_RTF = 0.6     # synthesis time per second of phrase
REF_MIN = 2.5         # s: phrases at least this long become their own voice reference
REF_MAX = 10.0        # s: reference cap (F5: ref + output must fit one chunk)


class LiveSession:
    def __init__(self, translator, tts, title: str = "", app: str = ""):
        self.id = "l_" + uuid.uuid4().hex[:10]
        self.tr = translator
        self.tts = tts
        self.title = title
        self.app = app
        self.buf = np.zeros(0, dtype=np.float32)   # uncommitted audio
        self.buf_t0 = 0.0                           # stream time of buf[0]
        self.total = 0
        self.lock = threading.Lock()
        self.out: queue.Queue = queue.Queue()
        self.work: queue.Queue = queue.Queue()
        self.tts_q: queue.Queue = queue.Queue()
        self.last_gender: str | None = None
        self.last_key: str | None = None
        self.skipped = 0
        self.last_t1 = -1e9
        self.stop_ev = threading.Event()
        self.ctx: list[tuple[str, str]] = []
        self.ref: dict | None = None
        self.n = 0
        self.dir = settings.home / "live" / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.vowel_rate = settings.vowel_rate + 0.4
        self.t_wall0: float | None = None
        self.threads = [threading.Thread(target=self._cut_loop, name=self.id + "-cut", daemon=True),
                        threading.Thread(target=self._dub_loop, name=self.id + "-dub", daemon=True)]

    # ------------------------------------------------------------ input
    def start(self) -> None:
        for t in self.threads:
            t.start()

    def feed(self, pcm_s16: bytes) -> None:
        x = np.frombuffer(pcm_s16, dtype="<i2").astype(np.float32) / 32768.0
        with self.lock:
            if self.t_wall0 is None:
                self.t_wall0 = time.time()
            self.buf = np.concatenate([self.buf, x])
            self.total += x.size

    def stop(self) -> None:
        self.stop_ev.set()

    # ------------------------------------------------------------ cutting
    def _cut_loop(self) -> None:
        from .asr import get_model
        model = get_model()
        self.out.put({"type": "ready", "session": self.id})
        last_status = 0.0
        try:
            while True:
                time.sleep(TICK)
                flush = self.stop_ev.is_set()
                with self.lock:
                    buf, t0 = self.buf.copy(), self.buf_t0
                dur = buf.size / SR
                if dur < MIN_OPEN and not flush:
                    continue
                if dur < 0.3:
                    if flush:
                        break
                    continue
                words = self._words(model, buf)
                if not words:
                    if dur > 3.0:            # silence/music only: drop old audio, keep 1 s
                        self._consume(buf.size - SR)
                    if flush:
                        break
                    continue
                cut = self._choose_cut(words, dur, flush)
                if cut is not None:
                    k, cut_t = cut
                    phrase = words[: k + 1]
                    text = re.sub(r"\s+", " ", "".join(w[0] for w in phrase)).strip()
                    a = max(0.0, phrase[0][1] - 0.1)
                    seg_t0, seg_t1 = t0 + phrase[0][1], t0 + phrase[-1][2]
                    clip = buf[int(a * SR): int(min(dur, cut_t + 0.05) * SR)]
                    self._consume(int(cut_t * SR))
                    from .asr import is_stock, norm
                    key = norm(text)
                    repeat = key == self.last_key and seg_t0 - self.last_t1 < 15
                    if key and not repeat and not (is_stock(text) and seg_t0 - self.last_t1 > 20):
                        self.n += 1
                        self.work.put((self.n, text, seg_t0, seg_t1, clip))
                    self.last_key, self.last_t1 = key, seg_t1
                if time.time() - last_status > 2:
                    last_status = time.time()
                    self.out.put({"type": "status", "lag": round(self.total / SR - self.buf_t0, 2),
                                  "queue": self.work.qsize()})
                if flush and cut is None:
                    break
        finally:
            self.work.put(None)

    @staticmethod
    def _words(model, buf: np.ndarray) -> list[tuple[str, float, float]]:
        from .asr import collapse_repeats, is_hallucination
        # VAD first: music / applause / silence never reaches Whisper (that is where it invents
        # "Thank you. Thank you. ..." at the end of a video). Timestamps stay in buffer time.
        segs, _ = model.transcribe(buf, language="en", beam_size=1, vad_filter=True,
                                   vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 150},
                                   word_timestamps=True, condition_on_previous_text=False, temperature=0.0)
        out = []
        for s in segs:
            ws = [w for w in (s.words or []) if w.word.strip()]
            if is_hallucination(s.text, avg_logprob=s.avg_logprob, no_speech_prob=s.no_speech_prob,
                                compression_ratio=s.compression_ratio, word_probs=[w.probability for w in ws]):
                continue
            out.extend((w.word, float(w.start), float(w.end)) for w in ws)
        return collapse_repeats(out)

    @staticmethod
    def _choose_cut(words, dur: float, flush: bool):
        """Return (index of last word in phrase, cut time in buffer seconds) or None."""
        last_end = words[-1][2]
        if flush or dur - last_end >= END_SIL:                      # speaker paused / stream ended
            return len(words) - 1, min(dur, last_end + 0.15)
        safe = [i for i, w in enumerate(words) if w[2] <= dur - TAIL_GUARD]
        if not safe:
            return None
        for i in reversed(safe):                                     # latest complete sentence
            if re.search(r"[.?!…][\"')\]]*$", words[i][0].strip()) and i < len(words) - 1:
                return i, (words[i][2] + words[i + 1][1]) / 2
        open_len = words[safe[-1]][2] - words[0][1]
        if open_len < SOFT_MAX:
            return None
        cands = [i for i in safe if words[i][2] - words[0][1] >= 2.0 and i < len(words) - 1]
        if not cands:
            return None
        commas = [i for i in cands if re.search(r"[,;:—–-]$", words[i][0].strip())]
        if commas:
            i = commas[-1]
        else:
            i = max(cands, key=lambda j: (words[j + 1][1] - words[j][2]) + 0.02 * j)
        return i, (words[i][2] + words[i + 1][1]) / 2

    def _consume(self, n: int) -> None:
        with self.lock:
            n = min(n, self.buf.size)
            self.buf = self.buf[n:]
            self.buf_t0 += n / SR

    # ------------------------------------------------------------ MT → TTS (two-stage pipeline)
    # MT of phrase N+1 runs while TTS of phrase N is synthesizing. MT stays sequential so each
    # translation still sees the previous one as context; throughput = max(MT, TTS), not MT + TTS.
    def _dub_loop(self) -> None:
        tts_thread = threading.Thread(target=self._tts_loop, name=self.id + "-tts", daemon=True)
        tts_thread.start()
        done = False
        while not done:
            items = [self.work.get()]
            while True:  # drain the backlog: short phrases waiting together get merged
                try:
                    items.append(self.work.get_nowait())
                except queue.Empty:
                    break
            if items[-1] is None:
                done = True
                items.pop()
            for group in _merge(items):
                try:
                    self._translate(*group)
                except Exception as e:  # noqa: BLE001
                    log.exception("live MT failed")
                    self.out.put({"type": "error", "message": str(e)[:300]})
        self.tts_q.put(None)
        tts_thread.join()
        self.out.put({"type": "stopped"})

    def _phrase_ref(self, sid: int, en: str, clip: np.ndarray, dur: float) -> dict | None:
        """Clone the voice from the phrase itself (each speaker gets their own voice, no diarization).
        Short phrases reuse the last good reference — usually the same speaker."""
        if REF_MIN <= dur <= REF_MAX:
            ref = self.dir / f"ref_{sid}.wav"
            audio.save_wav(ref, audio.normalize_rms(clip[: int(REF_MAX * SR)], -20.0), SR)
            self.ref = {"wav": str(ref), "text": en, "sid": sid}
        return self.ref or _default_ref()

    def _stream_now(self) -> float:
        return self.total / SR

    def _translate(self, sid: int, en: str, t0: float, t1: float, clip: np.ndarray) -> None:
        dur = max(0.4, t1 - t0)
        # would it still be voiced in time? (client drops clips older than 15 s by t0)
        eta = self._stream_now() - t0 + EST_MT + EST_TTS_RTF * dur
        if eta > STALE_MT:      # behind (e.g. after an LLM hiccup): skip it entirely and catch up
            self.skipped += 1
            log.info("live %s: skip stale phrase %d (%.1fs behind, eta %.1fs)", self.id, sid,
                     self._stream_now() - t0, eta)
            self.out.put({"type": "segment", "id": sid, "t0": round(t0, 2), "t1": round(t1, 2), "en": en,
                          "ru": "", "skipped": "stale"})
            return
        gpath = self.dir / f"ph_{sid}.wav"
        audio.save_wav(gpath, clip, SR)
        gender = self.tts.gender(str(gpath)) if hasattr(self.tts, "gender") else None
        gpath.unlink(missing_ok=True)
        if gender:
            self.last_gender = gender
        gender = gender or self.last_gender
        ref = self._phrase_ref(sid, en, clip, dur)
        avail = dur + 0.3
        max_chars = max(8, int(avail * self.vowel_rate * 1.15 * 2.35))
        tm = time.time()
        res = self.tr.translate_batch([{"id": sid, "en": en, "max_chars": max_chars, "dur": avail,
                                        "speaker": gender}], self.ctx[-4:], title=self.title,
                                      timeout=LIVE_MT_TIMEOUT, attempts=2)
        ru = res.get(sid, "").strip()
        self.out.put({"type": "segment", "id": sid, "t0": round(t0, 2), "t1": round(t1, 2), "en": en, "ru": ru,
                      "speaker": gender, "mt_s": round(time.time() - tm, 2)})
        text = normalize(ru)
        if not text:
            return
        self.ctx.append((en, ru))
        self.tts_q.put((sid, text, t0, dur, ref, gender))

    def _tts_loop(self) -> None:
        done = False
        while not done:
            items = [self.tts_q.get()]
            while True:
                try:
                    items.append(self.tts_q.get_nowait())
                except queue.Empty:
                    break
            if items[-1] is None:
                done = True
                items.pop()
            # backlog: merge consecutive phrases of the same speaker into one synthesis call
            groups: list = []
            for it in items:
                if groups:
                    g = groups[-1]
                    if g[5] == it[5] and it[2] - (g[2] + g[3]) <= 1.0 and it[2] + it[3] - g[2] <= MERGE_MAX:
                        groups[-1] = (g[0], f"{g[1]} {it[1]}", g[2], it[2] + it[3] - g[2], g[4], g[5])
                        continue
                groups.append(it)
            for g in groups:
                try:
                    self._speak(*g)
                except Exception as e:  # noqa: BLE001
                    log.exception("live TTS failed")
                    self.out.put({"type": "error", "message": str(e)[:300]})

    def _speak(self, sid: int, text: str, t0: float, dur: float, ref: dict | None, gender) -> None:
        if self._stream_now() - t0 > STALE_TTS:
            # the client would drop this clip on arrival; spend the GPU on the next, fresh phrase
            self.skipped += 1
            log.info("live %s: skip TTS for stale phrase %d (%.1fs behind)", self.id, sid, self._stream_now() - t0)
            return
        natural = count_vowels(text) / self.vowel_rate
        target = min(max(natural, 0.5), dur * FIT_MAX)
        out = str(self.dir / f"{sid}.wav")
        ts = time.time()
        r = self.tts.synth_batch([{"text": text, "out_path": out, "ref_wav": ref and ref["wav"],
                                   "ref_text": ref and ref["text"], "speed": 1.0,
                                   "target_dur": round(target, 2), "seed": sid}])[0]
        y, sr = audio.load(r.get("out_path", out))
        y = audio.normalize_rms(audio.trim_silence(y, sr), -19.0)
        pcm = (np.clip(y, -1, 1) * 32767).astype("<i2").tobytes()
        self.out.put({"type": "audio", "id": sid, "t0": round(t0, 2), "sr": sr, "dur": round(y.size / sr, 2),
                      "tts_s": round(time.time() - ts, 2), "pcm_b64": base64.b64encode(pcm).decode()})
        Path(out).unlink(missing_ok=True)


MERGE_MAX = 8.0   # s: merged backlog phrase length cap
MERGE_GAP = 1.0   # s: only merge phrases that are close in the stream


def _merge(items: list) -> list:
    """Merge consecutive queued phrases (sid, text, t0, t1, clip) into ≤ MERGE_MAX s groups."""
    out: list = []
    for it in items:
        if out:
            sid, text, t0, t1, clip = out[-1]
            if it[2] - t1 <= MERGE_GAP and it[3] - t0 <= MERGE_MAX:
                out[-1] = (sid, f"{text} {it[1]}", t0, it[3], np.concatenate([clip, it[4]]))
                continue
        out.append(it)
    return out


def _default_ref() -> dict | None:
    p = settings.home / "bench" / "tts" / "ref" / "jobs_ref.wav"
    t = p.with_suffix(".txt")
    if p.exists() and t.exists():
        return {"wav": str(p), "text": t.read_text().strip()}
    return None
