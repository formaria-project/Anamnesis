# Платформа: тенанты, токены и скоупы

Anamnesis поддерживает несколько независимых пространств памяти в одном
процессе. Это **физическая изоляция хранилищ**, а не фильтр по колонке
`tenant_id`: у каждого тенанта свои таблицы памяти, графа, LLM-очереди и кода.
Поверх тенантов работает командный режим: у каждого человека есть личный
профиль и личный store, а общая база команды — отдельный store с участниками и
ролями (подробно — [teamwork.md](teamwork.md)). Одиночный SQLite-режим при этом
не требует ни профилей, ни команд.

## Модель тенантов

| Тенант | SQLite | PostgreSQL |
|---|---|---|
| `default` | файл `ANAMNESIS_DB` | схема `public` |
| `acme` | `ANAMNESIS_TENANT_DIR/acme.db` (по умолчанию `<каталог ANAMNESIS_DB>/tenants`) | схема `tenant_acme` |
| store профиля `u_alice` / команды `t_acme` | `ANAMNESIS_TENANT_DIR/u_alice.db` / `t_acme.db` | схемы `tenant_u_alice` / `tenant_t_acme` |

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
- `ANAMNESIS_TENANT_DIR` задаёт каталог SQLite-файлов тенантов. В PostgreSQL
  имена схем строятся сервером как `tenant_<slug>`; `search_path` соединения
  для тенанта — `<схема>, public`, все таблицы создаются в его схеме.
- Control plane — таблицы `platform_tenant` и `platform_token`, а также
  `platform_profile`, `platform_team`, `platform_member`, `platform_account`,
  `platform_identity`, `platform_session`, `platform_auth_event`,
  `platform_auth_flow`, `platform_group_map` в **default** (`public` для
  PostgreSQL) хранилище. Аутентификация всегда читает их из default, даже если
  запрос пришёл с токеном другого тенанта. В тенантных хранилищах есть пустые
  копии этих таблиц ради единого `SCHEMA`, но они не используются для
  авторизации.
- Профили и команды — тоже control-plane таблицы `platform_profile`,
  `platform_team`, `platform_member` в default. Профиль `alice` получает
  store-тенант `u_alice`, команда `acme` — `t_acme` (обычные строки
  `platform_tenant` и отдельные физические хранилища). Токен профиля — обычный
  `ana_`-токен с `tenant=u_alice`; команда выбирается заголовком
  `X-Context-Team: acme` на один запрос. Права в команде — роль участника
  (`reader`/`editor`/`admin`) пересекается со скоупами токена. Полная модель,
  примеры и границы — [teamwork.md](teamwork.md).

Изоляция распространяется на память (`facts`, `fact_vec`, `fact_search`,
`fact_link`), граф (`graph_node`, `graph_edge`, конфликты, LLM-задачи и логи),
понимание кода (`code_*`), очередь `/ingest` и фоновые проходы. Каждый
HTTP-запрос получает `Identity.tenant`; `_conn()` открывает хранилище этого
тенанта. Фоновые воркеры (`queue`, `llm`, `maintenance`, `graph backfill`)
обходят все активные тенанты по очереди, выполняя шаг в контексте каждого.
Тесты дополнительно проверяют, что данные физически лежат в другом файле/
схеме, а не только не видны через API.

## Эмбеддинги и несколько store

`ANAMNESIS_EMBED_URL`, `ANAMNESIS_EMBED_MODEL` и `ANAMNESIS_EMBED_DIM` читаются
один раз при старте процесса и **общие для всех store**: default, именованных
тенантов и store профилей/команд (`u_*`, `t_*`) — как для SQLite-файлов, так и
для схем PostgreSQL. Один процесс не может считать один store моделью `bge-m3`,
а другой — другой моделью или размерностью: векторный поиск процесса рассчитан
на одно пространство.

Модель и размерность при этом записываются в таблицу `meta` **каждого store**
при его инициализации (`embed_model`, `embed_dim`). `/health` отдаёт модель из
env (`embed_model`, `embed_dim`) и поля `embed_model_stored`, `embed_dim_stored`,
`embed_mismatch`; эта сверка на старте идёт по default-store. `/doctor`
дополнительно показывает в необязательной проверке `embed_scope` модель,
записанную в store текущего запроса (например, с `X-Context-Team`): если store
инициализирован с другой моделью или размерностью, проверка вернёт `ok: false`
(`critical: false`, на `healthy` не влияет), но векторы такого store всё равно
несовместимы с текущим эмбеддером. После смены модели пересчитайте векторы в
контексте нужного store: `POST /reindex?force=true` с его токеном/заголовком
команды — `force` стирает `fact_vec` и обновляет `meta` именно этого store.

Если нужна **другая модель** (или другая размерность), запустите второй
экземпляр Anamnesis: отдельный процесс/контейнер со своими `ANAMNESIS_EMBED_*`,
своей БД (`ANAMNESIS_DB`; для PostgreSQL — отдельной базой) и, для SQLite, своим
`ANAMNESIS_TENANT_DIR`. Отдельный store в том же процессе или отдельная схема в
той же базе для этого не подходят.

Отдельный store для другой истории, но с той же моделью — это новый профиль,
команда или именованный тенант; он создаётся пустым:

```bash
# отдельный профиль family: личный store u_family и его токен
curl -s -X POST "$ANAMNESIS_URL/platform/profiles" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"family","name":"Family"}'
curl -s -X POST "$ANAMNESIS_URL/platform/tokens" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"profile":"family","name":"family-editor","role":"editor"}'
# команда: POST /platform/teams {"slug":"family"} -> общий store t_family
# именованный тенант: POST /platform/tenants {"slug":"family"} -> store family
```

Выпущенный `ana_...`-токен отдельный: профиль видит свой `u_family`, команда —
общий `t_family` только с заголовком `X-Context-Team: family` (нужно членство),
именованный тенант — свой store. Автоматического переноса/копирования данных
между store нет: новая история заполняется заново, а старую можно перенести
только экспортом/импортом через API или отдельной базой. Подробнее о командах —
[teamwork.md](teamwork.md).

## Аутентификация

### API-токены

Публичный API и остальные data/платформенные маршруты по-прежнему
аутентифицируются только API-токеном (заголовок `X-Context-Token` или
`Authorization: Bearer`):

1. **Legacy-токен** `ANAMNESIS_TOKEN` (env/файл секрета). Даёт роль `admin`,
   `is_root=true` и тенанта `default`. Пустой `TOKEN` без
   `ANAMNESIS_ALLOW_INSECURE=1` не даёт сервису стартовать (`_check_exposure`).
   Исключение этапа 3: при `ANAMNESIS_UI=1` пустой `TOKEN` допустим, если
   настроен локальный аккаунт или OIDC; при этом API остаётся token-only, и
   запрос без токена получает `401`. В тестовом режиме
   `ANAMNESIS_ALLOW_INSECURE=1` без `TOKEN` запрос без заголовка (и с
   произвольным не-`ana_` заголовком) получает legacy-root доступ к
   `default` — только для локальной отладки и тестов.
2. **Платформенные токены**, начинающиеся с `ana_`. Создаются через
   `POST /platform/tokens`, показываются открытым текстом **один раз**; в
   `platform_token` хранится только `sha256`, префикс, метаданные, срок и
   отзыв. Каждый запрос ищет хеш в control-plane default, проверяет
   `revoked_at`, `expires_at`, статус тенанта и вычисляет эффективные скоупы.
   Неизвестный/просроченный/отозванный `ana_`-токен всегда даёт `401`, даже в
   legacy-режиме с пустым `TOKEN`. Legacy-токен при наличии `ana_`-токена
   продолжает работать как root default.

Токен передаётся в `X-Context-Token` или `Authorization: Bearer`. Не передавайте
его в query string и логи. Cookie-сессия браузерной консоли к API не
принимается: `/remember`, `/recall`, `/platform/whoami` и т. д. с одной cookie
отвечают `401`.

### Аккаунты, сессии и OIDC-вход (этап 3)

Помимо токенов, этап 3 добавляет людей с учётными записями для JSON-API входа
`/ui/auth/*` (HTML/JS-страниц `/ui` в этом этапе ещё нет — они относятся к
этапу 5). Включение — `ANAMNESIS_UI=1`; при `0` любой путь `/ui*` отвечает
`404`. Локальный вход — по `username`+паролю (Argon2id, PHC-строка в
`platform_account.password_hash`), альтернативно — OIDC/Authentik
(Authorization Code + PKCE S256; данные берутся из userinfo, ID-token не
проверяется). Успешный вход создаёт серверную сессию (`platform_session`):
в БД только SHA-256 токена и CSRF, cookie `HttpOnly` с `SameSite=Lax`; при
`ANAMNESIS_AUTH_COOKIE_SECURE=1` (по умолчанию) — имена `__Host-…` и `Secure`.
Абсолютный TTL сессии — 43200 с, idle — 7200 с; лимит неудачных входов — 10 за
900 с на пару username+IP; мутации `/ui/auth/*` проверяют Origin/Referer и
CSRF. Подробно — [auth.md](auth.md).

Аккаунт (`platform_account`) сам по себе не является API-токеном: его личный
профиль получает store `u_<slug>`, как и у обычного профиля, а вход в консоль
даёт сессию владельца личного store. Связи:

- **Профиль** (`platform_profile`) — человек; аккаунт ссылается на него через
  `platform_account.profile_slug`. Аккаунт создаётся всегда с новым личным
  профилем (подключить его к уже существующему ручному профилю через API/CLI
  нельзя). OIDC-автосоздание (`ANAMNESIS_OIDC_AUTO_CREATE=1`, требует
  `ALLOWED_DOMAINS` и/или `ALLOWED_GROUPS`, при обоих — AND) создаёт аккаунт,
  профиль и store `u_<slug>`; аккаунт без пароля может входить только через
  OIDC. Повторная привязка идёт по `platform_identity(provider, subject)`;
  `LINK_EMAIL=1` разрешает привязку по подтверждённому e-mail.
- **Членство в команде** (`platform_member`) имеет `source`: `manual` — ручное
  назначение через API/CLI, `oidc` — синхронизировано с группой Authentik по
  `platform_group_map`. OIDC-синхронизация при входе меняет только
  `source='oidc'` и `root_source='oidc'`; ручные назначения и локальный root
  не перезаписываются. Из нескольких групп для команды берётся высшая роль
  (`reader`<`editor`<`admin`), устаревшие OIDC-членства удаляются, OIDC-root
  снимается при уходе из группы; ручные членства не трогаются. Правила
  группы (`provider`, `group_name`, `team_slug`, `role`, `grant_root`,
  `enabled`) управляются через `/platform/group-map*` только root-токеном.
- **Root-аккаунт** (`platform_account.is_root`, `root_source` =
  `local`/`oidc`/`''`) — свойство аккаунта: даёт сессии административный
  контекст (например, выбор любой активной команды через `X-Context-Team`) и
  участвует в guard'е последнего root. Он **не** заменяет root-токен для
  админ-API.
- **Защита последнего root**: админ-API не даёт отключить/разжаловать
  последний активный root-аккаунт (с активным профилем) — `409`; отдельно
  запрещено отключать профиль последнего активного root-аккаунта
  (`PATCH /platform/profiles/{slug}` → `409`). CLI обходит guard только
  явным `--force`.

**Границы.** Браузерная сессия не даёт доступа к публичному API, а API-токены
(включая legacy) не дают доступа к `/ui`. Административный API аутентификации
(`/platform/accounts*`, `/platform/auth/events`, `/platform/group-map*`)
принимает **только root-токен** — legacy `ANAMNESIS_TOKEN` с `is_root=true`:
сессия получает `401`, обычный платформенный `ana_`-токен (даже с ролью
`admin`) — `403 root token required`. Это не то же самое, что
`platform_account.is_root`. Все события входа и админ-действий пишутся в
`platform_auth_event` (вид, актор, `subject`, `detail`, `ip_hash` — только
SHA-256 IP; без паролей, токенов и секретов); просмотр — только root-токеном
через `GET /platform/auth/events`. Полное руководство по env, cookie, CSRF,
OIDC/Authentik, кодам ошибок, админ-API и CLI `scripts/auth_admin.py` —
[auth.md](auth.md).

### Профили и команды

- **Профиль** (`platform_profile`) — человек. Его токены привязаны к личному
  store `u_<profile>`; без `X-Context-Team` все data-запросы идут туда. Другой
  профиль, даже в той же команде, личный store не видит.
- **Команда** (`platform_team`) — общий store `t_<team>`. Заголовок
  `X-Context-Team: <team>` (алиас `X-Anamnesis-Team`) выбирает его на время
  запроса. Без заголовка запрос остаётся в личном store; с заголовком — в
  общем. Автоматического слияния выдачи двух store нет.
- Членство в команде и роль хранятся в `platform_member`. `reader` только
  читает, `editor` читает и пишет, `admin` дополнительно управляет
  участниками своей команды. Эффективные скоупы — пересечение скоупов токена
  и роли в команде. Root (legacy default admin) может открыть любую активную
  команду без membership; обычный admin-токен без профиля/членства — нет.
- Создавать команды/профили и менять их статус может только root; root также
  выпускает токены по `profile`. Team-admin может добавлять/менять/удалять
  участников своей команды. Отключение команды блокирует её общий store, но
  не личный store человека; отключение профиля блокирует его токены и сессии.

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
- `/work/*` этапа 4: `GET` — `read`, изменяющие `POST`/`PATCH`/`DELETE` —
  `write`; в команде действует то же пересечение с ролью участника.
  Дополнительно владелец записи (`created_by`) или `admin` нужен для смены
  статуса/архивации проекта и архивации/восстановления задачи, а `force` в
  `claim`/`release` — только `admin`. `work_*` хранятся в каждом store
  (личном/командном/тенанте/`default`) и изолированы так же, как факты; см.
  [work.md](work.md).
- В выбранной команде (`X-Context-Team`) к этому добавляется роль участника:
  `reader` — только `read`; `editor` — `read`, `write`; `admin` — `read`,
  `write`, `admin`. Если токен уже сужен, остаётся пересечение. Для управления
  участниками нужны и `admin`-скоуп токена, и роль `admin` в команде (либо
  root).
- **`admin`-скоуп тенанта не равен root.** Управление реестром тенантов
  (`POST/PATCH /platform/tenants`, список всех тенантов, выпуск/просмотр/отзыв
  токенов другого тенанта) — только `is_root` (legacy default admin). Админ
  тенанта может выпускать/смотреть/отзывать только токены своего тенанта.

`GET /platform/whoami` возвращает прежние поля `{tenant, role, scopes, is_root,
legacy, token_id, auth}` и дополнительные `{profile, team, space, store,
token_role, teams}`. Работает с любым действующим токеном. `tenant` — всегда
личный тенант токена; `store` — фактический store запроса (`u_*`, `t_*` или
`default`); `role` — эффективная роль (в команде — роль участника);
`token_role` — исходная роль токена. Ответ на неверный токен — `401`, на
нехватку скоупа/root/membership — `403`, на неизвестную команду в заголовке —
`404`.

## API платформы

| Метод и путь | Кто | Назначение |
|---|---|---|
| `GET /platform/whoami` | любой действующий токен | Кто я и в каком тенанте |
| `GET /platform/tenants` | root | Список тенантов |
| `POST /platform/tenants` `{slug,name?}` | root | Создать тенант и его хранилище (`200`); дубликат — `409` |
| `PATCH /platform/tenants/{slug}` `{name?,status?}` | root | Переименовать / `active|disabled` |
| `POST /platform/tokens` `{tenant?,profile?,name?,role?,scopes?,expires_at?}` | root или admin тенанта | Выпустить токен; `tenant` по умолчанию — свой; `profile` (вместо `tenant`) выбирает личный store профиля. Сырой `token` только в этом ответе |
| `GET /platform/tokens?tenant=&include_revoked=false` | root или admin тенанта | Метаданные токенов без `token`/`token_hash`. Root без `tenant` видит все, админ тенанта — только свой |
| `DELETE /platform/tokens/{id}` | root или admin тенанта | Мягкий отзыв (`revoked_at`), идемпотентно |
| `POST /platform/teams` `{slug,name?}` | root | Создать команду и общий store `t_<slug>`; `409` на дубликат |
| `GET /platform/teams` | root; профиль с admin-скоупом | Список команд: root — все, профиль — свои (с `role`) |
| `GET /platform/teams/{slug}` | root или team-admin | Метаданные команды |
| `PATCH /platform/teams/{slug}` `{name?,status?}` | root | Переименовать / `active|disabled`; store синхронизируется |
| `POST /platform/profiles` `{slug,name?,team?,role?}` | root | Создать профиль и личный store `u_<slug>`; опционально сразу добавить в команду |
| `GET /platform/profiles` | root | Список профилей |
| `PATCH /platform/profiles/{slug}` `{name?,status?}` | root | Переименовать / `active|disabled`; store синхронизируется |
| `GET /platform/teams/{team}/members` | root или team-admin | Участники команды |
| `POST /platform/teams/{team}/members` `{profile,role}` | root или team-admin | Добавить существующий профиль в команду |
| `PATCH /platform/teams/{team}/members/{profile}` `{role}` | root или team-admin | Сменить роль участника |
| `DELETE /platform/teams/{team}/members/{profile}` | root или team-admin | Удалить из команды; профиль и его данные остаются |
| `GET/POST /platform/accounts`, `GET/PATCH /platform/accounts/{id}`, `POST …/password` | только root-токен | Аккаунты, сброс пароля; только legacy `ANAMNESIS_TOKEN` (не сессия и не `ana_`-токен) — [auth.md](auth.md) |
| `GET/POST/DELETE /platform/accounts/{id}/identities…`, `GET/DELETE /platform/accounts/{id}/sessions…` | только root-токен | OIDC-identity и сессии аккаунта |
| `GET /platform/auth/events` | только root-токен | Аудит входов и административных действий |
| `GET/POST /platform/group-map`, `PATCH/DELETE /platform/group-map/{id}` | только root-токен | Правила групп Authentik → команды/root |
| `GET /platform/policy?scope=&id=` | root или admin области | Собственная политика области (без наследования); `exists:false`, если её нет |
| `PUT /platform/policy` `{policy,scope?,id?,expected_version?}` | root или admin области | Опубликовать новую неизменяемую версию; конфликт версии — `409` |
| `GET /platform/policy/versions?scope=&id=&limit=` | root или admin области | История версий, новые сначала |
| `GET /policy/extraction` | любой токен со scope `read` | Эффективная политика текущего store (профиль → команда для team-store) |

Маршруты `/platform/accounts*`, `/platform/auth/events` и
`/platform/group-map*` — root-only и **не принимают браузерную сессию**: без
токена (в том числе с cookie сессии) — `401`, обычный `ana_`-токен (даже с
ролью `admin`) — `403 root token required`, legacy `ANAMNESIS_TOKEN`
(`is_root=true`) — доступ. `platform_account.is_root` — свойство аккаунта, а
не токен; root-аккаунт не даёт доступа к этому API через сессию. Полные
контракты, коды и ограничения — [auth.md](auth.md) и [api.md](api.md).

Политики извлечения (`/platform/policy*`, `/policy/extraction`) — этап 7.
`PUT` создаёт новую версию, старые версии остаются в истории; `expected_version`
даёт оптимистичную блокировку (`409` при расхождении). `admin` тенанта управляет
только своим тенантом; участник команды с ролью `admin` в команде и scope
`admin` — политикой этой команды; профиль — только своей политикой. Root может
управлять любой областью. Политика тенанта не наследуется командами и
профилями, а профильная политика переопределяет командную целиком; отключённая
политика не откатывается к родительской. Эффективную политику можно прочитать
read-токеном только для своего store. Формат, лимиты, примеры и модель угроз —
в [policies.md](policies.md).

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
`update_tenant()`, `create_token()`, `list_tokens()`, `revoke_token()`, а также
методы команд/профилей `list_teams()`, `create_team()`, `get_team()`,
`update_team()`, `list_profiles()`, `create_profile()`, `update_profile()`,
`list_team_members()`, `add_team_member()`, `update_team_member()`,
`remove_team_member()`, а также `get_extraction_policy()`,
`get_platform_policy()`, `list_platform_policy_versions()` и
`put_platform_policy()`; в JavaScript — `camelCase`-аналоги и
snake_case-алиасы.
Конструктор клиента принимает `team`; MCP/hook/CLI читают `ANAMNESIS_TEAM`. См.
[`sdk/README.md`](../sdk/README.md) и [teamwork.md](teamwork.md).

## Совместимость и границы

- Старые клиенты и БД продолжают работать без миграции: `default` — это
  прежний `ANAMNESIS_DB`/`public`, legacy-токен сохранён. Новые таблицы
  добавляются `CREATE TABLE IF NOT EXISTS` (SQLite `_migrate`, PostgreSQL
  `_PG_TABLES`/`_PG_INDEXES`). Этап 3 добавляет таблицы аккаунтов/сессий/
  аудита/групп и колонку `platform_member.source` (SQLite миграция
  идемпотентна, PostgreSQL схема v4); см. [storage.md](storage.md) и
  [postgres.md](postgres.md).
- Этап 4 добавляет в каждый store 7 таблиц `work_*` и 20 индексов (SQLite —
  из `SCHEMA` при старте, PostgreSQL — схема v5, аддитивная и идемпотентная).
  Это данные store, а не control plane: задачи/сессии/события одного
  профиля/команды не видны другим, id независимы. `platform_*` и авторство
  `created_by` связаны только логически; FK между ними нет. См.
  [storage.md](storage.md), [postgres.md](postgres.md) и [work.md](work.md).
- Этап 6 добавляет в `facts` каждого store поля `use_count`/`last_used_at`
  (SQLite — аддитивная миграция при старте, PostgreSQL — схема v6 для
  `public` и всех `tenant_*`, включая `tenant_u_*`/`tenant_t_*`). Это данные
  store: usage одного профиля/команды не виден другим. Флаг
  `ANAMNESIS_DECAY` — наоборот, **глобальный на процесс**, не на тенант,
  профиль или store; он читается при импорте и переключает только множитель
  скора и пул кандидатов. По умолчанию выключен; подробности —
  [retrieval.md](retrieval.md#затухание-по-обращениям-этап-6) и
  [ops.md](ops.md).
- Этап 7 добавляет control-plane таблицу `platform_policy` с неизменяемыми
  версиями политик и в `facts` каждого store поля `category`, `policy_version`,
  `policy_ref` (SQLite — аддитивная миграция при старте, PostgreSQL — схема v7
  для `public` и всех `tenant_*`). Политика применяется к извлечению
  (`session_ingest`, LLM intake, Dream), но не к ручной записи и не является
  ACL; категория — отдельная ось рядом с `topic`/`kind`. Подробности —
  [policies.md](policies.md), [storage.md](storage.md) и [postgres.md](postgres.md).
- **Нет переноса существующих данных в нового тенанта** автоматически. Чтобы
  завести отдельного тенанта для старой инсталляции, сделайте новый экземпляр
  с его БД/схемой default либо перенесите данные отдельным скриптом. Создание
  тенанта с уже существующим файлом/схемой не перезаписывает их, но и не
  импортирует.
- Роли есть и у токена, и у участника команды (профиля). Этап 3 добавил
  локальные аккаунты (Argon2id), серверные сессии с CSRF, OIDC/Authentik,
  аудит входов и административный API/CLI аккаунтов; самостоятельной
  регистрации нет (кроме OIDC-автосоздания с доменами/группами), а HTML/JS
  страниц `/ui` пока нет — только JSON-API входа `/ui/auth/*`. Прав на
  отдельный факт и квот по-прежнему нет. Root-токен API один — env
  `ANAMNESIS_TOKEN`; root-аккаунтов платформы может быть несколько (они
  защищены guard'ом последнего, см. выше), но админ-API аутентификации
  принимает только root-токен, не сессию и не `ana_`-токен. Root может
  выпустить токен любого профиля; это модель административного доверия, а не
  «секрет от администратора».
- Изоляция — логическая на уровне БД и файловая для SQLite. Все тенанты
  обслуживает один процесс и один пул подключений к PostgreSQL; вредоносный
  SQL-инъекцией пользователь мог бы выйти за схему, поэтому запросы
  параметризованы, а имена схем конструируются из проверенного slug.
- Один экземпляр Anamnesis = один узел. Горизонтального шардирования,
  репликации и квот на тенанта нет; следите за диском/бэкапами.
- PostgreSQL: для тенантов создаются отдельные схемы, но расширение `vector`
  и общие функции создаются в БД как обычно. Бэкап `pg_dump` включает все
  схемы; при восстановлении проверьте список `tenant_*`.
- SQLite-бэкап должен включать не только `ANAMNESIS_DB`, но и
  `ANAMNESIS_TENANT_DIR/*.db` (включая `u_*.db`/`t_*.db`; или использовать
  онлайн-бэкап через API/`VACUUM INTO` для каждого файла). PostgreSQL:
  `pg_dump` всей базы включает схемы `tenant_*`, в том числе store-схемы
  `tenant_u_*`/`tenant_t_*`. В `docs/ops.md` приведён чек-лист.

Проверка: `pytest tests/test_platform.py tests/test_teams.py` (SQLite и
физическая изоляция; `test_teams.py` также в PostgreSQL job CI),
`tests/test_code_api.py::test_code_namespace_is_tenant_isolated`,
`tests/test_postgres_backend.py::test_code_understanding_and_tenant_schema_on_postgres`
(одноразовая БД PostgreSQL). Этап 3 проверяется в `tests/test_auth.py`
(локальные аккаунты, сессии, админ-API, CLI), `tests/test_auth_oidc.py`
(OIDC-клиент) и `tests/test_auth_oidc_flow.py` (сквозной OIDC и группы).
Этап 4 проверяется в `tests/test_work.py` (13 тестов: проекты, задачи,
зависимости, claim/TTL, журнал, сессии, факты, изоляция store и роли,
SQLite-миграция), `tests/test_postgres_backend.py::test_pg_schema_v5_work_tables_indexes_and_migration`
(одноразовая БД PostgreSQL), а также в тестах MCP и SDK
(`tests/test_mcp_new_tools.py`, `tests/test_sdk.py`, `sdk/javascript/test.mjs`).
Этап 7 проверяется в `tests/test_extraction_policy.py`,
`tests/test_policy_apply.py`,
`tests/test_postgres_backend.py::test_pg_schema_v7_policy_columns_and_migration`,
а методы SDK — в `tests/test_sdk.py` и `sdk/javascript/test.mjs`.
