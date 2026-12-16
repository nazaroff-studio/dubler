import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

from dubler.live import LiveSession, _merge  # noqa: E402

cut = LiveSession._choose_cut


def test_cut_at_sentence_end_followed_by_audio():
    words = [(" Hello", 0.0, 0.4), (" there.", 0.45, 0.9), (" How", 1.0, 1.2), (" are", 1.25, 1.4)]
    k, t = cut(words, dur=1.6, flush=False)
    assert k == 1 and 0.9 < t < 1.0


def test_no_cut_when_sentence_end_is_at_buffer_edge():
    words = [(" Hello", 0.0, 0.4), (" there.", 0.45, 1.4)]
    assert cut(words, dur=1.5, flush=False) is None   # word may continue / not enough tail


def test_trailing_silence_closes_phrase():
    words = [(" so", 0.0, 0.3), (" yes", 0.35, 0.7)]
    k, t = cut(words, dur=1.5, flush=False)
    assert k == 1 and abs(t - 0.85) < 1e-6


def test_long_run_on_cut_at_comma():
    words, t = [], 0.0
    for i in range(24):
        w = f" w{i}," if i == 10 else f" w{i}"
        words.append((w, t, t + 0.25)); t += 0.28
    k, _ = cut(words, dur=t + 0.1, flush=False)
    assert words[k][0] == " w10,"


def test_merge_backlog():
    c = np.zeros(10, np.float32)
    items = [(1, "a", 0.0, 1.0, c), (2, "b", 1.2, 2.0, c), (3, "c", 2.1, 9.5, c), (4, "d", 12.0, 13.0, c)]
    g = _merge(items)
    assert [x[1] for x in g] == ["a b", "c", "d"]
    assert g[0][2] == 0.0 and g[0][3] == 2.0


def test_stale_phrase_gets_no_tts(tmp_path, monkeypatch):
    import dubler.live as live
    monkeypatch.setattr(live.settings, "home", tmp_path)

    class T:
        calls = 0

        def synth_batch(self, items):
            T.calls += 1
            raise AssertionError("must not synthesize a stale phrase")

    s = live.LiveSession(translator=None, tts=T())
    s.total = int(60 * live.SR)                      # stream is at 60 s
    s._speak(1, "Привет.", t0=40.0, dur=2.0, ref=None, gender=None)   # 20 s behind
    assert T.calls == 0 and s.skipped == 1
    assert s.out.empty()


def test_stale_phrase_skips_translation_too(tmp_path, monkeypatch):
    import dubler.live as live
    monkeypatch.setattr(live.settings, "home", tmp_path)

    class Tr:
        def translate_batch(self, *a, **k):
            raise AssertionError("must not translate a phrase that can't be voiced in time")

    class Tts:
        def gender(self, wav):
            return "m"

    s = live.LiveSession(translator=Tr(), tts=Tts())
    s.total = int(50 * live.SR)                         # stream at 50 s, phrase started at 38 s
    s._translate(7, "Hello there.", 38.0, 40.0, np.zeros(int(2 * live.SR), np.float32))
    msg = s.out.get_nowait()
    assert msg["type"] == "segment" and msg["skipped"] == "stale" and s.skipped == 1
    assert s.tts_q.empty()


def test_fresh_phrase_is_translated(tmp_path, monkeypatch):
    import dubler.live as live
    monkeypatch.setattr(live.settings, "home", tmp_path)

    class Tr:
        def translate_batch(self, items, *a, **k):
            return {items[0]["id"]: "Привет."}

    class Tts:
        def gender(self, wav):
            return None

    s = live.LiveSession(translator=Tr(), tts=Tts())
    s.total = int(42 * live.SR)                         # phrase ended 2 s ago → fine
    s._translate(8, "Hello there.", 38.0, 40.0, np.zeros(int(2 * live.SR), np.float32))
    assert s.out.get_nowait()["ru"] == "Привет."
    assert s.tts_q.get_nowait()[1] == "Привет."
