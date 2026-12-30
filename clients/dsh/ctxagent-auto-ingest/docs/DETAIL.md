# Anamnesis: автозапись DSH

Host-плагин DeepSeek Harness. Он сохраняет реплики DSH-сессии в Anamnesis
**после завершения ответа агента**. Это парная часть к обычному recall-хуку:
перед ходом модель может получить память через `POST /recall_hook`, а после
хода этот плагин кладёт новые сообщения в `POST /ingest`.

## Как установить

1. Установите Python-зависимость индексатора (нужен Python 3.10+):

   ```bash
   python -m pip install -r clients/dsh/ctxagent-auto-ingest/ingest/requirements.txt
   ```

   Единственная внешняя зависимость — `zstandard` для чтения
   `session.v4.jsonl.zstd`.

2. Задайте адрес и токен Anamnesis. Можно в окружении или в файле
   `~/.anamnesis.env` (строки `KEY=VALUE`):

   ```dotenv
   ANAMNESIS_URL=http://127.0.0.1:8090
   ANAMNESIS_TOKEN=<ваш токен>
   ```

   Не коммитьте этот файл и не передавайте токен в `runCmd`. Приложение
   Anamnesis должно быть доступно с машины, где работает DSH.

3. Установите каталог `clients/dsh/ctxagent-auto-ingest` как локальный
   DSH-бандл: **Plugins → Add plugin** (или штатным менеджером бандлов
   профиля). В профиле появится строка `ctxagent-auto-ingest`; по умолчанию
   она включена. Перезапуск DSH не требуется, если менеджер сообщил, что
   бандл применён.

После установки новые реплики начинают сохраняться при следующем
завершённом ходе. Уже накопленную историю можно залить один раз вручную:

```bash
python clients/dsh/ctxagent-auto-ingest/ingest/dsh_sessions.py --dry   # оценка
python clients/dsh/ctxagent-auto-ingest/ingest/dsh_sessions.py         # отправка
```

## Когда срабатывает

Плагин слушает durable-журнал `session/event` и реагирует **только** на
`turn/end` с `reason.kind = 'completed'`: агент закончил ответ. На
`assistant/message` внутри хода, `tool/result`, `turn/start`, прерванный или
ошибочный ход, `assistant/message` промежуточного шага и на сессии
субагентов (`delegationDepth > 0`) запись не запускается. Таймера и опроса
нет.

Индексатор берёт из `~/.dsh/sessions/**/session.v4.jsonl.zstd` только события
после водяного знака `dsh_sessions.state.json`, режет текст на чанки, применяет
эвристическую редакцию секретов и отправляет пачки в `POST /ingest`
(тема `dsh/chat/<YYYY-MM>`, `kind=chat`, `episode_id` = id сессии). Формат
сессий DSH может меняться между версиями; этот плагин рассчитан на формат
`session.v4`. Если задана область, к элементам добавляются `agent_id` и
`metadata`; без явной настройки payload прежний.

## Настройки

| Поле | По умолчанию | Смысл |
|---|---|---|
| `enabled` | `true` | выключить автозапись, не удаляя бандл |
| `runCmd` | соседний `ingest/run.cmd` (Windows) или `ingest/run.sh` | переопределить лаунчер; путь относительно каталога плагина или абсолютный |
| `agentId` | пусто | необязательная область `agent_id` (slug); также принимается `agent_id` |
| `metadata` | пусто | необязательный плоский JSON-объект или JSON-строка; объект передаётся как JSON |

Плагин передаёт `agentId` в `ANAMNESIS_DSH_AGENT_ID`, а `metadata` — в
`ANAMNESIS_DSH_METADATA` дочернего индексатора. `episode_id` остаётся id
DSH-сессии. Пример конфигурации:

```yaml
- insert:
    - id: ctxagent-auto-ingest
      name: '@anamnesis/ctxagent-auto-ingest'
      config:
        enabled: true
        agentId: planner
        metadata:
          env: prod
```

Строковый вариант: `metadata: '{"env":"prod"}'`.

Лаунчер сам выбирает Python: переменная `ANAMNESIS_DSH_PYTHON`, затем
`python`/`python3` из `PATH`. В Windows-лаунчере используется `py -3` или
`python`; при необходимости задайте `ANAMNESIS_DSH_PYTHON` явно. Индексатор
читает настройки из окружения или `~/.anamnesis.env`; поддерживаются
`ANAMNESIS_URL`/`ANAMNESIS_TOKEN` (и алиасы `CTXD_URL`/`CTXD_TOKEN`).

Служебные файлы (`dsh_sessions.state.json`, журнал, ошибки) лежат вне
репозитория по умолчанию:

- Windows: `%LOCALAPPDATA%\Anamnesis\dsh-ingest`;
- Linux/macOS: `${XDG_STATE_HOME:-~/.local/state}/Anamnesis/dsh-ingest`.

Путь можно переопределить переменной `ANAMNESIS_DSH_STATE_DIR`. Другие
переменные индексатора: `ANAMNESIS_DSH_SESSIONS_DIR` (каталог сессий DSH),
`ANAMNESIS_DSH_PRIORITY` (по умолчанию 31; свежие записи не ждут длинный
backfill), `ANAMNESIS_DSH_EMBED` (`0` отключает векторы),
`ANAMNESIS_DSH_AGENT_ID` и `ANAMNESIS_DSH_METADATA` (плоский JSON-объект).
При ручном запуске те же значения задают флаги `--agent-id` и `--metadata`;
CLI имеет приоритет над env. Ошибку формата `--metadata` индексатор
останавливает до отправки, а `422` сервера не сдвигает водяной знак.

## Проверка

```powershell
# unit-тесты плагина
node --test clients/dsh/ctxagent-auto-ingest/test/auto-ingest.test.mjs

# оценка без отправки
python clients/dsh/ctxagent-auto-ingest/ingest/dsh_sessions.py --dry
```

После завершения ответа агента в журнале лаунчера должна появиться запись
`start ... rc=0`; в памяти свежий текст ищется через `memory_search`, а в
базе — `facts` с `source='dsh-chat-index'` и свежим `created_at`. Глубина
очереди видна в `GET /ingest/stats` (заголовок токена). Ошибка доставки не
обрывает ответ: индексатор сохраняет водяной знак только после успешной
отправки, поэтому следующий завершённый ход повторит отправку.

## Границы

- Это эвристическая фильтрация секретов, а не гарантия: не отправляйте в
  память то, что не должно храниться на сервере Anamnesis.
- Без модели эмбеддингов записи всё равно доступны лексическому поиску.
- Плагин не является частью сервера Anamnesis: это пример клиентской
  интеграции. Как сделать такой же плагин под другой клиент — раздел
  «Клиентский плагин: запись после завершения ответа» в [`docs/api.md`](../../../../docs/api.md).
