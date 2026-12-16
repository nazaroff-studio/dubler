import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

from dubler import translate as tr  # noqa: E402


def test_derepeat_cuts_loop():
    t = "Все началось в прошлый четверг, когда сервис упал упал упал упал упал"
    assert tr.derepeat(t) == "Все началось в прошлый четверг, когда сервис упал"
    t2 = "и это и это и это и это"
    assert tr.derepeat(t2) == "и это"
    assert tr.derepeat("Обычная фраза без повторов.") == "Обычная фраза без повторов."


def test_salvage_unterminated_batch_like_production():
    # shape seen in the server log: "Unterminated string starting at: line 5 column 7"
    raw = ('{\n"items": [\n{\n"id": 70,\n"ru": "Все началось в прошлый четверг, когда упал сервис Аутлук. '
           'И это затронуло всех, всех, всех, всех, всех, всех')
    out = tr._salvage(raw)
    assert out == {"items": [{"id": 70, "ru": "Все началось в прошлый четверг, когда упал сервис Аутлук."}]}


def test_salvage_keeps_complete_items_and_trims_last():
    raw = ('{"items":[{"id":1,"ru":"Первая фраза."},{"id":2,"ru":"Вторая, длинная, и она обрывается '
           'посреди, посреди, посреди, посреди')
    out = tr._salvage(raw)
    ids = {i["id"]: i["ru"] for i in out["items"]}
    assert ids[1] == "Первая фраза."
    assert ids[2].startswith("Вторая") and "посреди, посреди, посреди" not in ids[2]


def test_salvage_single_and_garbage():
    assert tr._salvage('{"ru": "Короче. И ещё что-то что что что что') == {"ru": "Короче."}
    assert tr._salvage("") is None
    assert tr._salvage('{"items": [') is None


def test_chat_salvages_without_backoff(monkeypatch):
    calls = {"n": 0}
    broken = '{"items":[{"id":5,"ru":"Спрос всё ещё высокий. высокий высокий высокий высокий'

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(request.content)
        assert body["options"]["repeat_penalty"] >= 1.1
        if calls["n"] == 2:
            assert body["options"]["temperature"] == 0.0     # retry is deterministic
        return httpx.Response(200, json={"message": {"content": broken}})

    t = tr.Translator(url="http://ollama.test", model="m")
    t.client = httpx.Client(transport=httpx.MockTransport(handler))
    slept = []
    monkeypatch.setattr(tr.time, "sleep", lambda s: slept.append(s))
    res = t.translate_batch([{"id": 5, "en": "demand is still strong", "max_chars": 40, "dur": 3}], [],
                            timeout=10, attempts=2)
    assert res == {5: "Спрос всё ещё высокий."}
    assert calls["n"] == 2 and not slept                     # no backoff sleeps on JSON breakage
