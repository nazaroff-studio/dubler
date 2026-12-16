"""Words (with timestamps) → dub segments (sentence units) + timing slots and length budgets.

Rules (from prior art, adapted to EN→RU where word order forces whole-sentence translation):
* a segment is a sentence: closed on . ? ! (not after common abbreviations), on a pause ≥ PAUSE_BREAK,
  or force-split when it runs longer than MAX_SEG at the best internal break (comma / longest pause);
* very short sentences are merged into the previous one when the gap is small;
* slot: the clip may extend past the original phrase into the following pause (borrow), never into
  the next phrase.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

PAUSE_BREAK = 1.2       # s: silence that ends a segment at a clause boundary (, ; : —)
PAUSE_BREAK_HARD = 2.5  # s: silence that always ends a segment
MAX_SEG = 16.0          # s: force-split longer run-on sentences
TARGET_SPLIT = 9.0      # s: preferred piece length when force-splitting
MIN_SEG = 1.4           # s: shorter sentences get merged into a neighbour
MERGE_GAP = 0.6         # s: max gap for merging
MERGE_MAX = 10.0        # s: merged result must stay below this

_ABBR = {"mr.", "mrs.", "ms.", "dr.", "prof.", "st.", "vs.", "etc.", "e.g.", "i.e.", "u.s.", "u.k.",
         "inc.", "jr.", "sr.", "no.", "approx.", "a.m.", "p.m."}
_VOWELS = set("аеёиоуыэюяАЕЁИОУЫЭЮЯ")


@dataclass
class Word:
    w: str
    s: float
    e: float
    p: float = 1.0


@dataclass
class Segment:
    id: int
    src_start: float
    src_end: float
    text_en: str
    words: list[Word] = field(default_factory=list)
    slot_end: float = 0.0          # latest end for the dub clip
    max_chars: int = 0
    max_vowels: int = 0


def _ends_sentence(tok: str) -> bool:
    t = tok.strip()
    if not t:
        return False
    if t.lower() in _ABBR:
        return False
    return bool(re.search(r"[.?!…][\"')\]]*$", t))


def _text(words: list[Word]) -> str:
    s = "".join(w.w if w.w.startswith(" ") else " " + w.w for w in words).strip()
    return re.sub(r"\s+", " ", s)


def _split_long(words: list[Word]) -> list[list[Word]]:
    """Recursively split a run-on word list at the best break near TARGET_SPLIT boundaries."""
    dur = words[-1].e - words[0].s
    if dur <= MAX_SEG or len(words) < 6:
        return [words]
    best, best_score = None, -1e9
    for i in range(2, len(words) - 2):
        left = words[i - 1].e - words[0].s
        right = words[-1].e - words[i].s
        if left < 2.5 or right < 2.5:
            continue
        gap = words[i].s - words[i - 1].e
        comma = 1.0 if re.search(r"[,;:—–-]$", words[i - 1].w.strip()) else 0.0
        conj = 0.4 if words[i].w.strip().lower() in {"and", "but", "so", "because", "which", "that",
                                                    "when", "if", "or", "where", "while"} else 0.0
        balance = -abs(left - min(TARGET_SPLIT, dur / 2)) / dur
        score = 3.0 * gap + comma + conj + balance
        if score > best_score:
            best, best_score = i, score
    if best is None:
        best = len(words) // 2
    return _split_long(words[:best]) + _split_long(words[best:])


def build_segments(words: list[Word], start_id: int = 0) -> list[Segment]:
    """Group a (possibly partial) word stream into sentence segments."""
    groups: list[list[Word]] = []
    cur: list[Word] = []
    for i, w in enumerate(words):
        if cur:
            gap = w.s - cur[-1].e
            soft = bool(re.search(r"[,;:—–-]$", cur[-1].w.strip()))
            # a pause ends a segment only at a clause boundary, or when it is really long
            if gap >= PAUSE_BREAK_HARD or (gap >= PAUSE_BREAK and soft):
                groups.append(cur); cur = []
        cur.append(w)
        if _ends_sentence(w.w):
            groups.append(cur); cur = []
    if cur:
        groups.append(cur)

    pieces: list[list[Word]] = []
    for g in groups:
        pieces.extend(_split_long(g))

    merged: list[list[Word]] = []
    for g in pieces:
        d = g[-1].e - g[0].s
        if merged:
            prev = merged[-1]
            gap = g[0].s - prev[-1].e
            if (d < MIN_SEG or prev[-1].e - prev[0].s < MIN_SEG) and gap <= MERGE_GAP \
                    and (g[-1].e - prev[0].s) <= MERGE_MAX:
                merged[-1] = prev + g
                continue
        merged.append(g)

    return [Segment(id=start_id + k, src_start=g[0].s, src_end=g[-1].e, text_en=_text(g), words=g)
            for k, g in enumerate(merged) if _text(g)]


def count_vowels(text: str) -> int:
    return sum(1 for ch in text if ch in _VOWELS)


def assign_slots(segs: list[Segment], total_dur: float, *, borrow_max: float, borrow_frac: float,
                 gap_guard: float, vowel_rate: float, accept: float) -> None:
    """Compute slot_end and translation budgets. Needs the *next* segment to be known."""
    for i, s in enumerate(segs):
        nxt = segs[i + 1].src_start if i + 1 < len(segs) else total_dur
        gap = max(0.0, nxt - s.src_end)
        borrow = min(borrow_max, borrow_frac * gap)
        s.slot_end = min(nxt - gap_guard, s.src_end + borrow)
        s.slot_end = max(s.slot_end, s.src_end)  # never shorter than the phrase itself
        avail = s.slot_end - s.src_start
        # budget aims at natural pace × mild allowed speed-up
        s.max_vowels = max(2, int(avail * vowel_rate * accept))
        # chars: Russian ≈ 2.35 chars per vowel incl. spaces/punctuation
        s.max_chars = max(8, int(s.max_vowels * 2.35))
