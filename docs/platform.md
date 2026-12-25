# Платформа: тенанты, токены и скоупы

Anamnesis поддерживает несколько независимых пространств памяти в одном
процессе. Это **физическая изоляция хранилищ**, а не фильтр по колонке
`tenant_id`: у каждого тенанта свои таблицы памяти, графа, LLM-очереди и кода.

## Модель тенантов

| Тенант | SQLite | PostgreSQL |
|---|---|---|
| `default` | файл `CONTEXTD_DB` (как раньше) | схема `public` |
| `acme` | `CONTEXTD_TENANT_DIR/acme.db` (по умолчанию `tenants/` рядом с БД) | схема `tenant_acme` |

Правила:

- **Default существует всегда** и создаётся при инициализации; это хранилище
  всех прежних данных. Его нельзя отключить.
- Именованный тенант создаётся через `POST /platform/tenants`; хранилище
  инициализируется лениво/сразу при создании (полный набор таблиц, индексов,
  векторной таблицы, триггеров FTS). Новый тенант **пустой** — данные между
  тенантами не копируются и не переносятся автоматически.
- Имя (slug) — `[a-z][a-z0-9_]{1,31}`; `platform_tenant` хранит slug, имя,
  статус `active|disabled`, даты. Удаления тенанта нет: его можно выключить
  (`PATCH ... {"status":"disabled"}`) и включить обратно. Данные при отключении
  сохраняются, токены перестают работать (`401`).
- `CONTEXTD_TENANT_DIR` задаёт каталог SQLite-файлов тенантов. В PostgreSQL
  имена схем строятся сервером как `tenant_<slug>`; `search_path` соединения
  для тенанта — `<схема>, public`, все таблицы создаются в его схеме.
- Control plane — таблицы `platform_tenant` и `platform_token` в **default**
  (`public` для PostgreSQL) хранилище. Аутентификация всегда читает их из
  default, даже если запрос пришёл с токеном другого тенанта. В тенантных
  хранилищах есть пустые копии этих таблиц ради единого `SCHEMA`, но они не
  используются для авторизации.

Изоляция распространяется на память (`facts`, `fact_vec`, `fact_search`,
`fact_link`), граф (`graph_node`, `graph_edge`, конфликты, LLM-задачи и логи),
понимание кода (`code_*`), очередь `/ingest` и фоновые проходы. Каждый
HTTP-запрос получает `Identity.tenant`; `_conn()` открывает хранилище этого
тенанта. Фоновые воркеры (`queue`, `llm`, `maintenance`, `graph backfill`)
обходят все активные тенанты по очереди, выполняя шаг в контексте каждого.
Тесты дополнительно проверяют, что данные физически лежат в другом файле/
схеме, а не только не видны через API.

## Аутентификация

Два способа:

1. **Legacy-токен** `CONTEXTD_TOKEN` (env/файл секрета). Как и раньше, даёт
   роль `admin`, `is_root=true` и тенанта `default`. Пустой `TOKEN` — это
   исторический тестовый/локальный режим: доступ без заголовка (и с
   произвольным не-`ana_` заголовком) считается root-доступом default.
   Внешний bind с пустым токеном запрещён проверкой `_check_exposure`.
2. **Платформенные токены**, начинающиеся с `ana_`. Создаются через
   `POST /platform/tokens`, показываются открытым текстом **один раз**; в
   `platform_token` хранится только `sha256`, префикс, метаданные, срок и
   отзыв. Каждый запрос ищет хеш в control-plane default, проверяет
   `revoked_at`, `expires_at`, статус тенанта и вычисляет эффективные скоупы.
   Неизвестный/просроченный/отозванный `ana_`-токен всегда даёт `401`, даже в
   legacy-режиме с пустым `TOKEN`. Legacy-токен при наличии `ana_`-токена
   продолжает работать как root default.

Токен передаётся в `X-Context-Token` (или `X-Api-Key`/`Authorization: Bearer`,
как и раньше). Не передавайте его в query string и логи.

### Роли и скоупы

| Роль | Скоупы по умолчанию |
|---|---|
| `reader` | `read` |
| `editor` | `read`, `write` |
| `admin` | `read`, `write`, `admin` |

`scopes` можно сузить при выпуске токена (например, `editor` + `["read"]`), но
нельзя выдать скоуп выше роли: `reader` + `admin` → `400`. Пустой `scopes` =
роль по умолчанию. Проверка:

- `GET`-чтение — `read`; `/recall_hook` (POST) — `read`.
- `POST`, `PATCH`, `DELETE` изменяющие операции — `write` (`/remember`,
  `/forget`, `/pin`, `/code/index`, `DELETE /code/repo`, индексация графа,
  постановка в очередь `/ingest` и т.п.).
- Административные операции — `admin`: `/reindex`, `/dedupe`, `/doctor`,
  `/maintenance/run`, `/source/forget`, `/llm/consolidate`, `/llm/dream`,
  `/memfs/import`, все `/platform/*` кроме `whoami`.
- **`admin`-скоуп тенанта не равен root.** Управление реестром тенантов
  (`POST/PATCH /platform/tenants`, список всех тенантов, выпуск/просмотр/отзыв
  токенов другого тенанта) — только `is_root` (legacy default admin). Админ
  тенанта может выпускать/смотреть/отзывать только токены своего тенанта.

`GET /platform/whoami` возвращает `{tenant, role, scopes, is_root, legacy,
token_id, auth}` и работает с любым действующим токеном. Ответ на неверный
токен — `401`, на нехватку скоупа/root — `403`.

## API платформы

| Метод и путь | Кто | Назначение |
|---|---|---|
| `GET /platform/whoami` | любой действующий токен | Кто я и в каком тенанте |
| `GET /platform/tenants` | root | Список тенантов |
| `POST /platform/tenants` `{slug,name?}` | root | Создать тенант и его хранилище (`200`); дубликат — `409` |
| `PATCH /platform/tenants/{slug}` `{name?,status?}` | root | Переименовать / `active|disabled` |
| `POST /platform/tokens` `{tenant?,name?,role?,scopes?,expires_at?}` | root или admin тенанта | Выпустить токен; `tenant` по умолчанию — свой. Сырой `token` только в этом ответе |
| `GET /platform/tokens?tenant=&include_revoked=false` | root или admin тенанта | Метаданные токенов без `token`/`token_hash`. Root без `tenant` видит все, админ тенанта — только свой |
| `DELETE /platform/tokens/{id}` | root или admin тенанта | Мягкий отзыв (`revoked_at`), идемпотентно |

Пример:

```bash
# root (legacy) создаёт тенант и получает токен редактора
curl -s -X POST "$ANAMNESIS_URL/platform/tenants" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"acme","name":"Acme"}'

curl -s -X POST "$ANAMNESIS_URL/platform/tokens" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"tenant":"acme","name":"ci-editor","role":"editor"}'
# => {"ok":true,"id":1,"token":"ana_...", ...}; сохраните token один раз

TOKEN=ana_...   # дальше все вызовы — с ним
curl -s "$ANAMNESIS_URL/platform/whoami" -H "X-Context-Token: $TOKEN"
```

`expires_at` — ISO-8601; прошлое время отклоняется (`400`), наивное время
трактуется как UTC. `last_used_at` обновляется не чаще раза в минуту. Отзыв
токена действует со следующего запроса; отключение тенанта блокирует все его
токены, не удаляя их.

Python SDK предоставляет методы `whoami()`, `list_tenants()`, `create_tenant()`,
`update_tenant()`, `create_token()`, `list_tokens()`, `revoke_token()`;
в JavaScript — `whoami()`, `listTenants()`, `createTenant()`, `updateTenant()`,
`createToken()`, `listTokens()`, `revokeToken()`. См.
[`sdk/README.md`](../sdk/README.md).

## Совместимость и границы

- Старые клиенты и БД продолжают работать без миграции: `default` — это
  прежний `CONTEXTD_DB`/`public`, legacy-токен сохранён. Новые таблицы
  добавляются `CREATE TABLE IF NOT EXISTS` (SQLite `_migrate`, PostgreSQL
  `_PG_TABLES`/`_PG_INDEXES`).
- **Нет переноса существующих данных в нового тенанта** автоматически. Чтобы
  завести отдельного тенанта для старой инсталляции, сделайте новый экземпляр
  с его БД/схемой default либо перенесите данные отдельным скриптом. Создание
  тенанта с уже существующим файлом/схемой не перезаписывает их, но и не
  импортирует.
- Роли — на уровне токена, а не пользователя: отдельного реестра людей, SSO,
  OAuth, аудита входов и ротации из UI нет. Root-токен один (env), для
  нескольких root-администраторов используйте разные legacy-инстансы или
  платформенные токены default с ролью admin (они не `is_root`).
- Изоляция — логическая на уровне БД и файловая для SQLite. Все тенанты
  обслуживает один процесс и один пул подключений к PostgreSQL; вредоносный
  SQL-инъекцией пользователь мог бы выйти за схему, поэтому запросы
  параметризованы, а имена схем конструируются из проверенного slug.
- Один экземпляр Anamnesis = один узел. Горизонтального шардирования,
  репликации и квот на тенанта нет; следите за диском/бэкапами.
- PostgreSQL: для тенантов создаются отдельные схемы, но расширение `vector`
  и общие функции создаются в БД как обычно. Бэкап `pg_dump` включает все
  схемы; при восстановлении проверьте список `tenant_*`.
- SQLite-бэкап теперь должен включать не только `CONTEXTD_DB`, но и
  `CONTEXTD_TENANT_DIR/*.db` (или использовать онлайн-бэкап через API/`VACUUM
  INTO` для каждого файла). В `docs/ops.md` приведён чек-лист.

Проверка: `pytest tests/test_platform.py` (SQLite и физическая изоляция),
`tests/test_code_api.py::test_code_namespace_is_tenant_isolated`,
`tests/test_postgres_backend.py::test_code_understanding_and_tenant_schema_on_postgres`
(одноразовая БД PostgreSQL).
