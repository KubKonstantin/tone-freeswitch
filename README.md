# T-one + GigaAM-v4 + FreeSWITCH — DEV A/B

Пассивная потоковая транскрибация без GPU, ESL, LLM и TTS. FreeSWITCH с установленным `mod_audio_stream` остаётся на АТС. Ветка для экспериментов: `feature/gigaam-v4`, основной `main` не меняется.

```mermaid
flowchart TD
    FS[FreeSWITCH / mod_audio_stream] -->|WS PCM16 8 kHz| G[Gateway :9000]
    G -->|mono 8 kHz| T[T-one Greedy :8080]
    G -->|mono 8 kHz| A[GigaAM adapter :8081]
    A --> R[SoXR 8 → 16 kHz]
    R --> M[GigaAM-v4 RNN-T]
    T --> J[JSON logs by UUID / channel / model / run]
    M --> J
```

В режиме `both` оба бэкенда получают одинаковые PCM-сэмплы, отдельные состояния на mono/ch0/ch1 и независимые ограниченные очереди. Если отстаёт одна модель, её поток прерывается с диагностикой, а другая продолжает. GigaAM использует настоящие `create_stream / transcribe_partial / flush` и stateful SoXR ресемплер. Загрузка весов только при запуске модели, не на звонок. Аудио не сохраняется автоматически.

## 1. Установка

На DEV ASR VM (Linux amd64, Docker Engine + Compose v2 с поддержкой `--wait`):

```bash
git clone -b feature/gigaam-v4 https://github.com/KubKonstantin/tone-freeswitch.git tone-freeswitch-ab
cd tone-freeswitch-ab
cp .env.example .env
nano .env
```

В `ASR_BIND_IP` укажите приватный IPv4 **самой ASR VM**, если АТС удалённая; по умолчанию loopback. TCP/9000 разрешите только с IP DEV-АТС (проверяйте сетевой ACL/firewall с учётом правил Docker). Порты 8080/8081 доступны только на localhost. WebSocket без TLS и аутентификации предназначен для изолированного DEV, не открывайте его в интернет.

Если на сервере работает старый standalone `t-one` или предыдущий compose-проект, сначала убедитесь, что это тестовые сервисы, нет активных транскрипций и освободите 9000/8080. Не останавливайте АТС или production. Новый каталог имеет собственное имя Compose-проекта.

## 2. Тест GigaAM на CPU

Для 2 vCPU/4 ГБ начните с одной модели и одного mono-потока. В командах ниже переменные окружения переопределяют .env. Для переключения между моделями используйте down только после завершения тестовых звонков и выгрузки логов, без `-v` (чтобы не удалять кэш модели).

```bash
COMPOSE_PROFILES=gigaam ASR_BACKEND=gigaam docker compose config
COMPOSE_PROFILES=gigaam ASR_BACKEND=gigaam docker compose up -d --build --wait --wait-timeout 1800
docker compose --profile '*' ps
docker compose --profile '*' logs -f gigaam gateway
```

Первый запуск скачивает образы, CPU PyTorch и веса `ai-sage/GigaAM-v4` (revision rnnt). Нужен доступ к Docker Hub, download.pytorch.org, PyPI и Hugging Face / файловым зеркалам. Для повторного запуска сохраняется Docker volume `gigaam-cache`. Модель из официального репозитория выполняет его custom Python code (`trust_remote_code=True`); для повторяемости после проверки можно указать в GIGAAM_REVISION точный SHA ревизии rnnt. HF токен для публичной модели не требуется. Веса и реальные записи на GitHub не загружаются.

```bash
curl -f http://127.0.0.1:8081/health
docker stats --no-stream
```

Ожидается health=healthy и лог `GigaAM ready on :8081`. Если загрузка падает по памяти, проверьте `docker compose --profile '*' ps`, логи, OOMKilled; увеличьте RAM VM до 8 ГБ и GIGAAM_MEMORY, например 5g. CPU 1.6 и 2800m RAM — лимиты пилота, не измеренное потребление. Даже один CPU-поток может отставать на старом гипервизоре.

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
docker compose --profile '*' logs -f gateway
```

После звонка в логах будут JSON `transcript`, `stream_end` и `call_end`; можно явно завершить захват:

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
docker compose --profile '*' logs --no-log-prefix gateway > local/gigaam.jsonl
docker compose --profile '*' down
COMPOSE_PROFILES=tone ASR_BACKEND=tone docker compose up -d --build --wait --wait-timeout 1800
```

Для одновременного распознавания выделите более мощную VM (начальный ориентир 8 vCPU/16 ГБ); увеличьте CPU и RAM лимиты в .env с учётом общего запаса для ОС. На 2 vCPU/4 ГБ **не используйте both**.

```bash
docker compose --profile '*' down
COMPOSE_PROFILES=tone,gigaam ASR_BACKEND=both docker compose up -d --build --wait --wait-timeout 1800
docker compose --profile '*' logs -f gateway
```

В both каждое слово не обязательно выдаётся в одном и том же моменте: T-one отдаёт фразы, GigaAM — приращения текста, которые нужно склеивать без искусственных пробелов. У GigaAM даты начала/конца слов пока не вычисляются (start/end=null), model_audio_s показывает обработанное входное аудио, а не позицию слова. `elapsed_ms` — время выдачи результата от входа звонка в gateway; `first_text_ms` включает время до начала речи, сеть и инициализацию. Сопоставляйте одинаковое аудио. `stream_end.status=queue_overflow/error/missing_done` означает неполное или неподтверждённое распознавание; `eof_timeout` у T-one может быть особенностью demo, окончание не подтверждено. Не считать неполные сессии равными качественным. `audio_sent_s` сравните с `call_end.audio_s`. Увеличение QUEUE_SECONDS не ускоряет модель.

## 5. Честный A/B на одной маленькой VM

Возьмите разрешённую короткую запись тестового разговора (в исходном телефонном 8 kHz, mono или stereo). Файлы и логи держите в игнорируемом `local/`, не коммитьте их. Сохраните исходные каналы; пример подготовки mono с ffmpeg на хосте:

```bash
mkdir -p local
ffmpeg -i local/source.wav -ac 1 -ar 8000 -c:a pcm_s16le local/test8.wav
# Для уже раздельной stereo-записи используйте -ac 2 вместо -ac 1.
```

Для каждой модели запустите соответствующий профиль из разделов 2/4, затем:

```bash
docker compose --profile '*' cp local/test8.wav gateway:/tmp/test8.wav
docker compose --profile '*' exec -T gateway python /app/tone_gateway.py --replay /tmp/test8.wav --id 11111111-1111-4111-8111-111111111111
```

Replay отправляет PCM в реальном времени по тому же WebSocket-протоколу, что и АТС. Используйте один и тот же WAV и UUID при обоих запусках, другой UUID для другой записи. После replay выгрузите логи **до down**:

```bash
docker compose --profile '*' logs --no-log-prefix gateway > local/tone.jsonl
# При работе gigaam сохраните в local/gigaam.jsonl, не перезаписывайте tone.jsonl.
python3 tools/compare.py local/tone.jsonl local/gigaam.jsonl
```

Для оценки WER создайте вручную проверенный эталон `local/reference.jsonl`, по одной строке на канал, например:

```json
{"call_id":"replay/11111111-1111-4111-8111-111111111111","channel":"mono","text":"здравствуйте слушаю вас"}
```

```bash
python3 tools/compare.py local/tone.jsonl local/gigaam.jsonl --reference local/reference.jsonl
```

Скрипт показывает последние завершённые результаты, статус и first_text_ms, рассчитывает micro-average WER **только для пар с полным аудио и эталоном**; числа в эталоне пишите словами (GigaAM использует raw для WER), регистр/пунктуация/ё нормализуются. Если штатный T-one не закрывает WS после EOF, после ручной проверки последних фраз можно использовать `--allow-tone-eof-timeout`; результат менее надёжен. Логи ротируются (до 3×20 MiB на контейнер), поэтому экспортируйте их между прогонами. Отсутствие текста при полной тишине нормально. Оценивайте отдельно точность полей, first_text_ms, пропуски на шуме и CPU/RAM. Одновременный тест сравнивает качество на одной речи; последовательный replay полезнее для сравнения ресурсов.

## 6. Проверки и ограничения

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r gateway/requirements.txt
python tests/test_gateway.py
python tests/test_gigaam_adapter.py
```

Mock-тесты не загружают модели: mono/stereo, маршрутизация three modes, EOF, независимость при ошибке, переполнение очереди, протокол GigaAM. Реальная модель, CPU производительность и сборка Docker требуют проверки на DEV. Не включайте на production без нагрузочного теста, TLS/аутентификации, мониторинга и политики хранения текста.

Дополнительный шаблон `freeswitch/Dockerfile.optional` предназначен только для отдельной контейнеризации FreeSWITCH с уже совместимым deb-пакетом; не используется в Compose.

Источники:
- https://huggingface.co/ai-sage/GigaAM-v4 — streaming API, revision rnnt, лицензия MIT
- https://github.com/salute-developers/GigaAM/blob/main/evaluation.md — сравнительный WER
- https://github.com/voicekit-team/T-one
- https://github.com/amigniter/mod_audio_stream
