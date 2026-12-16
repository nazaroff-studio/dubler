# dubler — клиент: Mac helper + Chrome-расширение

Код: `helper/` (Python stdlib), `extension/` (MV3, чистый JS без сборки), тесты `tests/ext/`.
Контракт — `docs/CONTRACT.md` (разделы 2–3); здесь только детали реализации и трактовки.

## Запуск

```sh
./helper/run.sh                      # 127.0.0.1:8790, туннель ssh -L 18765 → gpu:8765
./helper/run.sh --no-tunnel --upstream http://127.0.0.1:9000   # без ssh (тесты/локальный сервер)
```
Переменные: `DUBLER_SSH_HOST`, `DUBLER_REMOTE_PORT`, `DUBLER_TUNNEL_PORT`, `DUBLER_LISTEN_PORT`, `DUBLER_CACHE_DIR`
(по умолчанию `~/Library/Caches/Dubler/audio`). `--allowed-origin chrome-extension://<id>` фиксирует CORS на конкретный ID расширения.
Автозапуск: `helper/com.dubler.helper.plist.template` (инструкция внутри, не установлен), лог — `~/Library/Logs/dubler-helper.log`.

Расширение: `chrome://extensions` → «Режим разработчика» → «Загрузить распакованное» → `extension/`.
На странице видео в плеере появится кнопка **RU**; настройки — в popup иконки расширения.

## Helper

* Ingest: `GET /api/videos/{id}` → если есть и `status != error` и не `force` → `done`. Иначе аудио из кэша
  (`<cache>/<id>.dub.ogg`, затем сырой `<cache>/<id>.{webm,m4a,opus,…}`), иначе `yt-dlp` → ffmpeg
  (`-ac 1 -ar 24000 -c:a libopus -b:a 48k`) → multipart `POST /api/jobs`. Повторный `force` не качает заново.
* yt-dlp запускается как `<venv python> -m yt_dlp`: устаревший `/opt/homebrew/bin/yt-dlp` (2025.11) получает 403.
  Метаданные — через `--print-to-file`: `-O/--print` (подразумевает `--quiet`) с 2026.10.26 тоже давал 403.
* Состояние `converting` в контракте нет — перекодирование идёт внутри `downloading` (progress 0.95→1.0).
* Параллельные `POST /helper/dub` по одному video_id дедуплицируются (возвращается текущий Ingest).
* `url` принимается только https YouTube; иначе используется `https://www.youtube.com/watch?v=<id>`.
* Защита: `Host` только 127.0.0.1/localhost (DNS rebinding), запросы с `Origin` не `chrome-extension://…` → 403
  (веб-страницы не могут дёргать helper), Origin/Cookie/Referer на сервер не проксируются.
* `/helper/health.tunnel`: `up`, если ssh жив и порт туннеля принимает соединения; в `--no-tunnel` — доступность upstream.
* Ingest хранится в памяти: после рестарта helper `GET /helper/ingest/{id}` → 404, расширение само повторяет `POST /helper/dub`
  (сервер вернёт существующую задачу).

## Расширение

* Сеть только в service worker. Контент-скрипт опрашивает SW (`dub:poll` раз в 1 с, после готовности — раз в 10 с);
  SW делает `GET /helper/ingest/{id}`, затем `GET /api/jobs/{job}/manifest?since_rev=N` (since_rev только для той же задачи),
  состояние — в `chrome.storage.session`, бейдж на вкладке (`↓`, `NN%`, `RU`, `!`).
* Клипы: SW строит URL `helper/api/jobs/{job}/{audio}` и отклоняет всё, что не лежит под `${helper}/api/jobs/{job}/`;
  отдаёт base64, контент декодирует `decodeAudioData`. Префетч: ≥5 клипов или всё в пределах 30 с (не больше 10), 2 параллельно.
* Плеер: `AudioBufferSourceNode.start(ctx.now + (seg.start − t)/rate, offset)`; если `seg.start < t` — со смещением,
  если осталось < 0.3 с — пропуск. Горизонт планирования 8 с. Дрейф > 150 мс → перепланирование всего.
  pause/seeking/seeked/ratechange/waiting/ended/emptied/loadstart → остановка источников, планирование заново в тике (100 мс).
* `playbackRate ≠ 1`: `source.playbackRate = rate` — **голос меняет высоту тона** (MVP, известное ограничение).
* Приглушение: `video.volume = base × duck` (duck — множитель громкости пользователя, по умолчанию 0.2), только пока
  дубляж реально покрывает текущий момент и AudioContext запущен. `volumechange`, вызванный не нами, — новая база
  (сразу же снова приглушается; смена mute базу не меняет). Восстановление при выключении, рекламе, навигации, ошибке.
* Реклама: `#movie_player.ad-showing` → стоп, громкость восстановлена, чип «реклама — дубляж на паузе».
* SPA: `yt-navigate-finish` + сверка video id в каждом тике → полный сброс (авто-дубляж включает новое видео заново).
* Режим «ждать»: пауза, если покрытие < t + 1 с или нужный клип ещё не декодирован; авто-продолжение, только если паузу
  поставили мы, когда покрытие > t + 10 с (или задача готова целиком). Если пользователь сам нажал play во время ожидания,
  ожидание отключается до тех пор, пока покрытие не догонит. Ошибка → пауза снимается. Режим «пропускать» никогда не ставит паузу.
* Телеметрия для тестов — атрибуты `#dubler-chip`: `data-dubler-state` (off|ingest|playing|paused|waiting|ad|error),
  `-scheduled` (последний запланированный `{seg_id, at_video_time, offset, when, …}`), `-started`
  (`[{seg_id, expected, actual}]`: где реально было видео, когда клип стартовал), `-active`, `-ready-until`, `-ducked`, `-ctx`.

## Трактовки контракта / открытые вопросы

1. **`ready_until` после перемотки вперёд.** Он непрерывен от 0, поэтому после перемотки за него «ждать» простаивал бы,
   пока сервер не досинтезирует всё до точки (focus не помогает). Клиент при `status=synthesizing` **и `progress.asr ≥ 1`**
   (по `server/dubler/pipeline.py` сегменты появляются потоково во время ASR, полный список — только после него)
   дополнительно считает локальное покрытие: от t до первого `pending`-сегмента. Иначе — только `ready_until`.
2. `since_rev`: сервер при изменении отдаёт полный список сегментов (не дельту); клиент сливает по `id`.
   Клип сегмента качается заново, если изменились `audio/start/end/audio_dur/rate/status` (запрос с `cache: no-store`).
3. Задача в статусе `error`: helper загружает аудио заново без `force`; сервер (`manager.create`) в этом случае создаёт
   новую задачу — сверено с кодом.
4. `duck` — множитель громкости пользователя, а не абсолютный уровень.
5. YouTube может запоминать приглушённую громкость как пользовательскую (свою громкость он хранит сам);
   на живом YouTube не проверено.
6. Тестовое видео — H.264/AAC mp4: bundled Chromium (Playwright 1.65) его играет.

## Тесты

```sh
.venv/bin/python -m pytest tests/ext/test_helper.py -q        # helper: фейковый upstream, заглушка загрузчика
cd tests/ext && node --test unit/*.test.js                     # scheduler.js / common.js
cd tests/ext && npm install && npx playwright install chromium && npx playwright test   # e2e
```
E2E: тестовая копия расширения (matches/host_permissions расширены на локальные порты), настоящий Python helper в
`--no-tunnel` против mock-сервера на node (страница-имитация YouTube + `/api/*` + клипы-синусы ffmpeg), headless Chromium
`channel: 'chromium'`, `--mute-audio`. Медиа генерируются в `tests/ext/.gen/`.

## Yahoo Finance (finance.yahoo.com/video/*.html и /videos/)

**Порт helper — 8790** (с 2026-11-18, чтобы не спорить с самим сервером за 8765): `DUBLER_LISTEN_PORT` по умолчанию 8790,
в расширении `helperUrl` по умолчанию `http://127.0.0.1:8790`, host_permissions `127.0.0.1:8790` / `localhost:8790`.
Туннель (18765) и порт сервера на GPU-сервере (8765) не менялись. В `macapp` поменяна только константа в `HelperManager.swift`;

**Helper.** `POST /helper/dub {video_id?, url?, source?: "youtube"|"yahoo", force?}`. `source` выводится, если не задан:
uuid или URL `*.yahoo.com` → yahoo. Для yahoo `video_id` — content uuid (`[0-9a-f]{8}-…-[0-9a-f]{12}`); явный uuid
главнее URL (плеер мог уйти на другое видео). Без uuid: из URL `…/hlsstreams/<uuid>.m3u8` или из HTML страницы
(первое `"contentId":"<uuid>"`). URL — только `https://finance.yahoo.com/…` или другой `*.yahoo.com` на порту 443,
редиректы перепроверяются по тому же allow-list. Метаданные (title, duration, live) — из
`video-api.yql.yahoo.com/v1/video/sapi/streams/<uuid>` (экстрактор yt-dlp [yahoo] сломан: 404); прямой эфир → ошибка
«прямой эфир не поддерживается». Скачивание: `yt-dlp -f ba/b` с
`https://video.media.yql.yahoo.com/v1/video/sapi/hlsstreams/<uuid>.m3u8?site=finance&region=US&lang=en-US&devtype=desktop`
(отдельная аудиодорожка, 95 с видео ≈ 2.5 с), дальше — тот же ffmpeg → `/api/jobs`. `source_url` для yahoo — канонический
URL видео из streams API. `/helper/ingest/{id}` принимает `[A-Za-z0-9_-]{6,64}`.

**Расширение — режим «generic player».** Контент-скрипт на `https://finance.yahoo.com/*` плюс MAIN-world скрипт
`yahoo-main.js` (`run_at: document_start`). Плеер Yahoo — shaka в открытом shadow DOM (`<video id="shaka-player">`),
своей панели кнопок, как у YouTube, нет, поэтому кнопка RU и чип — в `position:fixed` оверлее поверх прямоугольника видео
(обновляется в тике и на scroll/resize). Основное видео: самое крупное видимое `<video>` (обходом open shadow roots),
кроме рекламных (`title="Advertisement"` / внутри `.shaka-client-side-ad-container`).

**Как определяется uuid (проверено на живом сайте).** `yahoo-main.js` ничего не меняет и никуда не шлёт, только
наблюдает URL запросов страницы (обёртки `navigator.sendBeacon`, `fetch`, `XMLHttpRequest.open`) и пишет атрибуты на `<html>`:
1. аналитические beacon'ы плеера `https://bats.video.yahoo.com/p?…&evt=<event>&vid=<uuid>` (все события плеера, кроме
   `v_api`: это лог API-вызовов, в том числе периодических запросов к live-каналу) → `data-dubler-vid` + URL страницы на момент;
2. запрос ассета плеера `tb.pbs.yahoo.com/v1/evp/asset?…&rssId=<uuid>` → `data-dubler-asset`;
3. ответы `video-api.yql.yahoo.com/v1/video/sapi/streams/<uuid>[,<uuid>…]`, которые плеер запрашивает сам
   (текущее и следующие видео) → `data-dubler-durations` = `{uuid: {d, live}}`.
Контент-скрипт собирает кандидатов в порядке: beacon на текущем URL → uuid ссылки, по которой кликнули (`data-ylk` `g:<uuid>`
у карточек) → asset на текущем URL → последний beacon → `"contentId"` из исходного HTML `/video/*.html`. Побеждает
кандидат, чья длительность из streams совпадает с `video.duration` (±1.5 с; для live — `Infinity`), иначе первый по порядку.
Пока у элемента нет метаданных, текущий id не меняется (без дёрганья).
Зачем столько: на живом сайте при раннем клике по карточке на /videos/ (live-плеер ещё грузится) beacon'ы Yahoo продолжают
нести uuid live-канала, хотя играет выбранный ролик (95 с); а если ролик уже смотрели в этой сессии, после SPA-перехода
beacon'ов может не быть вовсе.

**Переключения.** Автопроигрывание следующего ролика и переходы /videos/ → /video/… (SPA) меняют uuid → полный сброс как
при SPA на YouTube, но кнопка RU **остаётся включённой** (на YouTube — только при авто-дубляже).
**Реклама.** Pre-roll IMA играет в отдельном `<video title="Advertisement">` внутри `.shaka-client-side-ad-container`;
реклама считается идущей, когда у контейнера нет класса `shaka-hidden` (или такой `<video>` играет и виден) → стоп,
громкость восстановлена. В headless реклама на живом сайте не показывалась (`ad_err`), так что ветка проверена только на макете.
**Прямой эфир** (`/videos/` по умолчанию показывает live-канал): `video.duration === Infinity` → чип
«ошибка: прямой эфир не поддерживается», helper не вызывается; helper тоже отклоняет live по streams API.
**Ограничения:** в полноэкранном режиме Yahoo оверлей не виден (он вне fullscreen-элемента); `*.yahoo.com`, кроме
finance, не подключены.

**Тесты.** `test_helper.py`: allow-list, редиректы, разрешение uuid из страницы/m3u8/явного id, streams API, live,
сквозной `/helper/dub` с подменённым HTTP. E2E (макет): страница-имитация с shadow-DOM плеером, beacon'ами (перехватываются
`context.route`), `"contentId"` и рекламным контейнером. Живая проверка (сеть, по запросу):
`cd tests/ext && DUBLER_LIVE=1 npx playwright test yahoo.live` — неизменённое `extension/` на finance.yahoo.com: кнопка
на /video/ и /videos/, uuid = `contentId` страницы = vid beacon'а, после autoplay-next = новый vid, после клика по карточке
(в том числе раннего) = `g:` карточки.

## Трей-приложение macOS (Live-режим) — `macapp/`

SwiftUI `MenuBarExtra` «Dubler» (SwiftPM, без Xcode-проекта), macOS 14.4+. Захват звука выбранного приложения через
Core Audio process tap (`CATapDescription` → `AudioHardwareCreateProcessTap` → приватный aggregate device только с tap →
IOProc), без виртуальных драйверов. Протокол — CONTRACT §5 (`ws://127.0.0.1:18765/api/live`, напрямую в туннель, не через helper).

```sh
cd macapp && swift test          # DublerCore: даунмикс, ресемплер, упаковка кадров, политика отставания, разбор сообщений
./build.sh                       # → macapp/build/Dubler.app (подпись: DUBLER_SIGN_IDENTITY, иначе ad-hoc)
open build/Dubler.app            # иконка-волна в строке меню
```

* **Захват:** процессы-объекты Core Audio группируются по приложению (тот же pid, «ответственный» pid, предок, префикс
  bundle id) — у браузеров звук идёт из helper-процессов (Arc/Chrome `…helper`, Safari `com.apple.WebKit.GPU`).
  Список перечитывается раз в 2 с; новые аудио-процессы приложения добавляются в tap на лету. В IOProc — только даунмикс
  в моно и запись в FIFO; ресемплинг (windowed-sinc, из фактической частоты tap) → s16le 16 кГц → кадры ровно 1600 сэмплов
  (100 мс) — в отдельной очереди. Пока WS не открыт, звук не буферизуется (live). Время потока = отправленные сэмплы / 16000,
  сбрасывается при каждом переподключении (новая сессия сервера). Переподключение с паузой 1,5…10 с.
* **«Приглушать оригинал»:** `muteBehavior = .mutedWhenTapped`, переключается на лету (обновление описания tap).
  При включённом приглушении приложение само проигрывает захваченный оригинал: под фразой дубляжа — «Громкость оригинала»
  (по умолчанию 15 %), в паузах — полная громкость (переключатель «Оригинал в паузах — полная громкость»).
* **Воспроизведение:** `AVAudioEngine`, FIFO по одной фразе; политика при снятии с очереди: отставание = время потока − `t0`;
  > 6 с — `AVAudioUnitTimePitch.rate` плавно 1.0→1.15 (на 6…8 с), > 15 с — фраза пропускается. `sr` берётся из сообщения.
* **Helper:** опрос `GET :8790/helper/health` и `GET :18765/api/health` раз в 3 с. Нет соединения на :8790 → запуск
  `helper/run.sh` дочерним процессом (лог `~/Library/Logs/dubler-tray-helper.log`), при выходе — SIGTERM только своему
  дочернему процессу. Если :8790 занят чужим процессом (не JSON с `tunnel`) — статус «порт 8790 занят», helper не запускается.
  «Туннель: ок», если helper сообщает `tunnel: up` или сервер отвечает на :18765.
* **Настройки (UserDefaults `com.dubler.tray`):** `targetBundleID`, `muteOriginal`, `dubVolume`, `duckLevel`, `duckBetweenFull`,
  `subtitles`, `wsURL`, `helperPath` (по умолчанию `<repo>/helper/run.sh`, корень репо вшит в Info.plist при сборке),
  `helperPort` (8790), `helperAutostart`. Пример: `defaults write studio.nazaroff.dubler wsURL ws://127.0.0.1:18799/api/live`.
* **Разрешение:** первый захват вызывает системный запрос «Запись системного звука» (TCC `kTCCServiceAudioCapture`).
  При отказе tap создаётся без ошибки, но отдаёт нули — приложение проверяет статус (TCC SPI) и показывает инструкцию +
  кнопку открытия настроек; также предупреждает, если 8 с подряд тишина при звучащем приложении. Разрешение привязано к
  подписи: при стабильной идентичности переживает пересборку, при ad-hoc может запрашиваться заново.
  Запуск бинарника из терминала атрибутирует разрешение терминалу/родителю (там получаются нули) — тесты запускать через `open`.
* Лог: `~/Library/Logs/Dubler.log` (пункт «Открыть лог»): RMS захвата раз в секунду, сегменты, клипы (rate/lag/drop).

Безголовые проверки (без меню):
```sh
.venv/bin/python macapp/tools/mock_live_server.py --port 18799 &        # мок §5: RMS/частота принятого, ответ — синус 660 Гц
afplay some.wav & open -n -W macapp/build/Dubler.app --args --selftest --pid $! --seconds 10 \
    --ws ws://127.0.0.1:18799/api/live --report /tmp/report.txt         # код 0 = захвачен не-тишина и сыгран ответ
open -n -W macapp/build/Dubler.app --args --list-audio --report /tmp/a.txt   # процессы Core Audio и их группировка
open -n -W macapp/build/Dubler.app --args --permission [--request] --report /tmp/p.txt
```
Опции selftest: `--app-mode` (группировка как в меню, для браузеров), `--no-mute`, `--dub-volume 0.3`, `--toggle-mute-at N`.
