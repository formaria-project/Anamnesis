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
| Команда `acme` | `platform_team` (control-plane) | `t_acme` | участники `acme` согласно роли; root |
| Участники команды | `platform_member` (control-plane) | — | задают роль `reader`/`editor`/`admin` |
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
(ноутбук, CI), их можно отзывать по отдельности. Профиль без токена
недоступен; пароля у профиля нет.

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
  `platform_profile`, `platform_member`, `platform_tenant`, `platform_token`.
- SQLite подходит для одиночной установки и небольших команд; для нескольких
  активных людей рекомендуется PostgreSQL. В любом режиме один экземпляр
  Anamnesis обслуживает один узел; репликации и квот нет.

## Границы реализации

- Нет паролей, SSO/OAuth, самостоятельной регистрации и UI: человека заводит
  root, он же выпускает токен. Токен — это его удостоверение личности;
  передавайте его только по защищённому каналу.
- Права задаются на уровне команды (membership) и токена; ACL на отдельную
  запись/факт внутри общего store нет. Для разных аудиторий заводите разные
  команды. Области `agent_id`/`episode_id` и `metadata` — логическая
  разметка для фильтров и группировки, а не механизм разграничения доступа.
- Нет аудита входов и журнала действий администратора (есть только
  `last_used_at` токена). Нет квот и rate-limit на профиль/команду.
- Root может выпустить токен любого профиля, а участники команды с ролью
  `editor`/`admin` видят общий store целиком — это не модель
  «секрет от администратора».
- Автоматического слияния результатов поиска из личного и общего store нет:
  один запрос — один store. `profile` (слоты памяти) и `timeline` — это
  обычные данные выбранного store; у каждого человека они личные, а в общем
  store — общие.
