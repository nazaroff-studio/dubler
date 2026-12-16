"""EN→RU dubbing translation through a local LLM (Ollama /api/chat, JSON-schema output).

* batch of segments per request, with a sliding window of previous source/translation pairs;
* per-item length budget (characters) derived from the time slot;
* output must be TTS-ready: numbers in words with correct case, names in Cyrillic, no Latin/digits;
* `shorten()` rewrites a line that came out too long after real TTS measurement.
"""
from __future__ import annotations

import json
import logging
import re
import time

import httpx

from .config import settings

log = logging.getLogger("dubler.mt")

SYSTEM = """Ты — профессиональный переводчик закадрового дубляжа с английского на русский.
Перевод будет озвучен синтезатором речи поверх оригинального видео, в те же временные окна.

Правила:
1. Переводи смысл естественной разговорной русской речью, в регистре говорящего. Не дословно.
2. ДЛИНА: у каждого фрагмента есть max_chars — русский текст НЕ ДОЛЖЕН быть длиннее. Если не
   помещается — перефразируй короче, убирай слова-паразиты (you know, like, I mean, um),
   повторы и вводные, но сохраняй имена, числа, отрицания, условия и ключевые термины.
3. Текст для озвучки: все числа, годы, даты, проценты, деньги и единицы — СЛОВАМИ в правильном
   падеже («в 2005 году» → «в две тысячи пятом году»). Никаких цифр.
4. Никакой латиницы: имена, бренды и термины — кириллицей, как принято в русском
   (Steve Jobs → Стив Джобс, Apple → Эппл, Stanford → Стэнфорд, iPhone → Айфон).
   Аббревиатуры — как их произносят по-русски (AI → ИИ, CEO → гендиректор, NASA → НАСА).
5. Без пояснений, скобок, примечаний, эмодзи, кавычек-ёлочек вокруг всей фразы.
6. Каждый фрагмент переводится на своём месте: не переносить смысл между фрагментами.
   Если фрагмент — часть предложения, продолжающегося в следующем, сохрани грамматическую связность.
7. Фрагменты [Music], [Applause], шум и т.п. — верни пустую строку.
8. Если у фрагмента указано поле speaker («мужчина»/«женщина») — это пол говорящего: глаголы и
   прилагательные от первого лица ставь в этом роде («я рад»/«я рада», «я сказал»/«я сказала»).
Ответ — только JSON по схеме."""

SHORTEN_SYSTEM = """Ты сокращаешь русскую реплику закадрового дубляжа, чтобы она уложилась во время.
Сохрани смысл, имена, числа, отрицания и термины. Убери лишнее, перефразируй компактнее.
Числа — словами, без латиницы и цифр. Ответ — только JSON по схеме."""

_BATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "ru": {"type": "string"}},
                "required": ["id", "ru"],
            },
        }
    },
    "required": ["items"],
}
_ONE_SCHEMA = {"type": "object", "properties": {"ru": {"type": "string"}}, "required": ["ru"]}


class Translator:
    def __init__(self, url: str | None = None, model: str | None = None,
                 temperature: float | None = None):
        self.url = (url or settings.llm_url).rstrip("/")
        self.model = model or settings.llm_model
        self.temperature = settings.llm_temperature if temperature is None else temperature
        self.client = httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0))
        self.stats = {"calls": 0, "seconds": 0.0, "retries": 0}

    # ------------------------------------------------------------------ low level
    def _chat(self, system: str, user: str, schema: dict, num_predict: int = 2048, *,
              timeout: float | None = None, attempts: int = 3) -> dict:
        """One JSON-schema chat call. A JSON decode failure usually means the model fell into a
        repetition loop inside a string and hit num_predict: salvage what was translated, retry
        immediately (no backoff) at temperature 0 with a stronger repeat penalty."""
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "format": schema,
            "stream": False,
            "think": False,
            "keep_alive": "30m",
            "options": {"temperature": self.temperature, "top_p": 0.9, "num_predict": num_predict,
                        "num_ctx": 8192, "repeat_penalty": 1.1, "repeat_last_n": 128},
        }
        last_err, salvaged = None, None
        for attempt in range(attempts):
            t0 = time.time()
            content = ""
            try:
                r = self.client.post(f"{self.url}/api/chat", json=body,
                                     timeout=httpx.Timeout(timeout or 300.0, connect=10.0))
                r.raise_for_status()
                content = r.json()["message"]["content"]
                content = re.sub(r"<(think|thought)>.*?</\1>", "", content, flags=re.S).strip()
                self.stats["calls"] += 1
                self.stats["seconds"] += time.time() - t0
                return json.loads(content)
            except json.JSONDecodeError as e:
                last_err = e
                self.stats["retries"] += 1
                log.warning("LLM JSON broken (attempt %d, %.1fs): %s | raw=%r", attempt + 1,
                            time.time() - t0, e, content[:400])
                salvaged = salvaged or _salvage(content)
                body["options"].update(temperature=0.0, repeat_penalty=1.25)
            except (httpx.HTTPError, KeyError) as e:
                last_err = e
                self.stats["retries"] += 1
                log.warning("LLM call failed (attempt %d): %s", attempt + 1, e)
                if attempt + 1 < attempts:
                    time.sleep(1.0 * (attempt + 1))
        if salvaged:
            self.stats["salvaged"] = self.stats.get("salvaged", 0) + 1
            log.warning("LLM output salvaged from a broken response: %s", str(salvaged)[:200])
            return salvaged
        raise RuntimeError(f"LLM failed after retries: {last_err}")

    def health(self) -> dict:
        try:
            r = self.client.get(f"{self.url}/api/version", timeout=5)
            return {"ok": r.status_code == 200, "model": self.model, **r.json()}
        except httpx.HTTPError as e:
            return {"ok": False, "model": self.model, "error": str(e)}

    # ------------------------------------------------------------------ API
    def translate_batch(self, items: list[dict], context: list[tuple[str, str]], *,
                        title: str = "", glossary: dict[str, str] | None = None,
                        timeout: float | None = None, attempts: int = 3) -> dict[int, str]:
        """items: [{id, en, max_chars, dur}] → {id: ru}"""
        parts = []
        if title:
            parts.append(f"Видео: «{title}»")
        if glossary:
            parts.append("Глоссарий (использовать эти переводы):\n" +
                         "\n".join(f"- {k} → {v}" for k, v in glossary.items()))
        if context:
            parts.append("Предыдущие реплики (для контекста, не переводить):\n" +
                         "\n".join(f"EN: {en}\nRU: {ru}" for en, ru in context))
        payload = []
        for it in items:
            p = {"id": it["id"], "en": it["en"], "max_chars": it["max_chars"], "seconds": round(it["dur"], 1)}
            if it.get("speaker") in ("m", "f"):
                p["speaker"] = "мужчина" if it["speaker"] == "m" else "женщина"
            payload.append(p)
        parts.append("Переведи фрагменты:\n" + json.dumps(payload, ensure_ascii=False, indent=0))
        # token cap sized to the budget (~2 chars/token for Russian + JSON overhead): a looping model
        # stops after a few seconds instead of running to a fixed 400+ tokens
        cap = 48 + sum(int(it["max_chars"] / 2) + 24 for it in items)
        out = self._chat(SYSTEM, "\n\n".join(parts), _BATCH_SCHEMA, num_predict=min(cap, 256 + 160 * len(items)),
                         timeout=timeout, attempts=attempts)
        res = {}
        for it in out.get("items", []):
            try:
                res[int(it["id"])] = derepeat(str(it.get("ru", "")).strip())
            except (KeyError, ValueError, TypeError):
                continue
        missing = [it for it in items if it["id"] not in res]
        if missing and len(items) > 1:  # model dropped some ids → retry them one by one
            for it in missing:
                res.update(self.translate_batch([it], context, title=title, glossary=glossary,
                                                timeout=timeout, attempts=attempts))
        return res

    def shorten(self, en: str, ru: str, max_chars: int, *, ratio: float) -> str:
        user = (f"Оригинал: {en}\nТекущий перевод ({len(ru)} символов): {ru}\n"
                f"Озвучка длиннее окна в {ratio:.2f} раза. Сократи до {max_chars} символов или короче.")
        out = self._chat(SHORTEN_SYSTEM, user, _ONE_SCHEMA, num_predict=min(400, 40 + max_chars))
        return derepeat(str(out.get("ru", "")).strip())


# ---------------------------------------------------------------------- broken-output recovery
_ITEM_RE = re.compile(r'"id"\s*:\s*(\d+)\s*,\s*"ru"\s*:\s*"((?:[^"\\]|\\.)*)')
_RU_RE = re.compile(r'"ru"\s*:\s*"((?:[^"\\]|\\.)*)')


def _unescape(s: str) -> str:
    s = re.sub(r"\\+$", "", s)            # dangling backslash of a cut escape
    try:
        return json.loads(f'"{s}"')
    except json.JSONDecodeError:
        return s.replace('\\"', '"').replace("\\n", " ")


def derepeat(text: str, max_ngram: int = 10, repeats: int = 3) -> str:
    """Cut a degenerate loop: the first word n-gram repeated `repeats`+ times in a row is kept once."""
    words = text.split()
    for i in range(len(words)):
        for n in range(1, max_ngram + 1):
            if i + n * repeats > len(words):
                break
            chunk = words[i:i + n]
            if all(words[i + k * n:i + (k + 1) * n] == chunk for k in range(1, repeats)):
                return " ".join(words[:i + n]).rstrip(",;:—- ")
    return text


def _trim_sentence(text: str) -> str:
    """Truncated text → up to the last finished sentence (or clause) so TTS gets a clean line."""
    text = derepeat(text.strip())
    m = list(re.finditer(r"[.!?…]", text))
    if m and m[-1].end() >= len(text) * 0.25:
        return text[: m[-1].end()]
    m = list(re.finditer(r"[,;:—]", text))
    if m and m[-1].start() >= len(text) * 0.5:
        return text[: m[-1].start()]
    return text


def _salvage(content: str) -> dict | None:
    """Recover translations from a JSON response cut off at num_predict."""
    if not content:
        return None
    items = []
    for m in _ITEM_RE.finditer(content):
        ru = _unescape(m.group(2))
        terminated = content[m.end():m.end() + 1] == '"'
        ru = derepeat(ru) if terminated else _trim_sentence(ru)
        if re.search(r"[а-яА-ЯёЁ]", ru):
            items.append({"id": int(m.group(1)), "ru": ru})
    if items:
        return {"items": items}
    m = _RU_RE.search(content)
    if m:
        ru = _trim_sentence(_unescape(m.group(1)))
        if re.search(r"[а-яА-ЯёЁ]", ru):
            return {"ru": ru}
    return None
