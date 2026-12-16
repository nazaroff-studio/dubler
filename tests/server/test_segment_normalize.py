import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

from dubler.normalize_ru import has_problems, normalize, translit_word  # noqa: E402
from dubler.segment import Word, assign_slots, build_segments, count_vowels  # noqa: E402


def words(spec):
    """spec: list of (text, start, end)"""
    return [Word(w=" " + t, s=s, e=e) for t, s, e in spec]


def test_sentences_split_on_punctuation_and_pause():
    ws = words([("Hello", 0.0, 0.4), ("world.", 0.45, 0.9), ("This", 1.0, 1.2), ("is", 1.25, 1.4),
                ("a", 1.45, 1.5), ("test", 1.55, 1.9), ("again", 4.5, 4.9), ("now.", 5.0, 5.4)])
    segs = build_segments(ws)
    texts = [s.text_en for s in segs]
    # "Hello world." is short (<1.4 s) and close to the next → merged
    assert texts[0].startswith("Hello world. This is a test")
    # a 2.6 s pause before "again" breaks the segment even without punctuation
    assert texts[-1] == "again now."


def test_short_pause_mid_sentence_does_not_split():
    ws = words([("Just", 0, 0.3), ("three", 0.35, 0.7), ("stories.", 0.75, 1.3), ("The", 1.4, 1.6),
                ("first", 3.1, 3.4), ("story", 3.45, 3.8), ("is", 3.85, 4.0), ("about", 4.05, 4.3),
                ("dots.", 4.35, 4.9)])
    texts = [s.text_en for s in build_segments(ws)]
    assert any("The first story" in t for t in texts), texts


def test_abbreviation_does_not_end_sentence():
    ws = words([("Mr.", 0, 0.3), ("Smith", 0.35, 0.8), ("went", 0.85, 1.1), ("home", 1.15, 1.5),
                ("today", 1.55, 2.0), ("and", 2.05, 2.2), ("slept.", 2.25, 2.8)])
    segs = build_segments(ws)
    assert len(segs) == 1


def test_long_runon_is_split_near_comma_or_pause():
    spec, t = [], 0.0
    for i in range(60):
        w = f"w{i}," if i == 30 else f"w{i}"
        spec.append((w, t, t + 0.3))
        t += 0.35 if i != 30 else 0.9
    segs = build_segments(words(spec))
    assert len(segs) >= 2
    assert all(s.src_end - s.src_start <= 16.5 for s in segs)
    assert segs[0].text_en.endswith("w30,")


def test_slots_borrow_into_pause_but_not_next_phrase():
    ws = words([("One", 0, 0.5), ("two", 0.6, 1.0), ("three.", 1.1, 2.0),
                ("Four", 5.0, 5.5), ("five", 5.6, 6.0), ("six.", 6.1, 7.0)])
    segs = build_segments(ws)
    assign_slots(segs, 10.0, borrow_max=1.5, borrow_frac=0.7, gap_guard=0.08, vowel_rate=5.0, accept=1.15)
    assert segs[0].slot_end == 3.5          # 2.0 + min(1.5, 0.7*3.0)
    assert segs[1].slot_end <= 10.0 - 0.08
    assert segs[0].max_chars > 10


def test_normalize_digits_latin_symbols():
    t = normalize("В 2005 году Apple выпустила iPod, рост 15%")
    assert not has_problems(t), t
    assert "две тысячи пять" in t
    assert "процентов" in t


def test_translit_acronym_and_word():
    assert translit_word("GPU") == "джи-пи-ю"
    assert translit_word("Pixar")[0] == "П"


def test_glossary_applied_before_translit():
    t = normalize("Мы работали в NeXT", {"NeXT": "Некст"})
    assert t.endswith("Некст")


def test_count_vowels():
    assert count_vowels("Привет, мир!") == 3


def _voice(f0, sr=16000, sec=3.0):
    import numpy as np
    t = np.arange(int(sr * sec)) / sr
    x = sum(np.sin(2 * np.pi * f0 * k * t) / k for k in range(1, 8))
    return (0.2 * x * (1 + 0.3 * np.sin(2 * np.pi * 3 * t))).astype("float32")


def test_speaker_gender_from_pitch():
    from dubler.audio import speaker_gender
    assert speaker_gender(_voice(115), 16000) == "m"
    assert speaker_gender(_voice(215), 16000) == "f"
    assert speaker_gender(_voice(215, sr=24000), 24000) == "f"
