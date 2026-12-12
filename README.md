# T-one + FreeSWITCH: пилот на CPU

Два контейнера на отдельной VM (2 vCPU / 4 ГБ RAM). FreeSWITCH с уже установленным `mod_audio_stream` остаётся на существующей АТС. Asterisk, базы данных, LLM и TTS в этот пилот не входят. Схема описывает планируемую связку, а не подтверждение её запуска на реальной АТС.

## Архитектура

```mermaid
flowchart TD
    C[Клиент] <--> FS[FreeSWITCH]
    O[Оператор] <--> FS
    FS --> M[XML-диалплан / mod_audio_stream]
    subgraph VM["ASR VM — Docker Compose — 2 vCPU / 4 ГБ RAM"]
      G[Gateway :9000 — PCM16 stereo → 2 mono]
      T[T-one :8080 — ONNX Runtime / Greedy]
      J[JSON — UUID / канал / текст / время]
      G -->|2 WS /api/ws| T
      T -->|ready / transcript| G
      G --> J
    end
    M -->|WebSocket PCM16 8 kHz| G
```

Исходник схемы Graphviz: `architecture.dot`. Для PNG: `dot -Tpng architecture.dot -o architecture.png`.

## 1. Запуск

На ASR VM с Docker Engine и Docker Compose v2:

```bash
cp .env.example .env
nano .env
```

Если АТС удалённая, укажите в `ASR_BIND_IP` приватный IPv4 самой ASR VM (не адрес FreeSWITCH). По умолчанию порт закрыт для удалённых АТС. Разрешите TCP/9000 только с доверенных IP АТС на сетевом/хостовом firewall с учётом правил Docker. TCP/8080 опубликован только на loopback. В пилоте используется WS без TLS и без аутентификации; не открывайте порт в интернет. Для production — WSS/аутентификация, контроль доступа к текстам, политика хранения и ротации.

Если остался предыдущий standalone-контейнер `t-one`, проверьте его и только если он тестовый, остановите:

```bash
docker ps -a --filter name=t-one
# Только старый тестовый контейнер, если он ещё есть:
docker stop t-one
```

Из каталога проекта:

```bash
docker compose config
docker compose up -d --build
docker compose ps
docker compose logs -f tone gateway
```

Модель загружается один раз, `greedy_app.py` встроен в образ. Для сборки нужны доступ к Docker Hub (или зеркалу) и к PyPI, если базовые образы/зависимости ещё не скачаны. KenLM не загружается в RAM в Greedy, однако остаётся в базовом образе на диске. Оставьте достаточно места для скачивания и распаковки образа (ориентир 20 ГБ свободного диска, проверьте `df -h`). Лимиты CPU/RAM — стартовые, не гарантия достаточной скорости. Не запускайте на нагруженной боевой АТС с 2 vCPU.

```bash
curl -f http://127.0.0.1:8080/ -o /dev/null
docker stats --no-stream
```

## 2. Проверка FreeSWITCH

На АТС:

```bash
fs_cli -x 'module_exists mod_audio_stream'
fs_cli -x 'show channels'
```

Выберите UUID одного активного тестового канала с установленным медиа. Подставьте реальный IP ASR VM и UUID. Первый запуск — mono:

```bash
fs_cli -x 'uuid_audio_stream CALL_UUID start ws://ASR_IP:9000/mono/fs01/CALL_UUID mono 8k'
```

На ASR VM: `docker compose logs -f gateway`. Говорите по телефону, делайте паузы; после остановки должны появиться финальные фразы. Остановка:

```bash
fs_cli -x 'uuid_audio_stream CALL_UUID stop'
```

Для раздельного распознавания после остановки mono:

```bash
fs_cli -x 'uuid_audio_stream CALL_UUID start ws://ASR_IP:9000/audio/fs01/CALL_UUID stereo 8k'
```

Повторите тест, произнося разные контрольные фразы с каждой стороны. Каналы ch0/ch1 не назначаются клиентом/оператором автоматически. Для второго FreeSWITCH используйте `fs02`. Не используйте `/mono/` со stereo или `/audio/` с mono. Формат — interleaved PCM16 LE, 8 кГц, без WAV-заголовка. При другой реализации/архитектуре модуля проверьте порядок байт.

Вставьте действия из `freeswitch/dialplan-example.xml` в нужную секцию существующего диалплана на отвеченном канале, затем `fs_cli -x 'reloadxml'`. Не добавляйте отдельный `answer` только для распознавания; если ваш сценарий отвечает лишь в bridge, используйте подходящий `api_on_answer` hook, предварительно проверив его выполнение. Не включайте capture на обеих legs одного stereo-звонка. Медиа должно идти через АТС. Модуль сам освобождает media bug при hangup; шлюз отправляет EOF модели. При отказе ASR убедитесь на тестовом звонке, что разговор не разрывается.

## 3. Вывод

```json
{"call_id":"fs01/11111111-1111-4111-8111-111111111111","channel":"ch0","received_at":"2026-12-11T12:00:00+00:00","text":"Здравствуйте","start":0.3,"end":1.7}
```

Это пример, не результат реального распознавания. Временные метки относительно начала потока; `received_at` — UTC на шлюзе. Текст выводится в stdout gateway и попадает в ограниченные по размеру Docker-логи (не долговременное хранилище). В штатном demo T-one нет явного сообщения EOF/close: шлюз собирает финальные фразы до закрытия или тайм-аута 10 секунд, в течение которых слот может оставаться занятым. `MAX_CALLS=1` — ограничение пилота. Увеличивайте только после измерения RTF и задержки. Большое количество потоков потребует отдельного нагрузочного теста и более мощного сервиса.

```bash
docker compose down
```

## 4. Dockerfile для FreeSWITCH (необязательно)

`freeswitch/Dockerfile.optional` — шаблон, если в будущем вы решите контейнеризировать уже имеющийся Debian-based образ FreeSWITCH. Не используется в compose. Нужен совместимый пакет `mod-audio-stream.deb` для точной версии FS, ОС и архитектуры. Пакет, SIP-конфиг, секреты и медиа-порты не входят в комплект. Существующую АТС менять не нужно.

## Источники и проверка

- https://github.com/voicekit-team/T-one (Dockerfile, tone/demo/website.py, tone/pipeline.py)
- https://github.com/amigniter/mod_audio_stream
- https://modrealtime.ai/docs/mod-audio-stream
- Синтаксис и YAML проверены; Docker Engine и реальная АТС в среде подготовки отсутствуют. Сборку образов, совместимость с вашим конкретным тегом и производительность нужно проверить на вашей VM.
