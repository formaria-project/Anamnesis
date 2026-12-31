<p align="center">
  <a href="README.md">English</a> · <a href="README.ru.md"><strong>Русский</strong></a>
</p>

<p align="center">
  <img src="assets/anamnesis-banner.png" alt="Anamnesis" width="100%">
</p>

# Anamnesis

Anamnesis — самохостируемый сервис долговременной памяти для LLM-агентов. Он
хранит факты, решения, ограничения, профили, таймлайн, документы MemFS и
историю сессий, а затем возвращает компактный блок контекста, который
помещается в бюджет токенов текущего запроса. Один экземпляр обслуживает
одного пользователя или небольшую команду; внешняя LLM не обязательна.

**Лицензия:** AGPL-3.0-or-later с дополнительными условиями §7 ·
**Python:** 3.12+ · **Версия:** 0.2.0

## Выберите режим

| Режим | Кому подходит | Как устроен |
|---|---|---|
| **Одиночный / локальный** | один пользователь или один агент | одно хранилище и один legacy-токен `ANAMNESIS_TOKEN`; SQLite по умолчанию или PostgreSQL |
| **Командный** | несколько людей и общие пространства | личные store профилей `u_<profile>` и общие store команд `t_<team>`; заголовок `X-Context-Team` выбирает store команды на один запрос |

| Бэкенд | Роль | Что даёт |
|---|---|---|
| **SQLite** | режим по умолчанию и путь отката | один файл (`ANAMNESIS_DB`) плюс файлы тенантов в `ANAMNESIS_TENANT_DIR`; векторы опционально через `sqlite-vec`; отдельный сервер не нужен |
| **PostgreSQL 16 + pgvector** | production-бэкенд | полнотекстовый поиск на `tsvector` и векторы HNSW в `pgvector`; отдельная схема на тенант/store; нужны расширения `vector` и `unaccent` |

Один запрос всегда использует ровно один store — личный или выбранный
командный. Результаты из разных store не объединяются. Модель, роли и коды
ошибок — в [teamwork.md](docs/teamwork.md) и [platform.md](docs/platform.md);
сравнение бэкендов — в [postgres.md](docs/postgres.md).

## Почему Anamnesis

- **Один сервис без внешней векторной БД и очереди-демона.** Факты,
  полнотекстовый поиск, векторы, граф и MemFS лежат в SQLite или PostgreSQL;
  воркер `/ingest` работает в том же процессе. Qdrant, Redis и брокер сообщений
  не нужны.
- **Жёсткий бюджет токенов.** `/recall` объединяет лексический, векторный,
  сущностный и опциональный графовый каналы через Reciprocal Rank Fusion, затем
  применяет лимиты по темам, удаляет почти-дубли и соблюдает `budget`; ответ
  содержит `tokens_est`, `budget` и `dropped`.
- **Управление качеством поиска.** У `/recall` есть необязательный
  `min_score`, стеммер словоформ на стороне запроса (работает и в SQLite, и в
  PostgreSQL без пересборки FTS-индекса), диагностическая причина
  `vector_reason`, если векторный канал не смог участвовать, и явная оценка
  полезности: `POST /feedback` с `useful`/`wrong` сдвигает ранг факта в
  пределах `0.5×…1.5×`. Обычный `/recall` больше не пишет usage без явного
  `track_hits=true`. См. [docs/retrieval.md](docs/retrieval.md) и
  [docs/api.md](docs/api.md).
- **Время события, а не только записи.** Необязательный `occurred_at`
  отличает, когда событие произошло, от того, когда запись попала в память.
  `/recall` понимает `time_basis=occurred`, опорную дату `reference_date` и
  явный диапазон `occurred_from`/`occurred_to`; по умолчанию ранжирование
  прежнее (`time_basis=created`). Формат и семантика — в
  [docs/api.md](docs/api.md).
- **Области памяти и типизированные фильтры metadata.** У факта могут быть
  необязательные `agent_id`, `episode_id` и плоский объект `metadata`.
  `/recall` принимает whitelisted-фильтры по ним, включая типизированное
  равенство `metadata.<key>` (`"true"` и `true` различаются), а read-only
  `GET /memories` показывает записи с keyset-пагинацией. `/forget` и
  `/expire` можно сузить по области. Области — логическая разметка внутри
  одного store, а не ACL; см. [docs/api.md](docs/api.md),
  [docs/retrieval.md](docs/retrieval.md) и [docs/storage.md](docs/storage.md).
- **Политики извлечения и категории.** Администратор может опубликовать
  версионируемую политику для тенанта, команды или профиля: include/exclude,
  лимиты фактов, язык, предпочтительные kind/topic, объявленные категории и
  дополнительные инструкции. Их соблюдают `session_ingest` (по явному
  включению) и LLM intake/Dream; ручная запись работает как раньше и лишь
  получает разметку категории и провенанс. Без опубликованной политики ничего
  не меняется; см. [docs/policies.md](docs/policies.md).
- **Память без инвалидации кеша промпта.** Хук `pre_llm_call` добавляет
  найденную память в пользовательское сообщение, а не в system prompt.
- **Работа без LLM.** `ANAMNESIS_LLM_URL` и `ANAMNESIS_LLM_MODEL` по умолчанию не
  заданы, внешние запросы к LLM не идут. Эмбеддинги тоже опциональны: без
  `ANAMNESIS_EMBED_URL` работают лексический и сущностный каналы.
- **Физическая изоляция профилей и команд.** У каждого профиля и команды свой
  SQLite-файл или PostgreSQL-схема. Скоупы токена и роль участника команды
  проверяются на каждом запросе; ACL на отдельную запись внутри общего store
  нет.

## Быстрый старт (SQLite)

Нужен Python 3.12+.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
mkdir -p data

export ANAMNESIS_BACKEND=sqlite
export ANAMNESIS_DB="$PWD/data/context.db"
export ANAMNESIS_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

uvicorn --app-dir server anamnesis:app --host 127.0.0.1 --port 8090
```

В другом терминале с тем же экспортированным `ANAMNESIS_TOKEN`:

```bash
curl -s http://127.0.0.1:8090/health

curl -s -X POST http://127.0.0.1:8090/remember \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project/queue","kind":"decision","text":"Очередь заказов использует доставку at-least-once."}'

curl -s -G http://127.0.0.1:8090/recall \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'q=доставка очереди заказов' --data-urlencode 'budget=500'
```

`/recall` возвращает `items`, собранный `context` и метрики `tokens_est`,
`budget`, `dropped`. Документация OpenAPI доступна по адресам
`http://127.0.0.1:8090/docs` и `/openapi.json`. `ANAMNESIS_TOKEN` — корневой
(legacy) токен: на публичном адресе его нужно задать. Пустой токен больше не
принимается молча: сервис не стартует без него, пока явно не задан
`ANAMNESIS_ALLOW_INSECURE=1`. Этот флаг отключает проверку токена и подходит
только для локальных тестов или отладки.

## PostgreSQL 16 + pgvector

PostgreSQL — production-бэкенд. Пример с `pgvector/pgvector:pg16` лежит в
[`deploy/postgres.compose.yml`](deploy/postgres.compose.yml); порт публикуется
только на `127.0.0.1:5433`.

```bash
export ANAMNESIS_BACKEND=postgres
export ANAMNESIS_PG_DSN='postgresql://anamnesis:CHANGE_ME@127.0.0.1:5433/anamnesis'
export ANAMNESIS_TOKEN='CHANGE_ME'
# Запустите ту же команду uvicorn, что и выше.
```

Чтобы перенести существующую базу SQLite, сначала снимите согласованную копию и
запустите мигратор только в **пустую целевую базу**:

```bash
ANAMNESIS_PG_DSN="$ANAMNESIS_PG_DSN" python scripts/migrate_sqlite_to_pg.py \
  --sqlite data/context.db
```

Никогда не запускайте мигратор и тесты против рабочей базы. Примеры systemd — в
[`deploy/anamnesis.service`](deploy/anamnesis.service) и
[`deploy/anamnesis.env.example`](deploy/anamnesis.env.example); схема, настройки
поиска и тенанты описаны в [docs/postgres.md](docs/postgres.md).

## Пример: записал → обновил → recall уложился в бюджет

В репозитории есть синтетический пример про вымышленный проект Meridian:
11 записей в [`examples/abstract-dataset.json`](examples/abstract-dataset.json),
набор вопросов и команды воспроизведения — в
[`examples/neutral-benchmark.md`](examples/neutral-benchmark.md). Одна запись
`settings` говорит, что TTL кеша заявок равен 5 минутам; следующая запись
обновляет его до 15 минут. Первый `POST /remember` возвращает `inserted`,
второй — `superseded`; старое значение погашается, и `/recall` возвращает
только актуальное.

На этом наборе, в SQLite и без эмбеддера:

| Что получает агент | Записей | Оценка токенов |
|---|---:|---:|
| `GET /context` — вся активная память | 10 | 456 |
| `GET /recall?q=какой TTL кеша заявок сейчас&budget=120&limit=1` | 1 | 33 |

Это на 9 записей меньше (−90,0 %) и на 423 оценённых токена меньше (−92,8 %);
устаревшее значение 5 минут отсутствует в обоих ответах. Точечный ответ:

```text
- [project-meridian/cache/settings] TTL кеша заявок Meridian составляет 15 минут.  #cache #ttl #load-test
```

Это иллюстрация экономии контекста и погашения старых версий на синтетических
данных, а не отраслевой бенчмарк. Токены — приблизительная оценка сервера
(`ceil(длина текста / 3.2)`); результат зависит от набора, `budget`/`limit` и
отсутствия эмбеддера. Подробности и оговорки — в
[examples/neutral-benchmark.md](examples/neutral-benchmark.md).

## Командный режим за минуту

Командный режим — тот же сервер с профилями, командами и платформенными
токенами. Legacy-токен `ANAMNESIS_TOKEN` действует как root для администрирования;
полная модель, членство и коды ошибок — в [docs/teamwork.md](docs/teamwork.md) и
[docs/platform.md](docs/platform.md). Токены показываются один раз — сохраните
значение.

```bash
export ANAMNESIS_URL=http://127.0.0.1:8090
ROOT_TOKEN="$ANAMNESIS_TOKEN"   # legacy root-токен экземпляра

# 1. Команда acme и её общий store t_acme.
curl -s -X POST "$ANAMNESIS_URL/platform/teams" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"acme","name":"Acme"}'

# 2. Профиль Alice, её личный store u_alice и членство editor в acme.
curl -s -X POST "$ANAMNESIS_URL/platform/profiles" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"alice","name":"Alice","team":"acme","role":"editor"}'

# 3. Токен Alice: показывается один раз, сохраните его.
ALICE_TOKEN=$(curl -s -X POST "$ANAMNESIS_URL/platform/tokens" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"profile":"alice","name":"alice-laptop","role":"editor"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')

# Личное пространство: без заголовка X-Context-Team.
curl -s "$ANAMNESIS_URL/platform/whoami" -H "X-Context-Token: $ALICE_TOKEN"
# -> profile "alice", space "personal", store "u_alice", tenant "u_alice"

# Общее пространство команды: X-Context-Team выбирает его на один запрос.
curl -s "$ANAMNESIS_URL/platform/whoami" \
  -H "X-Context-Token: $ALICE_TOKEN" -H 'X-Context-Team: acme'
# -> profile "alice", team "acme", space "team", store "t_acme", role "editor"
```

Один и тот же токен чередует хранилища: `/remember` без заголовка пишет в
`u_alice`; с `X-Context-Team: acme` — в `t_acme`. Без заголовка запрос остаётся
личным. Общий store команды видят все её участники; для другой аудитории
заведите отдельную команду. Таблицы API, роли и ограничения — в
[docs/teamwork.md](docs/teamwork.md) и [docs/platform.md](docs/platform.md).

## Аккаунты и вход (этап 3)

Публичный API по-прежнему работает только по токенам: браузерная сессия не
принимается `/remember`, `/recall` и другими эндпоинтами данных, а
админ-эндпоинты аккаунтов и входа (`/platform/accounts*`,
`/platform/auth/events`, `/platform/group-map*`) требуют root-токен, а не сессию.
Вход для будущей веб-консоли опционален и по умолчанию выключен: установите
`ANAMNESIS_UI=1`, чтобы включить API входа `/ui/auth/*` и серверные сессии. В этап
3 входит только этот API; сами страницы `/ui` запланированы на этап 5.

Локальные аккаунты хранят пароли как Argon2id-хеши (`argon2-cffi` в
`requirements.txt`; `requirements-auth.txt` фиксирует проверенные версии),
256-битные токены сессий — только в виде SHA-256, проверяют CSRF и ограничивают
попытки входа по username и IP. [`scripts/auth_admin.py`](scripts/auth_admin.py)
создаёт первый локальный root и управляет аккаунтами, identity и сессиями;
например:

```bash
export ANAMNESIS_ENV_FILE=/etc/anamnesis/anamnesis.env
python3 scripts/auth_admin.py bootstrap --username admin
```

OIDC (Authorization Code + PKCE) для Authentik настраивается переменными
`ANAMNESIS_OIDC_*` (issuer, client id/secret, redirect URI, необязательные
автосоздание аккаунтов и сопоставление групп с командами/root). Старт с
`ANAMNESIS_UI=1` требует хотя бы одного способа входа: локального аккаунта,
корректного OIDC или `ANAMNESIS_TOKEN` как break-glass. Модель входа — в
[docs/auth.md](docs/auth.md), эксплуатация — в [docs/ops.md](docs/ops.md),
актуальный порядок обновления и отката — в [docs/update.md](docs/update.md).

## Задачи и сессии (этап 4)

Этап 4 добавляет лёгкий трекер работы для агентов и людей в тот же store, где
лежит память: в личный store профиля или в общий store команды, выбранный
заголовком `X-Context-Team`. Проекты, задачи (`goal`/`task`/`bug`/`idea`,
статусы `pending`/`active`/`blocked`/`paused`/`done`/`cancelled`, приоритеты,
прогресс, дерево `parent`), зависимости (`blocks`/`relates`/`duplicates`/
`supersedes`), аренда задачи агентом (`claim`/`release` с TTL и переменной
`ANAMNESIS_WORK_CLAIM_TTL`), append-only журнал событий, карточки сессий со
связями `primary`/`supporting` и связи задач/событий с существующими фактами
доступны по `/work/*`. У каждого store свои строки и независимые id; `reader`
читает, `editor` пишет, а владелец записи (`created_by`) или `admin` может
архивировать/восстановить задачу и сменить статус проекта; `force` в
claim/release — только для `admin`. Физического удаления задач нет, только
архивация.

API работает только по токенам (`/work/*`); есть пять MCP-инструментов
(`work_ready`, `work_create`, `work_update`, `work_checkpoint`,
`work_link_session`) и методы `work_*` в обоих SDK. HTML/JS-страницы
запланированы на этап 5; автоматического извлечения задач из чата и
автоматических summary-фактов нет. Полный контракт, список маршрутов, коды
ошибок и соответствие SDK/MCP — в [docs/work.md](docs/work.md).

## Точки входа

| Точка входа | Как использовать |
|---|---|
| **HTTP API** | `curl` или любой HTTP-клиент; OpenAPI по `/docs` и `/openapi.json`; справочник эндпоинтов — в [docs/api.md](docs/api.md) |
| **Python / JavaScript SDK** | клиенты без внешних зависимостей в [`sdk/python/`](sdk/python) и [`sdk/javascript/`](sdk/javascript); справочник и API коннекторов — в [sdk/README.md](sdk/README.md) |
| **Хук `pre_llm_call`** | [`clients/anamnesis_hook.py`](clients/anamnesis_hook.py) читает событие хука из stdin, вызывает `POST /recall_hook` и возвращает блок `context` для пользовательского сообщения; см. [docs/ingestion.md](docs/ingestion.md) |
| **stdio MCP-сервер** | `python server/anamnesis_mcp.py`; задайте `ANAMNESIS_URL`, `ANAMNESIS_TOKEN` и при необходимости `ANAMNESIS_TEAM`; см. [docs/ingestion.md](docs/ingestion.md) |
| **CLI-помощники** | [`clients/ctx.sh`](clients/ctx.sh), [`scripts/ctx.py`](scripts/ctx.py) и [`scripts/ctx_memfs.py`](scripts/ctx_memfs.py); читают `~/.anamnesis.env` или переменные окружения |
| **Пачки и коннекторы** | `POST /ingest` ставит пачки в очередь для воркера в том же процессе; `POST /source/version` публикует версионные чанки; коннекторы документов и кода есть в SDK; см. [docs/ingestion.md](docs/ingestion.md) |
| **Политики извлечения** | `GET/PUT /platform/policy` и `/platform/policy/versions` управляют версиями политик; `GET /policy/extraction` отдаёт эффективную политику; см. [docs/policies.md](docs/policies.md) |
| **DSH-плагин автозаписи** | [`clients/dsh/ctxagent-auto-ingest/`](clients/dsh/ctxagent-auto-ingest/README.md): Host-плагин DeepSeek Harness ждёт завершённый `turn/end` и отправляет новые реплики сессии в `POST /ingest`; общий контракт для других клиентов — в [docs/api.md](docs/api.md#клиентский-плагин-запись-после-завершения-ответа) |

Клиентские плагины развиваются постепенно: плагин автозаписи для DeepSeek
Harness уже реализован, плагины для остальных клиентов появятся в новых
версиях.

Минимальный клиент на Python:

```python
import os
import sys

sys.path.insert(0, "sdk/python")

from anamnesis import AnamnesisClient

client = AnamnesisClient("http://127.0.0.1:8090", token=os.environ["ANAMNESIS_TOKEN"])
client.remember("Очередь заказов использует доставку at-least-once.", topic="project/queue", kind="decision")
print(client.recall("доставка очереди заказов", budget=500)["context"])
```

Запускаемые примеры — в [`examples/README.md`](examples/README.md).

## Настройка

Основные переменные окружения:

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `ANAMNESIS_BACKEND` | `sqlite` | Движок хранения: `sqlite` или `postgres` |
| `ANAMNESIS_DB` | `/srv/anamnesis/context.db` | Путь к базе SQLite (в режиме PostgreSQL игнорируется) |
| `ANAMNESIS_PG_DSN` | — | Строка подключения PostgreSQL |
| `ANAMNESIS_TOKEN` | — | Корневой/legacy-токен для `X-Context-Token` или `Authorization: Bearer`; пустое значение требует `ANAMNESIS_ALLOW_INSECURE=1` |
| `ANAMNESIS_ALLOW_INSECURE` | — | `1` явно разрешает пустой `ANAMNESIS_TOKEN` и отключает аутентификацию (только локальные тесты/отладка). Без флага сервис не стартует с пустым токеном |
| `ANAMNESIS_UI` | `0` | `1` включает API входа `/ui/auth/*`, сессии и CSRF; страницы `/ui` запланированы на этап 5. Публичный API по-прежнему только по токенам |
| `ANAMNESIS_AUTH_COOKIE_SECURE`, `ANAMNESIS_AUTH_SESSION_TTL`, `ANAMNESIS_AUTH_SESSION_IDLE`, `ANAMNESIS_AUTH_MAX_FAILS`, `ANAMNESIS_AUTH_FAIL_WINDOW`, `ANAMNESIS_AUTH_ARGON2_*` | Secure-cookie; `43200`/`7200` с; `10`/`900` с; Argon2id `3`/`65536`/`2` | Настройки входа: безопасность cookie, абсолютный/idle-срок сессии, лимит и окно неудачных попыток, стоимость Argon2id; см. [docs/auth.md](docs/auth.md) и [docs/ops.md](docs/ops.md) |
| `ANAMNESIS_OIDC_*` | OIDC выключен | Authentik/OIDC: issuer, client id/secret, redirect URI, провайдер, scopes, таймаут, allow-lists автосоздания, привязка по email и TTL потока; см. [docs/auth.md](docs/auth.md) и [docs/ops.md](docs/ops.md) |
| `ANAMNESIS_TRUSTED_PROXY` | `0` | `1` — доверять левому `X-Forwarded-For` для хэша IP в сессиях/аудите; включайте только за доверенным reverse proxy, который перезаписывает заголовок |
| `ANAMNESIS_WORK_CLAIM_TTL` | `3600` | TTL аренды задачи (`claim`) по умолчанию в секундах, читается в момент claim; допустимо `30`–`604800` (нечисловое значение трактуется как `3600`). `ttl_seconds` в запросе важнее; см. [docs/work.md](docs/work.md) |
| `ANAMNESIS_LOG_LEVEL` | `INFO` | Уровень журнала в stderr (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` или `10`–`50`) |
| `ANAMNESIS_MAX_TEXT_CHARS` | `20000` | Максимальная длина одного `text` в `/remember`, bulk/version-входе и элементах `/ingest` |
| `ANAMNESIS_MAX_BATCH_ITEMS` | `1000` | Максимум элементов в одном запросе `/remember_bulk`, `/source/version` или `/ingest` |
| `ANAMNESIS_RATE_LIMIT`, `ANAMNESIS_RATE_WINDOW` | `300`, `60` | Запросов на токен (или на адрес клиента без токена) за окно в секундах, на процесс; `0` выключает ограничитель |
| `ANAMNESIS_PG_POOL_MIN`, `ANAMNESIS_PG_POOL_MAX`, `ANAMNESIS_PG_POOL_TIMEOUT` | `1`, `10`, `10` | Границы пула PostgreSQL и таймаут получения соединения в секундах |
| `ANAMNESIS_PG_VEC_METRIC`, `ANAMNESIS_PG_HNSW_M`, `ANAMNESIS_PG_HNSW_EF_CONSTRUCTION`, `ANAMNESIS_PG_HNSW_EF_SEARCH` | `l2`, `16`, `64`, `40` | Метрика (`l2` или `cosine`), параметры построения и ширина поиска HNSW PostgreSQL. Смена метрики/параметров построения пересобирает индекс при старте; подробности — в [docs/postgres.md](docs/postgres.md) |
| `ANAMNESIS_TENANT_DIR` | `<каталог ANAMNESIS_DB>/tenants` | Каталог SQLite-файлов именованных тенантов и store профилей/команд (`u_*.db`, `t_*.db`); в PostgreSQL store соответствует схема `tenant_<store>` (`tenant_u_alice`, `tenant_t_acme`), эта переменная не используется |
| `ANAMNESIS_EMBED_URL` | — | OpenAI-совместимый endpoint `/v1/embeddings`; без него эмбеддинги не считаются. Задаётся на процесс и общий для всех store (default, именованных тенантов, профилей и команд) |
| `ANAMNESIS_EMBED_MODEL`, `ANAMNESIS_EMBED_DIM` | `bge-m3`, `1024` | Модель и размерность эмбеддингов. Задаются на процесс и общие для всех store; для другой модели нужен отдельный экземпляр Anamnesis со своими env и базой. Смена модели в существующем store — `POST /reindex?force=true` |
| `ANAMNESIS_BUDGET` | `800` | Бюджет токенов по умолчанию |
| `ANAMNESIS_GRAPH_W` | `0` | Вес графового сигнала в recall; `0` выключает его |
| `ANAMNESIS_LLM_URL`, `ANAMNESIS_LLM_MODEL` | — | OpenAI-совместимый chat-endpoint и модель; если оба не заданы, LLM выключена |
| `ANAMNESIS_LLM_API_KEY` | — | Необязательный ключ провайдера |
| `ANAMNESIS_CODE_MAX_FILE_BYTES` | `262144` | Лимит на один файл при индексации кода |

Полный список — в [`server/anamnesis.py`](server/anamnesis.py). Храните секреты в
env-файле вне репозитория и ограничьте права на него. Пустой `ANAMNESIS_TOKEN`
отклоняется на старте на любом адресе, пока явно не задан
`ANAMNESIS_ALLOW_INSECURE=1`; этот флаг отключает проверку токена, пишет
предупреждение в журнал и предназначен только для тестов или локальной
отладки. Для удалённого доступа используйте TLS-reverse-proxy или приватную
сеть.

Эксплуатационная защита:

- **Журнал.** Сервер пишет в stderr строки с временем UTC, уровнем, логгером,
  id запроса и сообщением. Клиент может прислать `X-Request-ID` (безопасные
  1–64 символа), и тот же id вернётся в ответе. Необработанные ошибки
  возвращают JSON с тем же `request_id`. Ошибки запросов и фоновых воркеров
  попадают в журнал; подробности — в [docs/ops.md](docs/ops.md).
- **Лимиты входа и частоты.** Слишком длинный текст или пачка отклоняются
  валидацией запроса (`422`); слишком длинный текст из очереди/внутреннего
  вызова отклоняется с `413`/ошибкой очереди. Непубличные пути ограничены по
  токену (или по адресу клиента, если токена нет); превышение возвращает `429`
  с `Retry-After`. Лимиты действуют на процесс, поэтому у разных процессов —
  разные корзины.
- **Маскирование секретов.** Перед сохранением факта или постановкой текста в
  очередь `/ingest` сервер заменяет высокоуверенные секреты (приватные ключи,
  известные форматы токенов, учётные данные в URL, присваивания
  пароля/токена) на `[REDACTED]`; хеши и дедупликация считаются по уже
  очищенному тексту. Это страховка, а не DLP; старые записи не
  переписываются. См. [docs/api.md](docs/api.md).
- **Пул PostgreSQL и один лидер воркеров.** Соединения PostgreSQL берутся из
  `psycopg-pool` (`psycopg-pool>=3.2` в `requirements.txt`). Фоновые
  воркеры очереди, maintenance, LLM и графа запускает только один процесс на
  базу (session advisory lock в PostgreSQL, lock-файл рядом с SQLite-базой);
  остальные процессы обслуживают HTTP и подхватывают роль после ухода лидера.
  Подробности — в [docs/postgres.md](docs/postgres.md) и
  [docs/ops.md](docs/ops.md).

LLM-консолидация и dream выключены, пока не заданы обе переменные
`ANAMNESIS_LLM_URL` и `ANAMNESIS_LLM_MODEL`.

**Затухание по обращениям (этап 6, выключено по умолчанию).** У факта есть
`use_count` и `last_used_at`; выдача `/recall` с явным `track_hits=true`
(по умолчанию `false`) обновляет их одним батчем. `ANAMNESIS_DECAY=1`
включает экспериментальный
множитель `0.3…1.5` к скору по свежести и частоте обращения, защищает
`pinned`/`constraint`/`decision` и расширяет пул кандидатов. Флаг по умолчанию
выключен, глобален для процесса и читается при импорте. Хук, `/context` и
`/memories` usage не пишут. Включайте только после замера на своей базе;
формула, ограничения и откат —
[docs/retrieval.md](docs/retrieval.md#затухание-по-обращениям-этап-6),
[docs/api.md](docs/api.md#get-recall) и [docs/ops.md](docs/ops.md).

## Структура проекта

| Путь | Содержимое |
|---|---|
| `server/` | HTTP API, MCP-сервер, PostgreSQL-хранилище, MemFS, граф и LLM-модули |
| `docs/` | Архитектура, API, поиск, хранилище и руководства по эксплуатации |
| `sdk/python/`, `sdk/javascript/` | Python- и JavaScript-клиенты без внешних зависимостей |
| `scripts/` | CLI-помощники и мигратор SQLite → PostgreSQL |
| `clients/` | Минимальный recall-хук, shell-клиент и DSH-плагин автозаписи |
| `deploy/` | Примеры systemd, env-файла и PostgreSQL compose |
| `examples/` | Синтетические примеры работы с памятью |
| `tests/` | Тесты SQLite, SDK, API и интеграции с PostgreSQL |

## Документация

Начните с [архитектуры](docs/architecture.md) — компоненты и потоки данных,
[HTTP API](docs/api.md) — эндпоинты и формат ответов,
[поиска](docs/retrieval.md) — каналы и RRF, [хранилища](docs/storage.md) —
схема SQLite и миграции, а также
[PostgreSQL + pgvector](docs/postgres.md) — второй бэкенд, настройки поиска и
тенанты.

Остальные руководства: [граф и LLM-консолидация](docs/graph-llm.md),
[понимание кода](docs/code.md), [профиль и таймлайн](docs/profile-timeline.md),
[MemFS](docs/memfs.md), [команды](docs/teamwork.md) и
[платформа](docs/platform.md), а также [аккаунты и вход](docs/auth.md) —
локальные аккаунты, сессии и OIDC/Authentik, и [задачи и сессии](docs/work.md)
для этапа 4. Политики извлечения и категории описаны в
[docs/policies.md](docs/policies.md). В повседневной работе пригодятся
[как писать в память](docs/writing.md),
[наполнение и интеграция клиента](docs/ingestion.md),
[эксплуатация](docs/ops.md) и [обновление](docs/update.md).

Справочник SDK, примеры и правила проекта — в
[`sdk/README.md`](sdk/README.md), [`examples/README.md`](examples/README.md),
[`CONTRIBUTING.md`](CONTRIBUTING.md),
[`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md), [`SECURITY.md`](SECURITY.md),
[`CHANGELOG.md`](CHANGELOG.md) и [`RELEASE_NOTES.md`](RELEASE_NOTES.md).

## Разработка

```bash
pip install -r requirements.txt
pytest -q
node sdk/javascript/test.mjs
```

`pytest -q` гоняет SQLite; `tests/test_postgres_backend.py` пропускается без
`ANAMNESIS_BACKEND=postgres` и `ANAMNESIS_TEST_PG_DSN`. Workflow
[`.github/workflows/ci.yml`](.github/workflows/ci.yml) определяет два job'а:
`test` (проверка компиляции, SQLite pytest, тесты JavaScript SDK) и `postgres`
(пять PostgreSQL-модулей на одноразовой базе `pgvector/pgvector:pg16`).
Локальному аналогу job'а `postgres` нужна **свежая одноразовая** база, в имени
которой есть `test`:

```bash
export ANAMNESIS_BACKEND=postgres
export ANAMNESIS_PG_DSN='postgresql://anamnesis:***@127.0.0.1:5433/anamnesis_test'
export ANAMNESIS_TEST_PG_DSN="$ANAMNESIS_PG_DSN"

pytest -q tests/test_postgres_backend.py tests/test_profile_timeline.py \
  tests/test_memfs.py tests/test_platform.py tests/test_teams.py
```

Никогда не запускайте мигратор и тесты против рабочей базы; пересоздавайте
тестовую базу перед каждым PostgreSQL-прогоном.

## Поддержать проект

Anamnesis развивается как открытый самохостируемый проект. Если он вам полезен,
поддержать разработку можно через **DonationAlerts**:

[![Поддержать проект — DonationAlerts](https://img.shields.io/badge/%D0%9F%D0%BE%D0%B4%D0%B4%D0%B5%D1%80%D0%B6%D0%B0%D1%82%D1%8C%20%D0%BF%D1%80%D0%BE%D0%B5%D0%BA%D1%82-DonationAlerts-FF5F5F?style=for-the-badge)](https://www.donationalerts.com/r/formaria)

### Донат в криптовалюте

Также поддержать проект можно в криптовалюте:

| Сеть | Активы | Адрес |
|---|---|---|
| Bitcoin mainnet | BTC | `bc1qu56n5uy5zkp7vehn7jhfvx75krq8857352w6dz` |
| Ethereum mainnet | ETH, ERC-20 | `0x29db02501FbED2FBc424E4145aD7935b98DEEd02` |
| Tron mainnet | TRX, TRC-20 | `TCygtA2c4v1fVbGaesFPX3LrAtYmyzLPBh` |

Отправляйте только указанный актив в соответствующей сети: переводы в другой
сети или несовместимые токены могут быть потеряны. Перед отправкой проверьте
адрес. Спасибо за поддержку.

## Лицензия

Anamnesis распространяется по лицензии **AGPL-3.0-or-later с дополнительными
условиями §7**. Полный текст, включая условия §7(b) и §7(c), находится в
[LICENSE](LICENSE).
