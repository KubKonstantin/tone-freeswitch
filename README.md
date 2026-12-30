# T-one + GigaAM-v4 + TinyASR + FreeSWITCH — DEV A/B/C

Пассивная потоковая транскрибация без GPU, ESL, LLM и TTS. FreeSWITCH с установленным `mod_audio_stream` остаётся на АТС. Ветка для экспериментов: `feature/gigaam-v4`, основной `main` не меняется.

```mermaid
flowchart TD
    FS[FreeSWITCH / mod_audio_stream] -->|WS PCM16 8 kHz| G[Gateway :9000]
    G -->|mono 8 kHz| T[T-one Greedy :8080]
    G -->|mono 8 kHz| A[GigaAM adapter :8081]
    A --> R[SoXR 8 → 16 kHz]
    R --> M[GigaAM-v4 RNN-T]
    G -->|mono 8 kHz| N[TinyASR adapter :8082]
    N --> S[SoXR 8 → 16 kHz]
    S --> K[Telegram TinyASR INT4 + VAD]
    T --> J[JSON logs by UUID / channel / model / run]
    M --> J
    K --> J
```

В режимах `both` (T-one + GigaAM), `all` или при перечислении моделей через запятую выбранные бэкенды получают одинаковые PCM-сэмплы, отдельные состояния на mono/ch0/ch1 и независимые ограниченные очереди. Если отстаёт одна модель, её поток прерывается с диагностикой, а другая продолжает. GigaAM использует настоящие `create_stream / transcribe_partial / flush` и stateful SoXR ресемплер. Веса загружаются в память только при старте модели, не на каждый звонок. Аудио не сохраняется автоматически.

## 1. Установка

На DEV ASR VM (Linux amd64, Docker Engine + Docker Compose 1.29.2+ или v2; примеры для установленного `docker-compose` без `--wait`):

```bash
git clone -b feature/gigaam-v4 https://github.com/KubKonstantin/tone-freeswitch.git tone-freeswitch-ab
cd tone-freeswitch-ab
cp .env.example .env
nano .env
```

В `ASR_BIND_IP` укажите приватный IPv4 **самой ASR VM**, если АТС удалённая; по умолчанию loopback. TCP/9000 разрешите только с IP DEV-АТС (проверяйте сетевой ACL/firewall с учётом правил Docker). Порты 8080/8081/8082 доступны только на localhost. WebSocket без TLS и аутентификации предназначен для изолированного DEV, не открывайте его в интернет.

Если на сервере работает старый standalone `t-one` или предыдущий compose-проект, сначала убедитесь, что это тестовые сервисы, нет активных транскрипций и освободите 9000/8080. Не останавливайте АТС или production. Новый каталог имеет собственное имя Compose-проекта.

## 2. Тест GigaAM на CPU

Если репозиторий уже установлен:

```bash
cd /opt/tone-freeswitch-ab
git pull --ff-only origin feature/gigaam-v4
```

Сохраните логи и завершите тестовые звонки перед переключением. Старый .env менять не обязательно: добавлены значения по умолчанию. Не используйте `--wait` в Compose v1.

Для 2 vCPU/4 ГБ начните с одной модели и одного mono-потока. В командах ниже переменные окружения переопределяют .env. Для переключения между моделями используйте down только после завершения тестовых звонков и выгрузки логов, без `-v` (чтобы не удалять кэш модели).

```bash
COMPOSE_PROFILES=gigaam ASR_BACKEND=gigaam docker-compose config
COMPOSE_PROFILES=gigaam ASR_BACKEND=gigaam docker-compose up -d --build
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose ps
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose logs -f gigaam gateway
```

Первый запуск скачивает образы, CPU PyTorch и веса `ai-sage/GigaAM-v4` (revision rnnt). Нужен доступ к Docker Hub, download.pytorch.org, PyPI и Hugging Face / файловым зеркалам. Для повторного запуска сохраняется Docker volume `gigaam-cache`. Модель из официального репозитория выполняет его custom Python code (`trust_remote_code=True`); для повторяемости после проверки можно указать в GIGAAM_REVISION точный SHA ревизии rnnt. HF токен для публичной модели не требуется. Веса и реальные записи на GitHub не загружаются.

```bash
curl -f http://127.0.0.1:8081/health
docker stats --no-stream
```

Дождитесь health=healthy и лог `GigaAM ready on :8081`. Если загрузка падает по памяти, проверьте `COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose ps`, логи, OOMKilled; увеличьте RAM VM до 8 ГБ и GIGAAM_MEMORY, например 5g. CPU 1.6 и 2800m RAM — лимиты пилота, не измеренное потребление. Даже один CPU-поток может отставать на старом гипервизоре.

### 2.1. Размер чанка и сборка фраз GigaAM

Оставьте `GIGAAM_CONTEXT_MS=320` (поддерживаются 160/320/640 мс). Это контекст декодера и шаг подачи аудио, а не длина результирующей фразы. Состояние RNN-T сохраняется между чанками. Gateway теперь объединяет приращения **без добавления пробелов**; выдаёт законченные слова и фразы, оставляя незавершённое слово до разделителя или EOF. Дефолты: `GIGAAM_PHRASE_MAX_MS=1500` (целевая задержка накопления), `GIGAAM_PHRASE_IDLE_MS=700` (нет новых приращений текста по времени входного аудио, не VAD), `GIGAAM_PHRASE_MAX_CHARS=160`. Это мягкие пороги; при отсутствии разделителя вывод может задержаться. Они не меняют акустическое качество модели. После звонка хвост обязательно сбрасывается, в том числе если речь оборвана. Поле raw сохраняет исходные токены для WER. Ошибки, пропуски самой модели и физически прерванные слова не исправляются.

### 2.2. Тест TinyASR на CPU

TinyASR использует официальный открытый Rust runtime, библиотеку C API v10, INT4 веса en-ru-uk (33.4 MB в сжатом виде) и Silero VAD. Исходники и веса закреплены по ревизиям в Dockerfile. Вес не равен фактической RAM модели. На 2 vCPU/4 ГБ начните с одной модели и mono-звонка.

```bash
umask 077
mkdir -p local
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose logs --no-log-prefix gateway > local/previous-asr.jsonl
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose down
COMPOSE_PROFILES=tinyasr ASR_BACKEND=tinyasr docker-compose up -d --build
COMPOSE_PROFILES=tinyasr docker-compose ps
COMPOSE_PROFILES=tinyasr docker-compose logs -f tinyasr gateway
```

Дождитесь `TinyASR ready on :8082`. Проверка: `curl -f http://127.0.0.1:8082/health`. Первый билд скачивает Rust runtime, Python-зависимости и официальный пакет весов; последующие запуски используют локальный образ. Модель не требует GPU и облачного API; `TINYASR_LANG=ru` фиксирует язык (также en или uk; автоопределения языка нет). `TINYASR_THREADS=2`, `TINYASR_BEAM=4` (1 — greedy), `TINYASR_LOW_CPU=0`; лимиты 1.6 CPU / 768 MiB — пилотные, не измеренный расход. В штатном API TinyASR собственный внутренний размер чанка, который выводится в стартовом логе. Не пытайтесь применять к нему GIGAAM_CONTEXT_MS. Gateway сохраняет финальные commit-слова как transcript; partial — заменяемый черновик, не добавляйте его к финальному тексту. В commit есть таймкоды слов.

## 3. Звонок FreeSWITCH

На DEV-АТС:

```bash
fs_cli -x 'module_exists mod_audio_stream'
fs_cli -x 'show channels'
```

Подставьте UUID **отвеченного** тестового канала и ASR_IP (адрес ASR VM).

```bash
fs_cli -x 'uuid_audio_stream CALL_UUID start ws://ASR_IP:9000/mono/fs01/CALL_UUID mono 8k'
```

На ASR VM смотрите:

```bash
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose logs -f gateway
```

Во время звонка в логах будут JSON `transcript` (у TinyASR также `partial`), после звонка — `stream_end` и `call_end`; можно явно завершить захват:

```bash
fs_cli -x 'uuid_audio_stream CALL_UUID stop'
```

Для раздельного распознавания двух ног вместо mono используйте:

```bash
fs_cli -x 'uuid_audio_stream CALL_UUID start ws://ASR_IP:9000/audio/fs01/CALL_UUID stereo 8k'
```

На малой VM сначала mono. Стерео потребляет две ASR-сессии на каждую модель. Не захватывайте обе legs одновременно. Назначение ch0/ch1 участникам проверьте контрольными фразами. Нужен PCM16 LE, 8 кГц, без WAV-заголовка. AST/ESL не требуется. Пример XML остался в `freeswitch/dialplan-example.xml`; вставляйте действия в существующий маршрут уже отвеченного канала, либо используйте соответствующий hook ответа на неотвеченном канале; не добавляйте отдельный answer/bridge только для ASR. Медиа должно идти через АТС. При остановке ASR проверьте, что звонок продолжается.

## 4. Переключение моделей и A/B

После тестового звонка сохраните логи (down удаляет контейнеры с логами):

```bash
mkdir -p local
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose logs --no-log-prefix gateway > local/gigaam.jsonl
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose down
COMPOSE_PROFILES=tone ASR_BACKEND=tone docker-compose up -d --build
```

Можно выбрать `ASR_BACKEND=tone`, `gigaam`, `tinyasr`, `both` (T-one + GigaAM), `gigaam,tinyasr` или `all`. Включайте соответствующие Compose-профили.

Для одновременного распознавания выделите более мощную VM (начальный ориентир 8 vCPU/16 ГБ); увеличьте CPU и RAM лимиты в .env с учётом общего запаса для ОС. На 2 vCPU/4 ГБ **не используйте несколько моделей одновременно**.

```bash
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose down
COMPOSE_PROFILES=tone,gigaam ASR_BACKEND=both docker-compose up -d --build
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose logs -f gateway
```

Каждая модель выдаёт результат в свой момент: T-one — фразы, GigaAM — собранные приращения текста без искусственных пробелов, TinyASR — подтверждённые слова и черновые partial отдельно. `first_final_text_ms` показывает время первого финального/собранного вывода, `first_text_ms` — время первого текста до буферизации. У GigaAM даты начала/конца слов пока не вычисляются (start/end=null), model_audio_s для собранных фраз GigaAM равен null; audio_sent_s показывает объём аудио, переданный модели, а не позицию слова. `elapsed_ms` — время выдачи результата от входа звонка в gateway; `first_text_ms` включает время до начала речи, сеть и инициализацию. Сопоставляйте одинаковое аудио. `stream_end.status=queue_overflow/error/missing_done` означает неполное или неподтверждённое распознавание; `eof_timeout` у T-one может быть особенностью demo, окончание не подтверждено. Не считать неполные сессии равными качественным. `audio_sent_s` сравните с `call_end.audio_s`. Увеличение QUEUE_SECONDS не ускоряет модель.

## 5. Честный A/B на одной маленькой VM

Возьмите разрешённую короткую запись тестового разговора (в исходном телефонном 8 kHz, mono или stereo). Файлы и логи держите в игнорируемом `local/`, не коммитьте их. Сохраните исходные каналы; пример подготовки mono с ffmpeg на хосте:

```bash
mkdir -p local
ffmpeg -i local/source.wav -ac 1 -ar 8000 -c:a pcm_s16le local/test8.wav
# Для уже раздельной stereo-записи используйте -ac 2 вместо -ac 1.
```

Для каждой модели запустите соответствующий профиль из разделов 2/4, затем:

```bash
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose cp local/test8.wav gateway:/tmp/test8.wav
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose exec -T gateway python /app/tone_gateway.py --replay /tmp/test8.wav --id 11111111-1111-4111-8111-111111111111
```

Replay отправляет PCM в реальном времени по тому же WebSocket-протоколу, что и АТС. Используйте один и тот же WAV и UUID при обоих запусках, другой UUID для другой записи. После replay выгрузите логи **до down**:

```bash
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose logs --no-log-prefix gateway > local/tone.jsonl
# При работе gigaam/tinyasr сохраните в local/gigaam.jsonl и local/tinyasr.jsonl, не перезаписывайте tone.jsonl.
python3 tools/compare.py local/tone.jsonl local/gigaam.jsonl local/tinyasr.jsonl
```

Для оценки WER создайте вручную проверенный эталон `local/reference.jsonl`, по одной строке на канал, например:

```json
{"call_id":"replay/11111111-1111-4111-8111-111111111111","channel":"mono","text":"здравствуйте слушаю вас"}
```

```bash
python3 tools/compare.py local/tone.jsonl local/gigaam.jsonl local/tinyasr.jsonl --reference local/reference.jsonl
```

Скрипт показывает последние завершённые результаты, статус и first_text_ms, рассчитывает micro-average WER **только для вызовов/каналов с полным аудио у всех выбранных моделей и эталоном (можно выбрать подмножество через `--models gigaam,tinyasr`)**; числа в эталоне пишите словами (GigaAM использует raw для WER), регистр/пунктуация/ё нормализуются. Если штатный T-one не закрывает WS после EOF, после ручной проверки последних фраз можно использовать `--allow-tone-eof-timeout`; результат менее надёжен. Логи ротируются (до 3×20 MiB на контейнер), поэтому экспортируйте их между прогонами. Отсутствие текста при полной тишине нормально. Оценивайте отдельно точность полей, first_text_ms, пропуски на шуме и CPU/RAM. Одновременный тест сравнивает качество на одной речи; последовательный replay полезнее для сравнения ресурсов.

## 6. On-prem и offline

Вся речь обрабатывается в контейнерах ASR VM. Никаких внешних API распознавания, синтеза, LLM или отправки аудио в GitHub. TinyASR веса находятся в образе; GigaAM использует локальный volume после первой загрузки. Логи содержат конфиденциальный текст — JSON-file с ротацией на локальном диске, не отправляйте их в публичный GitHub и внешние сборщики логов. Проверьте права доступа и требования к хранению.

Для режима с отключённым интернет-доступом у моделей:
1. Соберите нужные образы в сети и запустите GigaAM один раз до состояния healthy (если нужна GigaAM). Сохраните кэш и логи.
2. Завершите тестовые звонки и остановите проект **без `-v`**.
3. Запустите нужную модель с override (пример TinyASR):

```bash
COMPOSE_PROFILES=tone,gigaam,tinyasr docker-compose down
COMPOSE_PROFILES=tinyasr ASR_BACKEND=tinyasr docker-compose -f compose.yaml -f compose.offline.yaml up -d --no-build
COMPOSE_PROFILES=tinyasr docker-compose -f compose.yaml -f compose.offline.yaml ps
COMPOSE_PROFILES=tinyasr docker-compose -f compose.yaml -f compose.offline.yaml logs -f tinyasr gateway
```

Для GigaAM замените tinyasr на gigaam в переменных и логах. В override ASR-контейнеры находятся только во внутренней Docker-сети `asr`; HF_HUB_OFFLINE и TRANSFORMERS_OFFLINE включены, телеметрия HF отключена и в обычном режиме. Кэш нужной ревизии должен существовать. Gateway оставлен в сети ingress для доступа с АТС; он подключается только к локальным бэкендам и не использует HTTP-прокси. Для строгого запрета любых утечек также ограничьте исходящие соединения самой VM и gateway правилами сетевого ACL/файрвола (сохранив ответы на входящие соединения доверенных АТС и связь с внутренними ASR контейнерами). Сначала проверьте на DEV; не включайте без проверки на рабочем узле. Учитывайте маршрутизацию Docker, не только обычные правила OUTPUT. Не публикуйте порты ASR в интернет; без TLS трафик PBX/ASR идёт открытым WS по доверенной локальной сети. Если host health-порт в internal network недоступен, проверяйте `docker-compose ps` и логи из контейнера.

Вернуться в онлайн-режим: завершить звонки, сохранить логи, выполнить down с теми же двумя -f (без -v), перейти к обычному запуску. Не смешивать base и offline в работающем проекте.

## 7. Проверки и ограничения

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r gateway/requirements.txt
python tests/test_gateway.py
python tests/test_gigaam_adapter.py
python tests/test_tinyasr_adapter.py
```

Mock-тесты не загружают модели: mono/stereo, маршрутизация всех режимов, EOF, сборка слов GigaAM, независимость при ошибке, переполнение очереди, протоколы GigaAM и TinyASR. Реальная модель, CPU производительность и сборка Docker требуют проверки на DEV. Не включайте на production без нагрузочного теста, TLS/аутентификации, мониторинга и политики хранения текста.

Дополнительный шаблон `freeswitch/Dockerfile.optional` предназначен только для отдельной контейнеризации FreeSWITCH с уже совместимым deb-пакетом; не используется в Compose.

Источники:
- https://huggingface.co/ai-sage/GigaAM-v4 — streaming API, revision rnnt, лицензия MIT
- https://github.com/salute-developers/GigaAM/blob/main/evaluation.md — сравнительный WER
- https://github.com/voicekit-team/T-one
- https://github.com/amigniter/mod_audio_stream
- https://github.com/dkaraush/tinyasr — Rust runtime, C API v10
- https://huggingface.co/TelegramMessenger/TinyASR — официальные веса
