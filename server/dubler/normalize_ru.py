"""Deterministic fallback normalisation of Russian text before TTS.

The translation LLM is instructed to output TTS-ready text (numbers in words with the correct case,
names in Cyrillic). This module catches what slips through: digits, Latin letters, symbols.
"""
from __future__ import annotations

import re

try:
    from num2words import num2words
except ImportError:  # pragma: no cover
    num2words = None

_LAT_DIGRAPHS = [
    ("sch", "ш"), ("tch", "ч"), ("sh", "ш"), ("ch", "ч"), ("th", "т"), ("ph", "ф"), ("wh", "у"),
    ("ck", "к"), ("qu", "кв"), ("ee", "и"), ("oo", "у"), ("ea", "и"), ("ou", "ау"), ("ai", "эй"),
    ("ay", "эй"), ("oy", "ой"), ("kh", "х"), ("zh", "ж"), ("ts", "ц"), ("yu", "ю"), ("ya", "я"),
]
_LAT = {
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и",
    "j": "дж", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р",
    "s": "с", "t": "т", "u": "у", "v": "в", "w": "у", "x": "кс", "y": "й", "z": "з",
}
_LETTER_NAMES = {
    "a": "эй", "b": "би", "c": "си", "d": "ди", "e": "и", "f": "эф", "g": "джи", "h": "эйч",
    "i": "ай", "j": "джей", "k": "кей", "l": "эл", "m": "эм", "n": "эн", "o": "оу", "p": "пи",
    "q": "кью", "r": "ар", "s": "эс", "t": "ти", "u": "ю", "v": "ви", "w": "дабл-ю", "x": "экс",
    "y": "уай", "z": "зед",
}
_SYMBOLS = {"%": " процентов", "&": " и ", "$": " долларов", "€": " евро", "+": " плюс ", "=": " равно ",
            "@": " собака ", "#": " номер "}


def translit_word(word: str) -> str:
    if word.isupper() and 1 < len(word) <= 5:  # acronym → letter names
        return "-".join(_LETTER_NAMES.get(c.lower(), c) for c in word)
    w = word.lower()
    out, i = [], 0
    while i < len(w):
        for lat, cyr in _LAT_DIGRAPHS:
            if w.startswith(lat, i):
                out.append(cyr); i += len(lat); break
        else:
            out.append(_LAT.get(w[i], w[i])); i += 1
    res = "".join(out)
    return res.capitalize() if word[:1].isupper() else res


def _num(m: re.Match) -> str:
    s = m.group(0).replace(" ", "").replace(",", ".")
    if num2words is None:
        return s
    try:
        if "." in s:
            a, b = s.split(".", 1)
            return f"{num2words(int(a), lang='ru')} целых {num2words(int(b), lang='ru')}"
        return num2words(int(s), lang="ru")
    except (ValueError, NotImplementedError, OverflowError):
        return s


def normalize(text: str, glossary: dict[str, str] | None = None) -> str:
    t = text
    if glossary:
        for en, ru in sorted(glossary.items(), key=lambda kv: -len(kv[0])):
            t = re.sub(rf"\b{re.escape(en)}\b", ru, t, flags=re.IGNORECASE)
    for sym, word in _SYMBOLS.items():
        t = t.replace(sym, word)
    t = re.sub(r"\d+(?:[.,]\d+)?", _num, t)
    t = re.sub(r"[A-Za-z]+", lambda m: translit_word(m.group(0)), t)
    t = re.sub(r"[«»\"“”„*_~<>\[\]{}|\\/^`]", " ", t)
    t = re.sub(r"\(([^)]*)\)", r", \1,", t)
    t = re.sub(r"\s+([,.!?…:;])", r"\1", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def has_problems(text: str) -> bool:
    return bool(re.search(r"[A-Za-z0-9]", text))
