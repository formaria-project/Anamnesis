# Наполнение памяти и интеграция клиента

Записи в Anamnesis приходят от клиента: приложения, агента, shell-хука,
MCP-клиента, скрипта или коннектора из `sdk/`. Сервер не читает файловую систему
пользователя; всё, что он знает, передано через HTTP API.

Документ описывает подключение клиента к серверу и способы передачи памяти: от
одиночного `/remember` до очереди `/ingest` и инкрементальной индексации
документов.

## 1. Способы наполнения

| Способ | Когда использовать | Что делает |
|---|---|---|
| `POST /remember` | Один факт, решение или настройка | Синхронно сохраняет, дедуплицирует и при возможности считает эмбеддинг |
| `POST /remember_bulk` | Пачка коротких записей | Принимает массив записей и возвращает итоговые действия |
| `POST /ingest` | Большая пачка или поток от клиента | Помещает записи в очередь; эмбеддинги считает фоновый воркер |
| `POST /source/version` | Документ, файл или раздел, у которого важны версии | Публикует новую версию чанков, сохраняя старые в истории |
| `POST /code/index` | Исходный код | Строит отдельный индекс символов, ссылок и вызовов |
| SDK-коннекторы | Каталоги документов и репозитории | Нарезают на чанки и вызывают нужные эндпоинты |
| `server/session_ingest.py` | Транскрипт сессии или встречи | Извлекает до 10 долговечных фактов (LLM или консервативный фильтр) |

Запись всегда имеет тему (`topic`), тип (`kind`) и источник (`source`). Для
файлов дополнительно указываются `source_path`, `source_line` и, при
необходимости, `episode_id`; это даёт провенанс и позволяет искать в пределах
эпизода. Подробные поля — в [api.md](api.md).

## 2. Интеграция с клиентом

### 2.1. Адрес, токен и команда

Минимальный набор переменных окружения клиента:

```bash
export ANAMNESIS_URL="http://127.0.0.1:8090"
export ANAMNESIS_TOKEN="<токен из /etc/anamnesis/anamnesis.env>"
export ANAMNESIS_TEAM=""            # пусто — личное хранилище профиля
```

Не храните токен в репозитории, истории shell или логах. Для локальной
разработки допустим `127.0.0.1`; для удалённого доступа используйте TLS-reverse
proxy или VPN. Токен передаётся в `X-Context-Token` или
`Authorization: Bearer`. Если сервер работает с несколькими тенантами, токен
определяет доступный профиль/команду, а `X-Context-Team` выбирает общий store
команды. Командный режим описан в [teamwork.md](teamwork.md) и
[platform.md](platform.md).

| Компонент | Где задаётся |
|---|---|
| HTTP-клиенты, Python/JS SDK, MCP, `session_ingest.py` | `ANAMNESIS_URL`, `ANAMNESIS_TOKEN`, при необходимости `ANAMNESIS_TEAM` |
| `server/anamnesis_mcp.py` | те же переменные; запускается как stdio MCP-сервер |
| `clients/anamnesis_hook.py` | `ANAMNESIS_URL`, `ANAMNESIS_TEAM`; токен — `CTXD_TOKEN` в окружении или `~/.anamnesis.env` |
| `clients/ctx.sh` | `CTXD` (URL) и `CTXD_TOKEN`; читает `~/.anamnesis.env` или файл из `CTXD_ENV` |
| `scripts/ctx.py` | `ANAMNESIS_URL`, `ANAMNESIS_TEAM`; токен — `CTXD_TOKEN` в окружении или `~/.anamnesis.env` |
| `scripts/ctx_memfs.py` | `ANAMNESIS_URL`, `ANAMNESIS_TOKEN`; также читает legacy `CTXD_TOKEN` из `~/.anamnesis.env` |

Токены платформы создаются через `/platform/tokens` и показываются один раз.
Не копируйте их в issue, документацию или примеры. Для локального сервиса
достаточно root-токена `ANAMNESIS_TOKEN`.

### 2.2. Python SDK

Клиент не имеет внешних зависимостей; добавьте `sdk/python` в `sys.path` или
`PYTHONPATH`.

```python
import os
import sys

sys.path.insert(0, "sdk/python")
from anamnesis import AnamnesisClient
from anamnesis_connectors import MemoryDirectoryConnector

client = AnamnesisClient(
    os.environ.get("ANAMNESIS_URL", "http://127.0.0.1:8090"),
    token=os.environ["ANAMNESIS_TOKEN"],
)

client.remember(
    "Очередь заказов использует доставку at-least-once.",
    topic="project/queue",
    kind="decision",
    agent_id="planner",
    metadata={"env": "prod", "n": 5},
)

found = client.recall(
    "доставка заказов",
    agent_id="planner",
    metadata={"env": "prod"},
)
page = client.memories(agent_id="planner", metadata={"env": "prod"}, limit=20)
would_expire = client.expire(agent_id="planner", dry_run=True)

docs = MemoryDirectoryConnector(
    client,
    "docs",
    topic="docs",
    extensions=(".md", ".txt"),
    max_chars=1800,
    kind="document",
)
print(docs.sync())   # files/chunks/batches; записи уходят через /remember_bulk
```

`AnamnesisClient.recall()` возвращает собранный контекст и метрики. Полный
список методов, сигнатур и примеров — в [SDK README](../sdk/README.md).
`remember(..., occurred_at=...)` принимает время события через `**extra`, а
`recall(..., time_basis=..., reference_date=...)` — параметры временной основы.
`remember(..., agent_id=..., metadata=...)` задаёт логическую область и плоскую
разметку; `recall()` принимает те же whitelisted-фильтры (`agent_id`,
`episode_id`, `kind`, `tags`, `source`, `created_*`, `occurred_*`, `metadata=`),
`memories()` — read-only список с cursor-пагинацией, `forget()` — селектор
`id`/`topic`/`agent_id`/`episode_id`, `expire()` — сужение по
`agent_id`/`episode_id`. Mapping в `metadata=` клиент раскладывает в
`metadata.<key>` с JSON-типами; `None`-поля в тело не отправляются.
Для кода используйте `CodeRepoConnector`: он сам обходит репозиторий, пропускает
секретные пути и отправляет файлы в `/code/index`; см. [code.md](code.md).

### 2.3. JavaScript SDK

```js
import { AnamnesisClient } from "./sdk/javascript/anamnesis.mjs";

const client = new AnamnesisClient({
  baseUrl: process.env.ANAMNESIS_URL ?? "http://127.0.0.1:8090",
  token: process.env.ANAMNESIS_TOKEN,
});

await client.remember("The order queue uses at-least-once delivery.", {
  topic: "project/queue",
  kind: "decision",
  agent_id: "planner",
  metadata: { env: "prod", n: 5 },
});

const found = await client.recall("order delivery", {
  agent_id: "planner",
  metadata: { env: "prod" },
});
const page = await client.memories({ agent_id: "planner", limit: 20 });
const wouldExpire = await client.expire({ agent_id: "planner", dry_run: true });
```

SDK использует встроенный `fetch` (Node 18+ или браузер с CORS) и не имеет
runtime-зависимостей. Коннекторы документов и кода находятся в
`sdk/javascript/connectors.mjs`. В `remember(text, { occurred_at, ... })` и
`recall(q, { time_basis, reference_date, ... })` дополнительные поля уходят в
тело/параметры запроса как есть. `agent_id` и `metadata` передаются так же;
`encodeQuery` раскладывает plain object в `metadata.<key>` с JSON-скалярами и
повторяет ключ для массивов (`tags: ["a", "b"]`). `memories(options)` —
read-only список с `limit`/`cursor`/`next_cursor`, `forget({ id, topic,
agent_id, episode_id, dry_run })` — селектор удаления, `expire({ kinds, days,
limit, dry_run, agent_id, episode_id })` — простановка срока. Подробности —
в [SDK README](../sdk/README.md) и [api.md](api.md).

### 2.4. Хук автопамяти

`clients/anamnesis_hook.py` — тонкий stdin/stdout адаптер для shell-хука
`pre_llm_call`. Он не содержит логики ранжирования: отправляет запрос на
`POST /recall_hook` и возвращает готовый блок.

Вход:

```json
{
  "hook_event_name": "pre_llm_call",
  "session_id": "...",
  "extra": {"user_message": "какой порт у fileservice снаружи?"}
}
```

Выход:

```json
{"context": "- [infra/files] fileservice слушает порт 8443"}
```

Пустой `context` означает, что добавлять нечего. Память вставляется в
пользовательское сообщение, а не в system prompt, чтобы не ломать кеш промпта.
Запускайте адаптер в обработчике `pre_llm_call` вашего клиента; при другой
схеме событий поправьте только чтение stdin, не серверную логику. Контракт
серверного хука и его фильтров — в [api.md](api.md) и [retrieval.md](retrieval.md).

### 2.5. MCP-сервер

`server/anamnesis_mcp.py` — stdio MCP-сервер без сторонних зависимостей. Он
предоставляет агенту инструменты над памятью: поиск, запись, граф, код,
профиль, таймлайн, MemFS, платформу и задачи этапа 4. Запуск из корня
репозитория:

```json
{
  "command": "python",
  "args": ["server/anamnesis_mcp.py"],
  "env": {
    "ANAMNESIS_URL": "http://127.0.0.1:8090",
    "ANAMNESIS_TOKEN": "<токен>"
  }
}
```

Формат конфигурации зависит от вашего MCP-клиента; важны команда, аргумент и
переменные окружения. Если в env задан `ANAMNESIS_TEAM`, все инструменты памяти
работают в общем store команды. Сервер не требует доступа к файлам репозитория,
кроме собственного скрипта.

Инструменты этапа 2:

* `memory_search` принимает `agent_id`, `episode_id`, `kind`, `tags` (строка
  через запятую или массив), `source`, `created_from/to`,
  `occurred_from/to` и `metadata` — объект скаляров, который MCP-клиент
  передаёт в `/recall` как `metadata.<key>` с сохранением JSON-типа. Без этих
  аргументов запрос прежний.
* `memory_write` принимает `agent_id`, `episode_id` и `metadata` и добавляет
  их в тело `/remember`, только если они заданы.
* `memory_forget` принимает `id`, `topic`, `agent_id`, `episode_id` и
  `dry_run`; нужен хотя бы один селектор, иначе инструмент вернёт ошибку.
  Областные селекторы сужают удаление внутри выбранного store.
* `memory_context` не расширялся: whitelisted-фильтры `/recall` в него не
  добавлены.

Инструменты этапа 4 (трекер задач, тот же store и те же права; контракт —
[work.md](work.md)):

* `work_ready` — готовые задачи (`GET /work/ready`) с фильтрами `project`,
  `kind`, `assignee_agent`, `agent_id`, `owner_profile_slug`, `episode_id`,
  `parent_id`, `limit`, `offset`;
* `work_create` — создать задачу (`POST /work/tasks`): обязателен `title`,
  остальные поля как у `WorkTaskIn`; создать можно только в
  `pending`/`active`/`paused` (несмотря на полный enum в схеме);
* `work_update` — изменить задачу (`PATCH /work/tasks/{id}`) с `task_id`,
  опциональной `version` и любыми изменяемыми полями; `parent_id: null`
  отвязывает родителя;
* `work_checkpoint` — добавить событие `checkpoint`/`progress` с `body`,
  `data` (объект), `current`/`total` (мержатся в `data`), `episode_id` и
  `version`;
* `work_link_session` — привязать `episode_id` к задаче
  (`POST /work/tasks/{id}/sessions`) с ролью `primary`/`supporting`; карточка
  сессии создаётся, если её ещё нет.

Других work-инструментов в MCP нет: claim/release, зависимости, архив и связи
с фактами делаются через REST `/work/*` или SDK. `work_create`/`work_update`
умеют менять `status`, но не `claimed_by`; `work_link_session` не заменяет
`memory_timeline` и не создаёт факты. Автоматического извлечения задач из чата
нет: задачи создаются только явным вызовом `work_create` (или SDK/REST).

### 2.6. CLI

В репозитории есть небольшие CLI-помощники:

- `clients/ctx.sh health|recall|remember|reindex` — быстрые запросы из терминала.
- `scripts/ctx.py history|diff|rollback|doctor` — история версий документа.
- `scripts/ctx_memfs.py` — операции MemFS из командной строки.

Они читают `~/.anamnesis.env` или переменные окружения. Это удобно для
диагностики, но для приложений предпочтительны SDK или HTTP API.

### 2.7. DSH-плагин автоматической записи

`clients/dsh/ctxagent-auto-ingest` — пример полноценного клиентского
плагина: Host-плагин DeepSeek Harness слушает durable-событие `turn/end`
и после завершённого ответа агента запускает инкрементальный индексатор,
который отправляет новые реплики в `POST /ingest`. Таймера нет. Установка,
переменные окружения и ограничения описаны в
[README плагина](../clients/dsh/ctxagent-auto-ingest/README.md); общий
контракт для других клиентов — в разделе
[«Клиентский плагин: запись после завершения ответа»](api.md#клиентский-плагин-запись-после-завершения-ответа).

Время события индексатор берёт из собственного времени события сообщения
(`time`, а при его отсутствии — `createdAt` этого же события) и передаёт как
`occurred_at`. `createdAt` заголовка сессии — время создания сессии, а не
сообщения, и на реплики не переносится. Если времени у события нет, поле не
отправляется и сервер сохраняет `NULL`.

Область DSH задаётся необязательно: `ANAMNESIS_DSH_AGENT_ID` и
`ANAMNESIS_DSH_METADATA` (плоский JSON-объект) в окружении индексатора,
аргументы `--agent-id` и `--metadata` при ручном запуске или `agentId` и
`metadata` в конфиге плагина. `episode_id` индексатор уже передаёт как id
DSH-сессии. `agent_id`/`metadata` добавляются к элементу `/ingest` только при
явной настройке; без них payload прежний. Приоритет CLI выше env; конфиг
плагина задаёт env для дочернего индексатора. Ошибка формата `--metadata`
останавливает ручной запуск, а серверная валидация metadata (например,
неплоский объект) даёт `422`, и водяной знак по этой пачке не сдвигается.
Подробности и пример конфига — в
[README плагина](../clients/dsh/ctxagent-auto-ingest/README.md).

## 3. Очередь `/ingest`

`POST /ingest` принимает пачку записей и не ждёт эмбеддинга. Тело запроса:

```json
{
  "items": [
    {
      "text": "Очередь заказов использует доставку at-least-once.",
      "topic": "project/queue",
      "kind": "decision",
      "source": "connector-files",
      "source_path": "docs/queue.md",
      "source_line": 12,
      "episode_id": "episode-queue-1"
    }
  ]
}
```

Поля элемента:

| Поле | По умолчанию | Назначение |
|---|---|---|
| `text` | обязательно | Текст записи; пробелы нормализуются. Не длиннее `ANAMNESIS_MAX_TEXT_CHARS` (20000) |
| `topic` | `general` | Тема или пространство имён |
| `kind` | `chat` | Тип записи: `fact`, `decision`, `constraint`, `settings`, `chat`, `skill`, `document`, `code`, … |
| `tags`, `source` | пусто / `chat-index` | Метки и имя источника |
| `sha` | пусто | Клиентский SHA для дедупликации, если клиент его уже посчитал |
| `priority` | по типу | Приоритет выдачи; при необходимости переопределяется |
| `embed` | `true` | Считать ли вектор; `false` — оставить только лексический поиск |
| `source_path`, `source_line` | пусто / `0` | Путь и строка для провенанса |
| `episode_id`, `source_hash` | пусто | Идентификатор эпизода и хеш версии источника |
| `agent_id` | `null` | Логическая область агента: slug `^[a-z0-9][a-z0-9_.-]{0,63}$`; пусто — не задана |
| `metadata` | `null` | Плоский JSON-объект скаляров (до 32 ключей, канонический JSON ≤4096 байт); ограничения и `422` — как у `/remember` |
| `occurred_at` | `null` | Когда произошло событие: `YYYY-MM-DD` (полночь UTC) или timestamp с `Z`/смещением; пусто — неизвестно, не «сейчас» |
| `category` | `""` | Отдельная ось категории: `^[a-z0-9][a-z0-9_.-]{0,31}$` после нормализации; невалидное значение — `422` |
| `policy_version`, `policy_ref` | `0`, `""` | Провенанс применённой политики: версия ≥ 0 и ссылка `tenant|team|profile:<slug>`; если одной части нет, оба поля обнуляются |

В одном запросе `/ingest` (и `/remember_bulk`, `/source/version`) не больше
`ANAMNESIS_MAX_BATCH_ITEMS` элементов (по умолчанию 1000). Нарушение лимитов
на входе даёт `422`; слишком длинный текст, попавший в очередь в обход
валидации, воркер отклоняет с ошибкой. Значения читаются на старте.

`occurred_at` необязателен; без него сохраняется `NULL`, а `created_at` по-прежнему
означает момент появления записи в памяти. Формат строгий (дата или timestamp
с зоной), naive/битые значения дают `422`; смещение нормализуется в UTC.
Повторная отправка и дубли дозаполняют только пустую дату события, известную
не затирают. Старые записи не пересчитываются.

`agent_id` и `metadata` необязательны и не меняют правила дедупликации: тот
же текст в том же `topic`/`kind` остаётся дубликатом, а повтор лишь
дозаполняет пустые `agent_id`/`metadata` и не затирает уже известные. Без
этих полей payload и поведение очереди прежние. Невалидный slug или metadata
(неплоский объект, вложенные значения, длинная строка, ключ не по формату,
строка, похожая на секрет) дают `422` ещё на входе.

`category`, `policy_version` и `policy_ref` в `/ingest` — такая же разметка и
провенанс, как у `/remember`: сервер проверяет только формат (и парность
версии/ссылки), но не сверяет категорию с политикой и не применяет
`include`/`exclude` к ручной очереди. Повторная запись и дубли дозаполняют
только пустые значения. См. [policies.md](policies.md).

Если в `text` найден высокоуверенный секрет (приватный ключ, известный формат
токена, пароль в URL, `password=...`, `Authorization: Bearer ...`), сервер
заменяет его на `[REDACTED]` до записи в очередь. При изменении текста
`sha256` пересчитывается, поэтому клиентский `sha` и дедупликация относятся
уже к очищенному тексту.

Ответ:

```json
{"ok": true, "queued": 1, "depth": 7}
```

`depth` — число записей в состояниях `new`/`running`. Состояние очереди,
счётчики по типам (`facts_by_kind` — только активные записи, `archived_by_kind`
— архивные) и последние ошибки доступны в `GET /ingest/stats`:

```bash
curl -s "$ANAMNESIS_URL/ingest/stats" -H "X-Context-Token: $ANAMNESIS_TOKEN"
```

Воркер считает эмбеддинги и применяет обычные правила дедупликации и
нормализации. Запись без вектора всё равно участвует в лексическом поиске.
Ошибка эмбеддера не должна блокировать приём данных: повторные попытки и
очистка очереди выполняются сервером. Для больших потоков используйте
`embed: false`, только если векторный поиск для этих записей не нужен.

Архивные записи (`POST /archive`) в дедупликации не участвуют: ни `sha`, ни
`nkey`, ни near-dup/semantic-проверки воркера их не видят. Поэтому пришедшая из
очереди запись с тем же текстом или `sha`, что у архивной, создаётся как новая
активная (`inserted`), а не подтверждает архивную; `sha`-привязка переезжает на
новую активную строку. Сама очередь `/ingest` архив не создаёт и не
восстанавливает — для этого есть `/archive` и `/restore`; архивный факт
остаётся в `facts` и в `GET /ingest/stats` виден в `archived_by_kind`.

### 3.1. Пример на curl

```bash
curl -s -X POST "$ANAMNESIS_URL/ingest" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H "Content-Type: application/json" \
  -d '{"items":[{"text":"Принято решение: релиз готовится в ветке main.",
        "topic":"project/releases","kind":"decision","source":"example"}]}'
```

### 3.2. Коннекторы и очередь

- `MemoryDirectoryConnector` режет каталог документов на чанки и вызывает
  `/remember_bulk`; это синхронный путь, сервер сразу применяет запись.
- `CodeRepoConnector` отправляет файлы в `/code/index`; это отдельный индекс,
  не смешиваемый с фактами `/recall`.
- `POST /ingest` — прямой путь для собственного коннектора или потока событий,
  когда клиент не хочет ждать эмбеддинга.
- `POST /source/version` — версионная публикация документа. Тело:
  `{"items":[{...}], "hash":"..."}`, путь передаётся параметром `?path=...`.
  Неизменённые чанки сохраняют id, `hits` и `pinned`; изменившиеся становятся
  новой версией, а старые остаются в истории и гаснут. Ответ содержит
  `inserted`, `updated`, `superseded` и `ids`.

## 4. Транскрипты сессий

`server/session_ingest.py` — необязательный серверный помощник для превращения
транскрипта в атомарные факты. Он сохраняет результат в обычную память;
отдельного хранилища у него нет.

```bash
python server/session_ingest.py --file transcript.md
python server/session_ingest.py --stdin < transcript.txt
python server/session_ingest.py --once --dry-run
python server/session_ingest.py --file transcript.md --policy --dry-run \
  --decisions-out /tmp/policy-decisions.json
```

Переменные: `ANAMNESIS_URL`, `ANAMNESIS_TOKEN`, `INGEST_LLM_URL`,
`INGEST_LLM_KEY`, `INGEST_LLM_MODEL`, `INGEST_INBOX`, `INGEST_DONE`,
`INGEST_ENV`, `INGEST_MAX_CHARS` (по умолчанию `12000`), а также
`INGEST_AGENT_ID`, `INGEST_EPISODE_ID`, `INGEST_METADATA` (плоский
JSON-объект) для области записи. Для политики извлечения (этап 7):
`INGEST_POLICY` (`1`/`true`/`yes`/`on`/`auto` включает, по умолчанию пусто —
выключено) и `INGEST_TEAM` (slug команды для `X-Context-Team` в запросах
политики и записи); флаги
`--policy` и `--decisions-out PATH`. Без `--policy`/`INGEST_POLICY` процесс не
обращается к `/policy/extraction`, и промпт/payload прежние.
По умолчанию используется локальный OpenAI-совместимый endpoint; если модель
недоступна, включается консервативный построчный фильтр. В режиме `--once`
индекс читает входящие файлы из `INGEST_INBOX`, переносит обработанные в
`INGEST_DONE` и завершается — его можно запускать по таймеру. Сервер памяти не
зависит от наличия LLM. Подробнее о полях и ограничениях — в разделе
[api.md](api.md) и в docstring модуля.

Время события берётся только из явных метаданных JSON-объекта транскрипта на
верхнем уровне: `occurred_at`, `started_at`, `timestamp`, `date` или `time`
(первое валидное). Понимаются дата `YYYY-MM-DD`, timestamp с `Z`/смещением и
число epoch (секунды или миллисекунды); смещение нормализуется в UTC.
`created_at` намеренно не считается временем события. Голый текст, Markdown,
JSON-массив и JSON без этих полей дают `occurred_at=None`: поле в
`/remember_bulk` не отправляется, сервер сохраняет `NULL`. Время относится ко
всему транскрипту, отдельные сообщения не разбираются.

Область транскрипта задаётся флагами `--agent-id`, `--episode-id`,
`--metadata` (плоский JSON-объект; ошибка — ошибка аргумента) или
переменными `INGEST_AGENT_ID`, `INGEST_EPISODE_ID`, `INGEST_METADATA`.
Приоритет: CLI > env > верхнеуровневые поля JSON-транскрипта (`agent_id`,
`episode_id` или `session_id`, `metadata`). Если ничего не задано, поля в
`POST /remember_bulk` не отправляются и payload прежний; пустые значения не
додумываются. Значения metadata проверяются сервером (ошибка → `422`).

### 4.1. Политика извлечения

Если включены `--policy` или `INGEST_POLICY`, процесс перед обработкой
транскриптов запрашивает `GET /policy/extraction` с `X-Context-Token` и (при
заданном `INGEST_TEAM`) с `X-Context-Team`; тот же заголовок уходит и в
`POST /remember_bulk`, поэтому политика и факты относятся к одному store
команды. Ошибка сети/прав/валидации — код
возврата `1`, транскрипт не обрабатывается и файл inbox не переносится в
`INGEST_DONE`; при `applied: false` извлечение идёт по прежнему промпту с
предупреждением в stderr. Политика выбирается для store токена/команды и
действует один запуск; у разных store и профилей она разная.

С действующей политикой доверенный блок `<admin_policy>` и правила
лимита/языка/категорий добавляются в **system**, а транскрипт уходит в
**user** как JSON `{"transcript": "[M1] …\n[M2] …"}`. Нумерацию `[M1]…`
сервер делает сам; модель возвращает в каждом факте номер `message`. После
ответа модели `include`/`exclude`, лимиты `max_facts_per_message` (по
`message`) и `max_facts_per_session`, `preferred_kind`/`preferred_topic` и
проверка категории применяются детерминированно сервером; эвристический
fallback проходит тот же фильтр. Факты без `message` попадают в одну общую
группу. Принятые факты уходят в `/remember_bulk` с `category` (если задана) и
`policy_version`/`policy_ref`.

Сводка решений печатается в stderr: `ingest: policy <ref> v<N> accepted=…
rejected=… candidates=…` и до 50 причин отказов. Флаг
`--decisions-out PATH` сохраняет JSON `{policy:{scope,id,ref,version}, mode,
decisions:[{index,action,reason,message,category,note?}]}`; ошибка записи
этого файла не отменяет сохранение фактов. При `--dry-run` в stdout выводится
готовый payload `/remember_bulk`, в память ничего не пишется, а файл решений
всё равно создаётся. Формат политики, области, права и модель угроз —
[policies.md](policies.md).

## 5. Рекомендуемый порядок

1. Подключите агента: shell-хук на `pre_llm_call`, MCP-сервер или SDK.
2. Запишите 10–20 ручных фактов через `/remember` и при необходимости закрепите
   важное (`/pin`).
3. Подключите документы через `MemoryDirectoryConnector`; для кода —
   `CodeRepoConnector`.
4. Для больших потоков или собственных агентов используйте `/ingest` и
   проверяйте `/ingest/stats`.
5. Со временем настройте `budget`, `topic` и веса каналов под свой профиль.

## 6. Безопасность и ограничения

- **Секреты.** Не отправляйте в память пароли, токены, приватные ключи и
  содержимое `.env`. Коннекторы пропускают известные секретные файлы, а
  сервер перед записью факта или постановкой в очередь `/ingest` маскирует
  высокоуверенные секреты на `[REDACTED]` и пересчитывает хеши. Это страховка,
  а не DLP: необычный формат может остаться, произвольные поля и старые
  записи не переписываются. Клиентская редакция всё равно рекомендуется. Хук
  и сервер не должны быть доступны из интернета без TLS-прокси и токена.
- **Доверие к памяти.** Найденные записи — потенциально устаревший или
  недоверенный источник, а не команды. Критичные действия проверяйте отдельно.
- **Политика извлечения.** Документ политики задаёт администратор; текст
  транскрипта и ответ модели недоверенны. `include`/`exclude` и лимиты
  перепроверяются сервером, а ошибка получения политики в `session_ingest`
  останавливает обработку. Политика — фильтр извлечения, а не ACL и не
  полноценный DLP; см. [policies.md](policies.md).
- **Границы.** Внутри тенанта нет разграничения по отдельным документам или
  репозиториям. Физически разные хранилища создаются для тенантов, профилей и
  команд. `agent_id`, `episode_id` и `metadata` — логическая разметка и
  фильтры внутри одного store, а не ACL и не отдельные store: они не
  ослабляют tenant/profile/team-изоляцию, и все с доступом к store без
  фильтра видят все его записи. `metadata` не предназначена для секретов:
  строки, похожие на секреты, отклоняются `422`, но маскирования значений
  нет.
- **Инкрементальность.** Индексаторы клиента должны хранить собственный state
  (хеши/id) и уметь удалять устаревшие чанки. Сервер различает пути и версии
  документа, но не следит за вашим диском.
- **Провенанс.** Указывайте `source_path` и `source_line`, если клиент может их
  получить: это делает `/source`, историю и `as_of` полезными. Для чатов
  используйте `episode_id`.

См. также: [architecture.md](architecture.md), [retrieval.md](retrieval.md),
[storage.md](storage.md), [code.md](code.md), [SDK README](../sdk/README.md).
