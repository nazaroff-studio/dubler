import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

from dubler.asr import collapse_repeats, is_hallucination, is_stock  # noqa: E402
from dubler.segment import Word  # noqa: E402


def test_stock_detection():
    assert is_stock("Thank you. Thank you. Thank you.")
    assert is_stock("Thanks for watching!")
    assert not is_stock("Thank you for having me on the show.")


def test_outro_thank_you_loop_is_hallucination():
    assert is_hallucination("Thank you. Thank you. Thank you. Thank you.", avg_logprob=-0.3,
                            no_speech_prob=0.1, word_probs=[0.9] * 8)          # > 2 stock sentences
    assert is_hallucination("Thank you.", avg_logprob=-0.4, no_speech_prob=0.5)  # music: no-speech high
    assert is_hallucination("Thank you.", avg_logprob=-0.2, no_speech_prob=0.05, word_probs=[0.4, 0.5])


def test_real_thank_you_is_kept():
    assert not is_hallucination("Thank you.", avg_logprob=-0.15, no_speech_prob=0.02, word_probs=[0.95, 0.97])
    assert not is_hallucination("Thank you so much for having me, Brian.", avg_logprob=-0.3,
                                no_speech_prob=0.05, word_probs=[0.9] * 8)


def test_repetition_loop_by_compression():
    assert is_hallucination("we we we we we we", avg_logprob=-0.2, no_speech_prob=0.0, compression_ratio=3.1)


def test_collapse_repeats_words_and_tuples():
    ws = [Word(" Thank", 0, 0.3), Word(" you.", 0.3, 0.6), Word(" Thank", 0.7, 1.0), Word(" you.", 1.0, 1.3),
          Word(" Bye", 1.5, 1.8), Word(" now.", 1.8, 2.0)]
    out = collapse_repeats(ws)
    assert "".join(w.w for w in out) == " Thank you. Bye now."
    tup = [(" Thank", 0, 0.3), (" you.", 0.3, 0.6), (" Thank", 0.7, 1.0), (" you.", 1.0, 1.3)]
    assert len(collapse_repeats(tup)) == 2
