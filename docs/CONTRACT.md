# dubler — контракт между компонентами (v1)

EN→RU закадровый дубляж YouTube-видео с упреждающей обработкой (VOD, не live).

```
Chrome extension ──HTTP──▶ Mac helper (127.0.0.1:8790) ──ssh -L 18765──▶ GPU server (127.0.0.1:8765)
   (content script:             yt-dlp + ffmpeg (residential IP),           ASR → MT (Ollama) → TTS workers
    WebAudio-плеер,              reverse-proxy /api/* через туннель           → time-fit → клипы .ogg
    service worker: сеть)
```

Почему так: YouTube не отдаёт медиа на IP GPU-сервера (403 / «Sign in to confirm you're not a bot»
даже через прокси с датацентровым IP, проверено 2026-11-18), а с Mac свежий yt-dlp качает 15 мин аудио за ~10 с.
Сервер слушает только 127.0.0.1; с Mac к нему ходят через SSH-туннель (только ключ, без паролей). В режиме «всё на Mac» (`DUBLER_BACKEND=local`) сервер работает на самом Mac на 127.0.0.1:18765, туннеля нет.

Все времена — секунды (float) в шкале оригинального видео.

## 1. Сервер (GPU-сервер или Mac), база `http://127.0.0.1:8765`

| Метод | Путь | Описание |
|---|---|---|
| GET | `/api/health` | `{ok, version, engines:{asr, mt, tts}, gpu:{used_mb,total_mb}}` |
| GET | `/api/videos/{video_id}` | кэш: `{job_id, status}` или 404 |
| POST | `/api/jobs` | multipart: `audio` (файл), `video_id`, `title`, `duration`, `source_url`, `options` (JSON-строка, опц.), `force` ("1" — пересоздать). Ответ `{job_id, status}`. Если по `video_id` уже есть живая/готовая задача и не `force` — возвращает её. |
| GET | `/api/jobs/{job_id}` | `Job` (см. ниже) без сегментов |
| GET | `/api/jobs/{job_id}/manifest?since_rev=N` | `Manifest`; при `since_rev` ≥ текущего `rev` — те же поля, но `segments: []` и `unchanged: true` |
| GET | `/api/jobs/{job_id}/clips/{seg_id}.ogg` | Ogg/Opus mono 48 kHz, `Access-Control-Allow-Origin: *` |
| POST | `/api/jobs/{job_id}/focus` | JSON `{t}` — подсказка: синтезировать в первую очередь сегменты после `t` (перемотка) |
| GET | `/api/jobs/{job_id}/mix.m4a` | (опц.) сведённая дорожка дубляжа целиком, для отладки/офлайна |
| DELETE | `/api/jobs/{job_id}` | удалить задачу и файлы |

```jsonc
// Job
{
  "job_id": "j_UF8uR6Z6KLc_1",
  "video_id": "UF8uR6Z6KLc",
  "title": "...",
  "status": "queued|asr|translating|synthesizing|done|error",
  "duration": 904.1,
  "ready_until": 132.4,          // дубляж непрерывно готов от 0 до этой секунды
  "progress": {"asr": 1.0, "mt": 0.6, "tts": 0.3},
  "error": null,
  "rev": 57                       // растёт при любом изменении сегментов
}
// Manifest = Job + 
{
  "segments": [
    {
      "id": 12,
      "start": 41.20,             // когда начинать воспроизведение клипа
      "end": 45.90,               // слот: клип помещается в [start, end] (после подгонки)
      "src_start": 41.20, "src_end": 45.10,   // фраза оригинала
      "text_en": "...",
      "text_ru": "...",
      "status": "pending|ready|failed",
      "audio": "clips/12.ogg",    // относительно /api/jobs/{job_id}/ ; null пока не готово
      "audio_dur": 4.55,
      "rate": 1.08                // применённое ускорение (инфо)
    }
  ]
}
```

## 2. Mac helper, база `http://127.0.0.1:8790` (то, с чем говорит расширение)

| Метод | Путь | Описание |
|---|---|---|
| GET | `/helper/health` | `{ok, tunnel:"up"|"down", server: <ответ /api/health или null>}` |
| POST | `/helper/dub` | JSON `{video_id, url?, force?}` → сразу `Ingest`; работа идёт в фоне |
| GET | `/helper/ingest/{video_id}` | `Ingest` |
| * | `/api/*` | прозрачный прокси на сервер через туннель (`127.0.0.1:18765`) |

```jsonc
// Ingest
{"video_id": "UF8uR6Z6KLc", "state": "checking|downloading|uploading|done|error",
 "job_id": "j_...", "error": null, "progress": 0.4, "title": "..."}
```

Ingest: спросить `/api/videos/{id}` → если есть и не `force`, сразу `done` с job_id.
Иначе `yt-dlp -f 'ba[acodec^=opus]/ba'` → `ffmpeg -ac 1 -ar 24000 -c:a libopus -b:a 48k` → `POST /api/jobs`.
Helper сам держит туннель `ssh -N -L 18765:127.0.0.1:8765 $DUBLER_SSH_HOST`
(перезапуск при обрыве). Паролей в коде нет — только ключ.

## 3. Расширение (Chrome MV3)

* Сеть — только service worker (host_permissions `http://127.0.0.1:8790/*`, `http://localhost:8790/*`);
  контент-скрипт получает клипы как base64 через `chrome.runtime` и декодирует `decodeAudioData`.
* Плеер — WebAudio в контент-скрипте, синхронизация с `video.currentTime`; приглушение оригинала через
  `video.volume` с восстановлением; обработка pause/seek/ratechange/waiting, SPA (`yt-navigate-finish`), реклама (`#movie_player.ad-showing`).
* Пустой буфер: режим по умолчанию «ждать» — ставит видео на паузу, пока `ready_until` не обгонит
  `currentTime` на 10 с (оверлей «Готовлю дубляж…»); альтернативный режим «пропускать».

## 4. TTS-воркеры (GPU-сервер), отдельный venv на движок

Движок: `server/dubler/tts/engines/<name>.py`, класс `Engine`:

```python
class Engine:
    name: str; sample_rate: int
    supports_stress_plus: bool      # понимает '+' перед ударной гласной
    supports_speed: bool            # параметр скорости
    supports_target_duration: bool # синтез под заданную длительность
    max_ref_sec: float
    def __init__(self, device: str = "cuda", **cfg): ...
    def synth(self, text: str, ref_wav: str | None, ref_text: str | None,
              speed: float = 1.0, target_dur: float | None = None, seed: int = 0) -> tuple["np.ndarray", int]: ...
```

Воркер: `python -m dubler.tts.worker --engine <name> --port <p>` (FastAPI, 127.0.0.1):
* `GET /health` → `{engine, sample_rate, caps:{stress_plus, speed, target_duration}, vram_mb}`
* `POST /synth` `{text, ref_wav, ref_text, speed, target_dur, seed, out_path}` → пишет WAV в `out_path`,
  отвечает `{out_path, dur, sr, elapsed}`.

Пути на GPU-сервере: код `$DUBLER_HOME/app`, venv основной `$DUBLER_HOME/venv`,
TTS — `$DUBLER_HOME/venvs/tts-<engine>`, данные задач `$DUBLER_HOME/jobs_v1`,
HF-кэш `$DUBLER_HOME/hf`. LLM — Ollama на `127.0.0.1:11434` (или `DUBLER_LLM_URL`).

## 5. Live-режим (захват звука, трей-приложение macOS) — WebSocket

`ws://127.0.0.1:8765/api/live` на GPU-сервере (с Mac — через туннель, `ws://127.0.0.1:18765/api/live`).
Задержка дубляжа 3–6 с после начала фразы — плата за перевод целыми фразами.

Клиент → сервер:
* text `{"type":"start","sample_rate":16000,"title":"...","app":"Google Chrome"}` — первым сообщением;
* binary — PCM s16le mono 16 kHz, кадры ~100 мс (порядок = время; сервер считает время по числу сэмплов);
* text `{"type":"stop"}` — конец сессии; `{"type":"ping"}` → `{"type":"pong"}`.

Сервер → клиент (всё text JSON):
* `{"type":"ready","session":"l_..."}` после загрузки моделей;
* `{"type":"segment","id":7,"t0":12.40,"t1":17.85,"en":"...","ru":"..."}` — распознанная и переведённая фраза
  (`t0/t1` — время в потоке клиента, секунды от первого сэмпла);
* `{"type":"audio","id":7,"t0":12.40,"sr":24000,"pcm_b64":"<s16le mono>","dur":4.9}` — озвучка фразы,
  уже подогнанная под длительность фразы (не длиннее `t1-t0` × 1.25);
* `{"type":"status","lag":3.8,"queue":1}` — периодически; `{"type":"error","message":"..."}`.

Клиент играет `audio` по очереди; если отстаёт от потока больше чем на 6 с — ускоряет воспроизведение
(до 1.15×, с сохранением высоты) или пропускает устаревшие фразы (> 15 с).
