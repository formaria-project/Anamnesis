# Командный режим: профили людей и общие пространства

Anamnesis работает в двух режимах, и они используют один и тот же код:

- **Одиночный (автономный) режим** — `ANAMNESIS_BACKEND=sqlite`, один владелец,
  один legacy-токен `ANAMNESIS_TOKEN`, данные в `ANAMNESIS_DB`. PostgreSQL не
  нужен; это прежнее поведение, оно не изменилось. Команды и профили можно не
  создавать.
- **Командный режим** — один сервис Anamnesis, root-владелец, отдельные
  **профили людей** с личными хранилищами и **команды** с общими хранилищами.
  Рекомендуется PostgreSQL + pgvector, но и SQLite-режим поддерживает команды
  (у каждой команды/профиля будет свой файл `<TENANT_DIR>/<store>.db`).

Главный принцип: **у каждого человека свой физический store, а общая база —
отдельный store команды**. Это не фильтр по полю `owner` в общей таблице:
личные и командные факты, граф, профиль/таймлайн, MemFS и код лежат в разных
SQLite-файлах или схемах PostgreSQL.

## Модель

| Сущность | Где хранится | Store / tenant | Кто видит |
|---|---|---|---|
| Профиль человека `alice` | `platform_profile` (control-plane) | `u_alice` | только запросы с личным токеном Alice (или root, выпустивший такой токен) |
| Аккаунт человека `alice` (этап 3) | `platform_account` (control-plane) | личный store `u_<profile>` | вход в `/ui/auth/*` по паролю/OIDC и сессия; API-токен не заменяет |
| Команда `acme` | `platform_team` (control-plane) | `t_acme` | участники `acme` согласно роли; root |
| Участники команды | `platform_member` (control-plane) | — | задают роль `reader`/`editor`/`admin` и `source` (`manual` или `oidc`) |
| Задачи, сессии и журнал (этап 4) | `work_*` в выбранном store (SQLite/PG) | `u_<profile>` или `t_<team>` | участники с доступом к store: `reader` читает, `editor` пишет |
| Обычный именованный тенант `acme` | `platform_tenant` | `acme` | токены тенанта |

Создание команды/профиля автоматически создаёт соответствующий store-тенант
в `platform_tenant` (`t_<team>` или `u_<profile>`) и пустое физическое
хранилище. Поэтому `GET /platform/tenants` root'ом показывает и служебные
store-тенанты `t_*`/`u_*`; не переименовывайте их вручную. Пользовательские
данные между профилями и командами не копируются.

Для человека выпускается обычный платформенный токен `ana_`, но с
`profile: "<slug>"` (или с `tenant: "u_<slug>"`). Все data-запросы с этим
токеном без специального заголовка идут в **личный store** `u_<profile>`.
Профиль и токен — разные вещи: у одного профиля может быть несколько токенов
(ноутбук, CI), их можно отзывать по отдельности. Профиль без токена для API
недоступен. С этапа 3 у человека может быть аккаунт `platform_account`,
связанный с профилем (`profile_slug`): локальный пароль (Argon2id) и/или
OIDC-identity дают вход в JSON-API консоли `/ui/auth/*` и браузерную сессию,
но **не** заменяют API-токен: cookie-сессия не даёт доступа к публичному API,
а токен — к `/ui`. Аккаунт создаётся всегда с новым личным профилем;
привязать аккаунт к уже существующему «ручному» профилю через API/CLI нельзя.

Команда выбирается **на один запрос** заголовком:

```
X-Context-Team: acme
```

(принимается также алиас `X-Anamnesis-Team`). С заголовком data-соединение
идёт в общий store `t_acme`; личность, токен и его личный `tenant` при этом не
меняются. Без заголовка — личный store. Запросы с заголовком и без него можно
чередовать: `/remember` без заголовка — личная заметка, `/remember` с
`X-Context-Team: acme` — общий факт команды. Автоматического объединения
личного и общего поиска нет: `/recall` читает ровно один выбранный store.

## Роли и ограничения

Роль участника команды задаётся в `platform_member`:

| Роль в команде | Что можно в общем store |
|---|---|
| `reader` | читать (`/recall`, `/memories`, `/context`, `/profile`, `/timeline`, `/stats`, …) |
| `editor` | читать и писать факты/граф/профиль/MemFS/код |
| `admin` | всё, что `editor`, плюс управление участниками своей команды |

Ограничения накладываются на **токен и на membership**:

- роль токена (`reader`/`editor`/`admin`) и его `scopes` ограничивают запрос;
- роль в команде дополнительно ограничивает тот же запрос;
- эффективные `scopes` = пересечение скоупов токена и роли участника.
  Например, `editor`-токен с членством `reader` в команде сможет только
  читать; `admin`-токен с членством `reader` — тоже только читать.

Root (`is_root=true`, legacy `ANAMNESIS_TOKEN`) может открыть любую активную
команду через `X-Context-Team` без membership — это административный доступ.
Обычный платформенный admin-токен (в том числе default) root'ом не является и
без профиля/членства в команду не попадёт (`403`). Создание команд и профилей,
смена статуса команды/профиля — только root. Team-admin (`admin` и в токене, и в
участниках команды) может смотреть и менять участников своей команды.

Членство в `platform_member` имеет `source`: `manual` — создано или изменено
через API/CLI, `oidc` — синхронизировано с группой Authentik при OIDC-входе.
Любой `PATCH .../members/{profile}` с ролью переводит членство в
`source='manual'`. Ручные членства OIDC-синхронизация не меняет и не удаляет
(подробнее — раздел «OIDC-вход и синхронизация членств»). Root-аккаунт
(`platform_account.is_root`, `root_source='local'|'oidc'`) — свойство аккаунта
для консоли/OIDC-групп, а не API-токен: админ-API аутентификации
(`/platform/accounts*`, `/platform/auth/events`, `/platform/group-map*`)
принимает только root-токен, не сессию и не обычный `ana_`-токен.

Ограничения действуют на **уровень команды**: все её участники видят общий
store. Если нужна отдельная аудитория (например, только руководители или
конкретный проект), заведите отдельную команду с другим составом участников.
Гранулярного ACL на отдельный факт/запись внутри одного общего store нет.

`agent_id`, `episode_id` и `metadata` — это логическая разметка и фильтры
внутри одного store, а не ACL и не отдельные store. Они не ослабляют
изоляцию tenant/profile/team: запрос всё равно идёт только в выбранный
токеном store, а область лишь сужает выборку внутри него. Все, у кого есть
доступ к store, без фильтра видят все его записи, включая записи других
агентов; для разных аудиторий заводите разные команды/профили. Роли:
`GET /memories` требует `read` (роли `reader` достаточно), а
`DELETE /forget` и `POST /expire` — `write` (токен/членство `reader` получит
`403`). Scoped-селекторы `agent_id`/`episode_id` у `/forget` и `/expire`
действуют только внутри выбранного store и не могут достать записи другого
тенанта, профиля или команды.

## Задачи и сессии (этап 4)

Трекер задач живёт в **том же выбранном store**, что и память: по умолчанию —
личный `u_<profile>`, с `X-Context-Team: <team>` — общий `t_<team>`. Задачи,
проекты, сессии, события и связи с фактами одного store не видны из другого;
id в разных store независимы. Создание команды/профиля/тенанта даёт пустой
набор `work_*`: старые задачи в новый store не копируются. Полный контракт —
[work.md](work.md); хранение — [storage.md](storage.md),
PostgreSQL-миграция — [postgres.md](postgres.md).

Права в команде для `/work/*` те же пересечения, что и для остальных данных:

| Роль в команде | Что можно с задачами в общем store |
|---|---|
| `reader` | читать проекты, задачи, события, сессии и связи (нужен ещё scope `read` токена) |
| `editor` | всё, что `reader`, плюс создавать/редактировать проекты, задачи, зависимости, события, сессии и связи, брать и освобождать claim (scope `write`) |
| `admin` | всё, что `editor`, плюс `force` в claim/release, архивация/восстановление любой задачи и смена статуса любого проекта команды |

Владелец проекта/задачи — **создатель записи** (`created_by`, это `actor.id`:
`token:<id>` для платформенного токена, `legacy-token` для legacy-токена,
`account:<id>` для будущего UI). Владелец может менять статус проекта и
архивировать/восстанавливать свою задачу; чужую — только `admin`. Поле
`owner_profile_slug` и `assignee_agent` — метки и фильтры, а не права; членство
в команде проверяется по токену, а не по этим полям. Другой токен того же
человека (`token:6` против `token:5`) владельцем не считается.

`POST .../claim` с `force=true` при активном чужом claim и `POST .../release` с
`force=true` — только эффективный `admin` (пересечение скоупов токена и роли
участника); обычный `editor` получит `403`. Без `force` чужой активный claim
даёт `409`, истёкший — можно перехватить. `X-Context-Team` выбирает store и
для `/work/*`; неизвестная команда — `404`, отсутствие membership/отключённая
команда — `403`, как и для данных памяти. Внутри store гранулярного ACL на
отдельную задачу нет: любой участник с `read` видит все задачи и журнал.

## OIDC-вход и синхронизация членств (этап 3)

Команды и профили можно связать с OIDC/Authentik. Вход в консоль — только
JSON-API `/ui/auth/*` (HTML/JS-страницы `/ui` — этап 5), включается
`ANAMNESIS_UI=1`; полный гид по входу — [auth.md](auth.md). Для командного
режима важны три вещи.

**Аккаунт и профиль.** Каждый аккаунт `platform_account` ссылается на личный
профиль `platform_profile.profile_slug` (и store `u_<slug>`). При первом
OIDC-входе с `ANAMNESIS_OIDC_AUTO_CREATE=1` (требует `ALLOWED_DOMAINS` и/или
`ALLOWED_GROUPS`; при обоих — AND и только по подтверждённому e-mail) аккаунт
создаётся автоматически с новым личным профилем; локального пароля у него
нет. При `ANAMNESIS_OIDC_LINK_EMAIL=1` identity привязывается к уже
существующему аккаунту с тем же подтверждённым e-mail. Identity уникальна по
`(provider, subject)` (`platform_identity`); provider по умолчанию —
`authentik`.

**Членства.** Правило `platform_group_map` сопоставляет группу IdP
(`provider` + `group_name`) с командой (`team_slug`), ролью
(`reader`/`editor`/`admin`) и/или `grant_root`; правила с `enabled=0`
игнорируются. При каждом успешном OIDC-входе `sync_groups`:

- добавляет отсутствующие членства с `source='oidc'`;
- обновляет роль только у членств с `source='oidc'`;
- выбирает высшую роль, если несколько групп указывают на одну команду
  (`reader` < `editor` < `admin`); членство создаётся/обновляется только у
  активной команды (правило для несуществующей или отключённой команды
  ничего не меняет);
- удаляет только устаревшие членства `source='oidc'` (которых больше нет в
  желаемом наборе);
- **не трогает** членства с `source='manual'` (`manual_untouched` в аудите
  `group_sync`).

Ручное назначение через `POST /platform/teams/{team}/members` создаёт
`source='manual'`; любой `PATCH .../members/{profile}` с ролью тоже переводит
членство в `source='manual'`. После этого OIDC-синхронизация не изменит и не
удалит его, даже если группа в IdP изменилась. Чтобы вернуть членство под
управление OIDC, удалите ручное членство
(`DELETE /platform/teams/{team}/members/{profile}`) и дождитесь следующего
входа пользователя; удаление через API не удаляет пользователя из группы
IdP. Синхронизация не фоновая: она выполняется только при OIDC-входе (при
входе по локальному паролю членства не пересчитываются).

**Root.** `grant_root=true` у совпавшей включённой группы даёт
`platform_account.is_root=1` с `root_source='oidc'`. Если группа перестала
давать root, при следующем OIDC-входе `is_root` снимается
(`root_source=''`). Локальный root (`root_source='local'`, выданный
CLI/админ-API) синхронизация не меняет. Изменения root пишутся в аудит как
`root_grant`/`root_revoke` с `detail=group_mapping`. Админ-API
аутентификации (`/platform/accounts*`, `/platform/auth/events`,
`/platform/group-map*`) при этом по-прежнему требует root-токен
(`ANAMNESIS_TOKEN`), а не root-аккаунт и не сессию. Последний активный
root-аккаунт защищён от отключения/разжалования (`409`), его профиль — от
отключения (`409`); CLI может обойти это только `--force`.

События синхронизации пишутся в `platform_auth_event`: `group_sync`,
`root_grant`/`root_revoke`, а изменения правил — `group_map_create`,
`group_map_update`, `group_map_delete`. Аудит читается только root-токеном
через `GET /platform/auth/events` (см. [api.md](api.md)).

## Быстрый старт командного режима

Все административные вызовы ниже — с root-токеном
(`X-Context-Token: $ROOT_TOKEN`, legacy `ANAMNESIS_TOKEN`). Замените
`$ANAMNESIS_URL` на адрес сервиса.

```bash
# 1. Команда и её общий store t_acme
curl -s -X POST "$ANAMNESIS_URL/platform/teams" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"acme","name":"Acme"}'

# 2. Профиль Alice, её личный store u_alice и membership editor в acme
curl -s -X POST "$ANAMNESIS_URL/platform/profiles" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"alice","name":"Alice","team":"acme","role":"editor"}'

# 3. Токен Alice (показывается один раз — сохраните)
curl -s -X POST "$ANAMNESIS_URL/platform/tokens" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"profile":"alice","name":"alice-laptop","role":"editor"}'
# => {"ok":true, ..., "tenant":"u_alice", "token":"ana_..."}
```

Дальше Alice использует свой токен:

```bash
ALICE_TOKEN=ana_...

# личное пространство Alice — без X-Context-Team
curl -s -X POST "$ANAMNESIS_URL/remember" \
  -H "X-Context-Token: $ALICE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"personal/preferences","kind":"fact","text":"Личный промпт и предпочтения Alice."}'

# общая база команды acme — тот же токен + X-Context-Team
curl -s -X POST "$ANAMNESIS_URL/remember" \
  -H "X-Context-Token: $ALICE_TOKEN" -H 'Content-Type: application/json' \
  -H 'X-Context-Team: acme' \
  -d '{"topic":"decisions/payments","kind":"decision","text":"Принятое командой решение по платежам."}'

# коллега Bob с membership reader увидит общее решение, но не личный store Alice
curl -s -G "$ANAMNESIS_URL/recall" \
  -H "X-Context-Token: $BOB_TOKEN" -H 'X-Context-Team: acme' \
  --data-urlencode 'q=решение по платежам'
```

Добавить второго человека:

```bash
# отдельный профиль/личный store; membership можно не задавать при создании
curl -s -X POST "$ANAMNESIS_URL/platform/profiles" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"bob","name":"Bob"}'

# добавить Bob в команду с ролью reader (root или team-admin)
curl -s -X POST "$ANAMNESIS_URL/platform/teams/acme/members" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"profile":"bob","role":"reader"}'

# выпустить Bob'у токен; для записи в общий store понадобится и роль editor
curl -s -X POST "$ANAMNESIS_URL/platform/tokens" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"profile":"bob","name":"bob-laptop","role":"editor"}'
```

Проверить, «кто я» и какие команды доступны:

```bash
curl -s "$ANAMNESIS_URL/platform/whoami" \
  -H "X-Context-Token: $ALICE_TOKEN" -H 'X-Context-Team: acme'
```

`whoami` возвращает прежние поля (`tenant`, `role`, `scopes`, `is_root`,
`legacy`, `token_id`, `auth`) и новые:

- `profile` — slug профиля или `null`;
- `team` — выбранная команда или `null`;
- `space` — `personal` или `team`;
- `store` — фактический store запроса (`u_alice`, `t_acme` или `default`);
- `token_role` — исходная роль токена (до пересечения с ролью участника);
- `teams` — список команд профиля с его ролью.

## API управления

| Метод и путь | Кто | Назначение |
|---|---|---|
| `POST /platform/teams` `{slug,name?}` | root | Создать команду и её пустой store `t_<slug>`; дубликат — `409` |
| `GET /platform/teams` | root; профиль с admin-скоупом | Root видит все команды; профиль — команды, где он участник (с полем `role`) |
| `GET /platform/teams/{slug}` | root или участник-админ | Метаданные команды |
| `PATCH /platform/teams/{slug}` `{name?,status?}` | root | Переименовать / `active|disabled`; store-тенант синхронизируется |
| `POST /platform/profiles` `{slug,name?,team?,role?}` | root | Создать профиль и личный store `u_<slug>`; опционально сразу добавить в команду |
| `GET /platform/profiles` | root | Список профилей |
| `PATCH /platform/profiles/{slug}` `{name?,status?}` | root | Переименовать / `active|disabled`; store-тенант синхронизируется |
| `GET /platform/teams/{team}/members` | root или team-admin | Участники команды |
| `POST /platform/teams/{team}/members` `{profile,role}` | root или team-admin | Добавить существующий профиль в команду |
| `PATCH /platform/teams/{team}/members/{profile}` `{role}` | root или team-admin | Сменить роль участника |
| `DELETE /platform/teams/{team}/members/{profile}` | root или team-admin | Удалить из команды (профиль и его личные данные остаются) |
| `POST /platform/tokens` `{profile?,…}` | root или admin своего тенанта | В дополнение к `tenant` можно указать `profile`; root выпускает токен любого профиля, admin своего — только в свой store |

Проверка ошибок:

- `401` — неверный/просроченный/отозванный токен или отключённый личный store;
- `403` — нет membership, команда/профиль отключены, не хватает скоупа или
  membership-роли, попытка не-root управлять реестром;
- `404` — неизвестная команда (в том числе в `X-Context-Team`);
- `400` — недопустимый slug/заголовок или неизвестная роль;
- `409` — дубликат slug/store или участника.

`GET /platform/tokens` по-прежнему показывает `tenant` токена (`u_alice`),
поэтому при необходимости можно отозвать конкретный токен Alice, не трогая
другие её устройства.

## SDK, MCP и CLI

Python SDK:

```python
from anamnesis import AnamnesisClient

personal = AnamnesisClient(url, token=alice_token)          # u_alice
shared = AnamnesisClient(url, token=alice_token, team="acme")  # t_acme
personal.remember("Личная заметка", topic="personal")
shared.recall("решение по платежам")

root = AnamnesisClient(url, token=root_token)
root.create_team("acme", "Acme")
root.create_profile("alice", "Alice", team="acme", role="editor")
root.create_token(profile="alice", name="laptop", role="editor")
```

JavaScript SDK:

```js
const personal = new AnamnesisClient({ baseUrl, token: aliceToken });
const shared = new AnamnesisClient({ baseUrl, token: aliceToken, team: "acme" });
```

SDK передаёт `X-Context-Team` во всех запросах, если `team` задан
конструктору. Платформенные методы: `list_teams`/`create_team`/`get_team`/
`update_team`, `list_profiles`/`create_profile`/`update_profile`,
`list_team_members`/`add_team_member`/`update_team_member`/`remove_team_member`
(в JS — `camelCase` и snake_case-алиасы). Полная таблица — в
[`sdk/README.md`](../sdk/README.md).

MCP-сервер и hook-клиент читают `ANAMNESIS_TEAM`: если переменная задана, все
запросы памяти идут в общий store команды; пусто — в личный store профиля.
`scripts/ctx.py` и `scripts/ctx_memfs.py` также учитывают `ANAMNESIS_TEAM` из
окружения или `~/.anamnesis.env`.

## Совместимость, миграции и бэкап

- **Одиночный SQLite-режим не меняется**: существующая база и legacy-токен
  продолжают работать без изменений. Новые таблицы `platform_team`, `platform_profile`,
  `platform_member` создаются аддитивно (`CREATE TABLE IF NOT EXISTS`) в
  SQLite `SCHEMA` и PostgreSQL `_PG_TABLES`/`_PG_INDEXES`.
- Этап 3 добавил control-plane таблицы `platform_account`, `platform_identity`,
  `platform_session`, `platform_auth_event`, `platform_auth_flow`,
  `platform_group_map` и колонку `platform_member.source` (по умолчанию
  `manual`). Миграции аддитивные и идемпотентные: SQLite `_migrate`,
  PostgreSQL схема v4. Существующие членства становятся `manual` и
  OIDC-синхронизацией не перезаписываются; старые команды/профили/токены
  работают как раньше.
- Этап 4 добавил в **каждый** store (личный, командный, именованный тенант и
  `default`) семь таблиц `work_*`: `work_project`, `work_task`,
  `work_dependency`, `work_session`, `work_task_session`, `work_event`,
  `work_fact_link`. В SQLite они создаются из `SCHEMA` при старте, в PostgreSQL
  — аддитивной миграцией v5; данные существующих store не меняются и не
  копируются между store. Бэкап SQLite (`*.db` в `ANAMNESIS_TENANT_DIR`) и
  `pg_dump` всех схем включают их автоматически; после restore дополнительно
  сверьте `work_project`, `work_task`, `work_event` в нужных store-схемах.
- Старые тенанты, токены и пользователи платформы продолжают работать; новые
  поля `whoami` добавляются к прежним, а не заменяют их. Старые `X-Context-Team`
  не отправляют — поведение прежнее.
- Новый профиль/команда создаются **пустыми**: существующие данные `default`
  или именованного тенанта не копируются в `u_<profile>`/`t_<team>`
  автоматически. Если у вас уже есть общая база в тенанте, её можно
  продолжать использовать (она не обязана быть «командой») или перенести нужные
  записи в новый store через API/экспорт. Автоматического переноса «стать
  команде» нет: личные и общие данные не смешиваются.
- Профиль/команда отключаются через `PATCH ... {"status":"disabled"}`; данные
  сохраняются. Включение возвращает доступ. Удаления через API нет.
- **Бэкап SQLite** включает не только `ANAMNESIS_DB`, но и все файлы
  `ANAMNESIS_TENANT_DIR/*.db`, в том числе `u_*.db` и `t_*.db`.
  **PostgreSQL**: `pg_dump` всей базы включает схемы store-тенантов
  `tenant_u_*`/`tenant_t_*` и control-plane таблицы в `public`. После restore сверьте `platform_team`,
  `platform_profile`, `platform_member` (включая `source`), `platform_tenant`,
  `platform_token`, а также таблицы входа этапа 3: `platform_account`,
  `platform_identity`, `platform_session`, `platform_auth_event`,
  `platform_auth_flow`, `platform_group_map`.
- SQLite подходит для одиночной установки и небольших команд; для нескольких
  активных людей рекомендуется PostgreSQL. В любом режиме один экземпляр
  Anamnesis обслуживает один узел; репликации и квот нет.

## Границы реализации

- Человека по-прежнему можно завести root'ом и выдать ему `ana_`-токен; с
  этапа 3 есть локальные аккаунты с паролем (Argon2id), OIDC/Authentik и
  серверные сессии для JSON-API `/ui/auth/*`. HTML/JS-страницы `/ui` появятся
  в этапе 5; самостоятельной регистрации нет (кроме OIDC `AUTO_CREATE` с
  доменами/группами). API-доступ к store по-прежнему определяется токеном;
  браузерная сессия к API не допускается, а токен не даёт доступа к `/ui`.
  Токен — удостоверение для API; передавайте его только по защищённому каналу.
- Права задаются на уровне команды (membership) и токена; ACL на отдельную
  запись/факт внутри общего store нет. Для разных аудиторий заводите разные
  команды. Области `agent_id`/`episode_id` и `metadata` — логическая
  разметка для фильтров и группировки, а не механизм разграничения доступа.
- То же верно для этапа 4: `assignee_agent`, `owner_profile_slug` и
  `claimed_by` у задач — метки и фильтры, а не ACL; `owner_profile_slug` не
  даёт прав владельца. Администратор команды видит и может архивировать чужие
  задачи. Автоматического извлечения задач из чата и страниц `/ui` для трекера
  в этапе 4 нет (UI — этап 5).
- С этапа 3 есть аудит `platform_auth_event` (входы, сессии, пароли,
  аккаунты, identity, группы, root), читаемый только root-токеном через
  `GET /platform/auth/events`; удаления событий и настраиваемого срока
  хранения в API нет. Квот и rate-limit на профиль/команду нет (есть общий
  лимит запросов и лимит неудачных входов по username+IP).
- Root может выпустить токен любого профиля, а участники команды с ролью
  `editor`/`admin` видят общий store целиком — это не модель
  «секрет от администратора».
- Автоматического слияния результатов поиска из личного и общего store нет:
  один запрос — один store. `profile` (слоты памяти) и `timeline` — это
  обычные данные выбранного store; у каждого человека они личные, а в общем
  store — общие.
