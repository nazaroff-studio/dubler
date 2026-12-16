"""End-to-end pipeline run with fake ASR / LLM / TTS (no GPU). Needs ffmpeg on PATH."""
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")


class FakeTranslator:
    def __init__(self):
        self.shorten_calls = 0

    def translate_batch(self, items, context, title="", glossary=None):
        # deliberately long for item 1 to exercise the shorten loop; digits/latin to exercise normalize
        return {it["id"]: ("Очень длинная реплика " * 6 if it["id"] == 1 else f"Фраза номер {it['id']} про API")
                for it in items}

    def shorten(self, en, ru, max_chars, ratio):
        self.shorten_calls += 1
        return "Коротко."


class FakeTTS:
    """1 second of audio per 12 characters, sine tone."""
    def __init__(self):
        self.batches = []

    def _one(self, it):
        sr = 24000
        dur = max(0.3, len(it["text"]) / 12)
        t = np.arange(int(sr * dur)) / sr
        sf.write(it["out_path"], 0.3 * np.sin(2 * np.pi * 220 * t), sr)
        return {"out_path": it["out_path"], "dur": dur, "sr": sr}

    def synth_batch(self, items):
        self.batches.append(len(items))
        return [self._one(it) for it in items]


def fake_asr(wav, cb):
    from dubler.segment import Word
    t = 0.5
    for sent in range(8):
        for k in range(6):
            w = f"word{k}" + ("." if k == 5 else "")
            yield Word(w=" " + w, s=t, e=t + 0.3)
            t += 0.35
        t += 1.0
        cb(t)


def test_pipeline_runs_to_done(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBLER_HOME", str(tmp_path))
    import importlib
    import dubler.config as cfg
    importlib.reload(cfg)
    import dubler.pipeline as pl
    importlib.reload(pl)
    pl.settings = cfg.settings

    src = tmp_path / "in.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=300:d=30", str(src)], check=True)
    cfg.settings.ensure()
    job = pl.Job("j_test_1", "testvideo01", "t", src, 30.0)
    tr, tts = FakeTranslator(), FakeTTS()
    pl.Pipeline(job, tr, tts, asr_fn=fake_asr).run(wait=True)

    assert job.status == "done", job.error
    assert job.asr_done and len(job.segments) >= 4
    ready = [s for s in job.segments if s["status"] == "ready"]
    assert len(ready) == len(job.segments)
    for s in ready:
        assert (job.dir / s["audio"]).exists()
        assert "API" not in s["tts_text"]          # normalised
        assert s["rate"] <= cfg.settings.fit_hard_max + 1e-6
    assert tr.shorten_calls >= 1                   # long line triggered shortening
    assert max(tts.batches) > 1                    # batching used
    assert job.ready_until() == 30.0
    m = job.manifest()
    assert m["segments"][0]["audio"].startswith("clips/")
    assert job.manifest(since_rev=m["rev"])["unchanged"]
    out = pl.render_mix(job, tmp_path / "mix.wav")
    assert out.exists()
