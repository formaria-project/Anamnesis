# Задачи, сессии и журнал процесса

Этап 4 Anamnesis — лёгкий трекер для агентов и людей. Память отвечает на вопрос
«что мы знаем», а этот раздел — «что делаем, что уже сделано, что
заблокировано и в какой сессии это происходило». Это не замена Jira: нет
спринтов, диаграммы Ганта, бюджетов и настраиваемых workflow; задачи, проекты,
зависимости, сессии и журнал событий живут в том же store, что и факты, и
доступны по HTTP, через MCP и SDK.

Код: операции — `server/work.py` (ошибки — `WorkError(status_code, detail)`),
SQLite-схема и REST `/work/*` — `server/anamnesis.py`, PostgreSQL-схема v5 —
`server/pg_store.py`, MCP-инструменты — `server/anamnesis_mcp.py`, клиенты —
`sdk/python/anamnesis.py` и `sdk/javascript/anamnesis.mjs`. HTML/JS-страницы
`/ui` для задач появятся на этапе 5; API, MCP и SDK работают уже сейчас.

## Где хранятся данные

`work_*` лежат **в текущем store запроса** — так же, как факты, граф и MemFS:

- без `X-Context-Team` — в личном store профиля (`u_<profile>`), именованном
  тенанте или `default`;
- с `X-Context-Team: <team>` (алиас `X-Anamnesis-Team`) — в общем store команды
  `t_<team>`.

У каждого физического хранилища свои таблицы и свои независимые id: задача `id=1`
в личном store и в общем store команды — разные задачи. Сменить store у
существующей задачи нельзя. Чужой store не виден: токен одного store не читает
задачи другого; членство и роли проверяются до вызова логики трекера.

Аккаунты, профили и команды живут в control plane (`platform_*` в `default`);
между ними и `work_*` нет FK — `created_by`, `owner_profile_slug`,
`assignee_agent` и `actor_id` это сохраняемые строки, а не ссылки на
`platform_account`/`platform_profile`. Проверка прав — по токену и членству в
команде, а не по этим полям. Ссылка на факт (`work_fact_link`) также не выходит
за store: факт ищется в `facts` того же хранилища.

Физически это те же SQLite-файл/файлы `<TENANT_DIR>/*.db` или схемы
PostgreSQL `tenant_<store>`, поэтому существующие процедуры бэкапа
(`.backup`/`pg_dump`) автоматически включают и данные трекера. Отдельного
сервиса, очереди или воркера у `work_*` нет.

## Права и акторы

Каждый маршрут `/work/*` требует действующий API-токен (`X-Context-Token` или
`Authorization: Bearer`) и проходит обычную проверку `require_token`:

- **`GET`** — скоуп `read`; роли `reader` достаточно.
- **`POST`/`PATCH`/`DELETE`** — скоуп `write`; `reader` получает `403`.
- В команде к скоупам токена применяется роль участника (`reader`/`editor`/
  `admin`): эффективные права — их пересечение.

Дополнительные проверки внутри трекера (нужен `write` и одно из условий):

| Операция | Кто |
|---|---|
| `PATCH /work/projects/{key}` со сменой `status`, `DELETE /work/projects/{key}` | владелец проекта (`project.created_by == actor.id`) или эффективный `admin` |
| `DELETE /work/tasks/{id}`, `POST /work/tasks/{id}/restore` | владелец задачи (`task.created_by == actor.id`) или эффективный `admin` |
| `POST /work/tasks/{id}/claim` с `force=true` при активном чужом claim | только эффективный `admin` |
| `POST /work/tasks/{id}/release` с `force=true` при активном чужом claim | только эффективный `admin` |

«Эффективный `admin`» — это скоуп `admin`, полученный пересечением роли токена
и роли участника команды; root в команде тоже получает `admin`. Обычный
`editor` может редактировать любые задачи, зависимости, события, сессии и связи
store, но архивировать/восстанавливать задачу и менять статус проекта может
только владелец или администратор. Владелец здесь — **создатель записи**
(`created_by`), а не `owner_profile_slug`: поле `owner_profile_slug` —
логическая метка профиля, прав она не даёт. Два разных токена одного человека
дают разные `actor.id` (`token:5` и `token:6`), поэтому второй токен не считается
владельцем задачи, созданной первым, если у него нет `admin`.

Идемпотентный no-op не проверяет владельца: повторный `DELETE` уже архивной
задачи и `restore` неархивной задачи возвращают `changed=false`, а `DELETE`
уже архивного проекта — такой же no-op (в ответе проекта поля `changed` нет);
владелец при этом не требуется.

Дополнительных ACL на отдельную задачу, событие или проект внутри store нет:
любой участник с доступом к store видит все его задачи и журнал, если у него
есть `read`. `assignee_agent` и `owner_profile_slug` — фильтры и метки, а не
разграничение доступа. Для разных аудиторий нужны разные команды/профили.

### Актор в полях и журнале

`_work_actor()` определяет актора один раз на запрос:

| Кто выполняет запрос | `actor_kind` | `actor_id` | `actor_name` |
|---|---|---|---|
| Браузерная сессия аккаунта (этап 5, `/ui/api`) | `account` | `account:<id>` | `username` или `account:<id>` |
| Legacy-токен `ANAMNESIS_TOKEN` | `system` | `legacy-token` | `legacy-token` |
| Платформенный токен `ana_` (в том числе admin) | `agent` | `token:<id>` | имя токена или `token:<id>` |
| Root без токена/`token_id` (служебный случай) | `system` | `root` | `root` |
| Иное | `system` | `system` | `system` |

`actor_id` записывается в `created_by` проектов и задач, в `actor_id` событий и
в `*_by` связей; `actor_name` — снимок имени на момент события (для токена —
его имя из `platform_token`). У `/work/*` сейчас нет маршрутов, использующих
браузерную сессию: публичный API остаётся token-only, а актор `account`
зарезервирован для UI этапа 5. Cookie без токена даёт `401`.

`work_event.actor_kind` принимает `account`, `agent`, `system`; `claimed_by` и
`agent` в claim — свободная строка до 128 символов (не обязана совпадать с
`actor_id`).

## Модель данных

Семь таблиц (SQLite и PostgreSQL, состав полей одинаков):

| Таблица | Назначение | Ключевые поля и инварианты |
|---|---|---|
| `work_project` | доска/проект внутри store | `key UNIQUE` (slug `^[a-z0-9][a-z0-9_.-]{0,63}$`), `name`, `description`, `status` (`active`/`archived`), `created_by`, `created_at`, `updated_at` |
| `work_task` | задача, цель или идея | `project_id`, `parent_id`, `kind`, `title`, `description`, `acceptance`, `status`, `priority` 0…100, `stage`, `owner_profile_slug`, `assignee_agent`, `claimed_by`, `claim_expires_at`, `progress_current`/`progress_total`, `created_by`, `created_at`, `updated_at`, `archived_at`, `version` ≥ 1 |
| `work_dependency` | ребро между задачами | `task_id`, `depends_on_id`, `relation`, `PRIMARY KEY(task_id, depends_on_id, relation)`, `CHECK(task_id <> depends_on_id)` |
| `work_session` | карточка сессии | `episode_id UNIQUE`, `agent_id`, `title`, `status`, `started_at`, `last_seen_at`, `ended_at`, `created_by` |
| `work_task_session` | связь задача ↔ сессия | `task_id`, `episode_id`, `role`, `PRIMARY KEY(task_id, episode_id)`; не больше одной `primary` на задачу |
| `work_event` | append-only журнал | `project_id`, `task_id` (nullable), `episode_id`, `kind`, `body`, `data` (JSON-объект), `actor_kind`, `actor_id`, `actor_name`, `created_at`; `id` только растёт |
| `work_fact_link` | связь задачи или события с фактом | `task_id` или `event_id` (ровно одно из двух), `fact_id`, `created_by`, `created_at`; уникальность по `(task_id, fact_id)` и `(event_id, fact_id)` |

Enum-значения:

| Поле | Допустимые значения |
|---|---|
| `work_project.status` | `active`, `archived` |
| `work_task.kind` | `goal`, `task`, `bug`, `idea` |
| `work_task.status` | `pending`, `active`, `blocked`, `paused`, `done`, `cancelled` |
| `work_dependency.relation` | `blocks`, `relates`, `duplicates`, `supersedes` |
| `work_session.status` | `active`, `paused`, `ended` |
| `work_task_session.role` | `primary`, `supporting` |
| `work_event.actor_kind` | `account`, `agent`, `system` |

Закрытыми считаются `done` и `cancelled`; `pending`, `active`, `blocked`,
`paused` — открытые. При создании задачи допустимы только `pending`, `active`,
`paused` (значение по умолчанию — `pending`); `blocked`, `done` и `cancelled`
при создании отклоняются с `400`. Цель (`goal`) — просто `kind` задачи, отдельной
сущности goals нет. Прогресс допустим либо `0/0`, либо `total > 0` и
`0 <= current <= total`; иначе `400` (и CHECK в БД). Время хранится в UTC,
ISO-8601 с секундной точностью; SQLite — текст с `+00:00`, PostgreSQL —
`TIMESTAMPTZ`.

Представление задачи (`task`) содержит базовые поля
`id, project_id, parent_id, kind, title, description, acceptance, status,
priority, stage, owner_profile_slug, assignee_agent, claimed_by,
claim_expires_at, progress_current, progress_total, created_by, created_at,
updated_at, archived_at, version` и вычисляемые
`project_key, project_status, blocked_by` (отсортированный список id),
`blocked`, `claim_active`, `claim_expired`, `ready`. Детальный ответ
`GET /work/tasks/{id}` дополнительно содержит `sessions`, `facts`,
`dependencies` (исходящие рёбра), `dependents` (входящие рёбра) и
`events_count`. В списках этих дополнительных полей нет.

- `blocked` — производный флаг: есть ли незакрытая неархивная задача в
  `blocks`-зависимостях (см. ниже). Он **не** равен `status == 'blocked'`:
  явный `blocked` без зависимостей даёт `blocked=false`, а задача в `pending` с
  незакрытым блокером — `blocked=true`.
- `claim_active` — есть `claimed_by` и `claim_expires_at` в будущем;
  `claim_expired` — `claimed_by` задан, но claim не активен (истёк).
- `ready` — `true` только если задача не в архиве, её статус `pending` или
  `active`, проект `active`, нет открытых блокеров и нет активного claim.
  Истёкший claim не мешает `ready`.
- `project_status` — статус проекта задачи; у задач архивного проекта
  `project_status='archived'`.

## Проекты

Проект — доска внутри store. Поля: `id`, `key`, `name`, `description`,
`status`, `created_by`, `created_at`, `updated_at`. `key` приводится к нижнему
регистру и проверяется по `^[a-z0-9][a-z0-9_.-]{0,63}$`; он уникален в пределах
store, повторное создание — `409 project already exists`. `name` при создании
необязателен и по умолчанию равен `key` (до 200 символов), описание — до 20000
символов.

- `GET /work/projects` — по умолчанию только `active`; `status=active|archived`
  фильтрует явно, `include_archived=true` (без `status`) добавляет архивные.
  Сортировка по `id`, пагинация `limit`/`offset`, ответ
  `{items, total, limit, offset, has_more}`.
- `GET /work/projects/{key}` — проект с `task_counts` (счётчики **неархивных**
  задач по всем шести статусам) и `open_tasks` (сумма открытых статусов).
  Список задач в ответ не входит.
- `POST /work/projects` — создать; в журнал пишется `created` с
  `data={project_key, name}`.
- `PATCH /work/projects/{key}` — только `name`, `description`, `status`.
  Неизвестное поле — `422`. Смена статуса (`active` ↔ `archived`) требует
  владельца или администратора; `name`/`description` может менять любой
  `editor`. Реальные изменения пишут событие `updated`
  (`data={fields:[...]}`); смена статуса — `archived` или `restored`
  (`data={project_key}`). Если переданный `status` совпадает с текущим, это не
  ошибка и не событие (владелец при этом не проверяется); PATCH без
  фактических изменений события не пишет.
- `DELETE /work/projects/{key}` — синоним перевода в `archived`. Физического
  удаления проекта нет; вернуть проект можно `PATCH {"status":"active"}`
  (владелец или администратор). Архивировать проект с открытыми задачами
  нельзя: `409 project has N open task(s); close or archive them first`
  (учитываются неархивные задачи в статусах, отличных от `done`/`cancelled`).
  Задачи при архивации проекта не архивируются и не меняются; новые задачи в
  архивном проекте создать нельзя (`409 project is archived`), а существующие
  задачи архивного проекта скрыты из выдачи по умолчанию.
- Журнал проекта (`GET /work/projects/{key}/events`) — это общая лента событий
  проекта и всех его задач: у каждого события задачи заполнен `project_id`.

## Задачи

### Создание и дерево

`POST /work/tasks` принимает `project` (ключ) или `project_id` (одно из двух
обязательно; если заданы оба и они указывают на разные проекты — `400`),
`parent_id`, `kind` (по умолчанию `task`), `title` (обязателен, до 300),
`description`, `acceptance` (до 20000), `status` (`pending`/`active`/`paused`),
`priority` 0…100, `stage` (до 64), `owner_profile_slug`, `assignee_agent`,
`progress_current`, `progress_total`. `owner_profile_slug` (если задан) —
`^[a-z][a-z0-9_]{1,29}$`, `assignee_agent` —
`^[a-z0-9][a-z0-9_.-]{0,63}$`; значения не сверяются с реальными профилями и
агентами. Создание пишет событие `created` с
`data={project_key, kind, title, status, parent_id}`; если бы задача создавалась
в `blocked`, код предусматривает дополнительное событие `blocked`
(`data={explicit:true, initial:true}`), но этот статус при создании сейчас
отклоняется и ветка недостижима.

`parent_id` — необязательное дерево внутри проекта. Родитель должен
существовать (`404`), быть в том же проекте (`400`), быть неархивным (`409`) и
не создавать цикл (`400 parent cycle`); задача не может быть родителем сама
себе (`400`). `PATCH` с `parent_id: null` отвязывает задачу от родителя. При
архивации родителя `parent_id` у существующих детей не меняется, но выбрать
такого родителя при создании/переносе уже нельзя. Глубина дерева не ограничена
отдельно; родитель влияет только на иерархию и фильтр `parent_id`, но не на
`ready` и не на блокировку.

### Список, фильтры и `ready`

`GET /work/tasks` принимает:

- `project` (ключ) или `project_id`; если оба заданы и расходятся — `400`;
- `status`, `kind` — значения enum; неверное значение — `400`;
- `assignee_agent`, `episode_id`, `parent_id`, `owner_profile_slug`;
- `agent_id` — задача, у которой этот агент указан в `assignee_agent` **или**
  в `claimed_by` **или** он является `agent_id` связанной сессии;
- `ready=true|false`, `blocked=true|false` — фильтры по вычисляемым флагам;
- `include_archived=true|false` (по умолчанию `false`), `limit` 1…200 (50),
  `offset` (0), `order=id|ready` (`id` по умолчанию).

Сортировка: `order=id` — `id ASC`; `order=ready` — `priority DESC, id ASC`.
Без `include_archived` возвращаются только неархивные задачи **активных**
проектов. `include_archived=true` снимает оба ограничения (видны и архивные
задачи, и задачи архивных проектов). `GET /work/ready` — сокращённый вариант:
без `status`/`ready`/`blocked`/`include_archived`, с `ready=true`, активными
проектами и сортировкой `priority DESC, id ASC`; принимает `project`, `kind`,
`assignee_agent`, `agent_id`, `owner_profile_slug`, `episode_id`, `parent_id`,
`limit`, `offset`.

Когда задан `ready` или `blocked`, сервер сначала загружает кандидатов и
считает флаги, затем фильтрует и только после этого применяет `offset`/`limit`;
`total` в ответе — число после фильтрации. Без этих фильтров `total` считается
SQL-запросом. Ответ списка:
`{items, total, limit, offset, has_more}` (у `/work/ready` — те же поля).

### Изменение, версия и `If-Match`

`PATCH /work/tasks/{id}` меняет только переданные поля: `parent_id`, `kind`,
`title`, `description`, `acceptance`, `status`, `priority`, `stage`,
`owner_profile_slug`, `assignee_agent`, `progress_current`,
`progress_total`. Проект задачи изменить нельзя. Неизвестное поле — `422`.
Архивная задача — `409 task is archived`.

У задачи есть `version`, начиная с 1. Она увеличивается на 1 при каждом
фактическом изменении строки задачи, при записи события (включая
журнальные), при claim/release, архивации/восстановлении, а также при
автоматической разблокировке/блокировке зависимых задач. No-op PATCH
(`changed=false`) версию не меняет. Ожидаемая версия передаётся:

- заголовком `If-Match` (целое число; допускаются кавычки `"3"` и слабый
  префикс `W/`), либо
- полем `version` в теле (`PATCH`, `POST .../restore`, `claim`, `release`,
  `POST .../events`, `POST .../sessions`) или query-параметром `version`
  (`DELETE /work/tasks/{id}`, `DELETE .../sessions/{episode_id}`).

Если переданы оба и они не совпадают — `400 version and If-Match disagree`;
нечисловое/неположительное значение `If-Match` — `400 If-Match must be a task
version (positive integer)`. Несовпадение с текущей версией — `409` с
`detail` вида `version conflict: expected 2, current 3` (или
`version conflict: task was modified concurrently`, если версия изменилась
между чтением и записью). `version` необязательна: без неё операция всё равно
сравнивает версию, прочитанную в своей транзакции, и при конкурентном
изменении вернёт `409`. Заголовок `ETag` в ответах не выставляется — клиент
берёт `version` из объекта задачи. `If-Match`/`version` не поддерживаются у
маршрутов проектов, зависимостей, фактов и сессий: у них нет оптимистической
версии. У некоторых операций над задачей версия не меняется: добавление
`relates`/`duplicates`/`supersedes` или `blocks`-ребра, не изменившего
блокировку, создание/изменение карточки сессии, привязка/отвязка факта.

Если реальных изменений нет, ответ — `{task, changed:false}`, событие не
пишется. При наличии изменений ответ — `{task, changed:true}`. Порядок
событий одного PATCH: события статуса, затем `progress`, затем `stage`, затем
`updated` для остальных полей. `progress` пишется при изменении
`progress_current` или `progress_total` (`data={current,total}`), `stage` — при
изменении `stage` (`data={stage}`), остальные поля — одним `updated` с
отсортированным списком `fields`.

### Статусы, переходы и автособытия

PATCH статуса пишет в журнал:

| Переход | Событие (`data`) |
|---|---|
| открытая → `done` | `completed` (`{from}`) |
| открытая → `cancelled` | `cancelled` (`{from}`) |
| открытая → `blocked` | `blocked` (`{explicit:true}`) |
| `blocked` → `pending`/`active`/`paused` | `unblocked` (`{explicit:true, status}`) |
| `done`/`cancelled` → открытая | `reopened` (`{from, status}`); если новая — `blocked`, дополнительно `blocked` |
| `cancelled` → `done` | `reopened` (`{from:"cancelled", status:"done"}`), затем `completed` (`{from:"cancelled"}`) |
| `done` → `cancelled` | `cancelled` (`{from:"done"}`) |
| прочий переход между открытыми (например, `pending` ↔ `active`) | `updated` (`{fields:{status:[old,new]}}`) |

Перейти в `done` (PATCH или событие `completed`) нельзя, пока есть открытые
`blocks`-блокеры: `409 task is blocked by task(s): …`. `cancelled` от этого не
защищён. Событие `cancelled` при уже `done` задаче — `409`; PATCH `done` →
`cancelled` допустим. `blocked` — обычный открытый статус, он не закрывает
задачу и учитывается как открытая при архивации проекта.

### Архив и восстановление

Физического удаления задач нет: `DELETE /work/tasks/{id}` — это архивация
(`archived_at`), `POST /work/tasks/{id}/restore` снимает её. Archive/restore
требует владельца или администратора (кроме идемпотентного no-op) и пишет
события `archived`/`restored` с пустым `data`. Повторный вызов возвращает
`{task, archived, changed:false}`. Архивная задача видна в `GET` и в списках
только с `include_archived=true`; она не участвует в `ready`, её нельзя
редактировать, добавлять события, зависимости, связи сессий и фактов и брать в
claim (`409 task is archived`). Архивная задача не считается открытым блокером
для зависимых: при архивации блокера зависимые могут получить `unblocked`.
Восстановление, наоборот, может заблокировать зависимые, если она снова стала
открытой. Список событий архивной задачи по-прежнему читается.

## Зависимости и `blocked`

Направленное ребро `task_id → depends_on_id` задаёт отношение задачи к другой
задаче:

- `blocks` — `task_id` блокируется `depends_on_id`; только этот тип влияет на
  `blocked`, `blocked_by`, `ready`, claim и завершение;
- `relates` — информационная связь; циклы допустимы;
- `duplicates` и `supersedes` — информационные связи; как и `blocks`, не
  допускают цикл (включая транзитивный).

Цикл для `blocks`/`duplicates`/`supersedes` проверяется обходом графа того же
типа отношения и отклоняется с `400 dependency cycle`; зависимость задачи от
себя — `400 task cannot depend on itself`. Обе задачи должны существовать в
store (`404`) и быть неархивными (`409` для архивной цели; архивная задача не
может получать новые рёбра). Одинаковое ребро повторно не создаётся
(`created=false`). Добавлять и удалять рёбра может любой `editor`; отдельного
права владельца здесь нет.

Задача `T` считается заблокированной (`blocked=true`, `blocked_by=[…]`), если
у неё есть ребро `blocks` на задачу, которая не в архиве и её статус не `done`
и не `cancelled`. Это вычисляется при чтении, а не хранится в статусе.
Поэтому явный статус `blocked` и зависимостная блокировка независимы: прогресс
и события не снимают явный `blocked`; снять его можно PATCH-статусом или
событием `unblocked`, и только когда открытых блокеров уже нет
(`409 task is not blocked` / `409 task is still blocked by task(s): …`).
Снять зависимостную блокировку можно закрытием/архивацией блокера или
удалением ребра.

Автособытия журнала:

- добавление `blocks`-ребра, которое впервые заблокировало открытую задачу
  (и её статус не `blocked`), пишет `blocked` (`data={dependency:true,
  blocked_by:[…]}`) и увеличивает версию задачи; если задача уже была
  заблокирована другим ребром, нового события нет;
- удаление последнего открытого `blocks`-блокера у открытой задачи (не в
  статусе `blocked`) пишет `unblocked` (`data={dependency:true, removed:<id>,
  blocked_by:[]}`) и увеличивает версию;
- закрытие (`done`/`cancelled`), архивация или восстановление задачи
  распространяют эффект на зависимые через `blocks`: зависимая задача без
  других открытых блокеров получает `unblocked`
  (`data={dependency:true, resolved_by, blocked_by}`), а при появлении
  блокировки — `blocked` (`data={dependency:true, blocked_by}`);
  зависимые в явном статусе `blocked` и закрытые/архивные пропускаются.

`GET /work/tasks/{id}/dependencies` возвращает `{items, incoming, blocked_by}`:
`items` — исходящие рёбра задачи с краткой информацией о целевой задаче
(`task={id,title,status,kind,archived}`), `incoming` — рёбра, где задача
является целью, `blocked_by` — отсортированные id открытых блокеров. Ребро
содержит `task_id`, `depends_on_id`, `relation`, `created_by`, `created_at`.
Архивная задача читается; отсутствующая — `404`. Маршрут
`DELETE /work/tasks/{id}/dependencies/{depends_on_id}?relation=` (по умолчанию
`blocks`) снимает ребро; нет ребра — `404 dependency not found`, архивная
задача — `409 task is archived`, неизвестная `relation` — `400`.

## Claim, release и TTL

Claim — это аренда (lease) задачи агентом, а не отдельный статус. Поля:
`claimed_by` (строка) и `claim_expires_at` (UTC). Активным считается claim, у
которого `claimed_by` не пуст и `claim_expires_at > now`.

`POST /work/tasks/{id}/claim` (`{agent?, ttl_seconds?, force?, version?}`):

1. Архивная задача — `409`; задача должна быть в `pending` или `active`
   (иначе `409 task is not claimable in status '…'`; закрытая —
   `409 task is closed`); открытые `blocks`-блокеры — `409`.
2. Claimant — `agent` (строка до 128, обрезаются пробелы) или `actor.id`, если
   `agent` не задан. `agent` не проверяется по regex домена агентов: это
   подпись арендатора.
3. TTL — `ttl_seconds` из тела (30…604800; вне диапазона — `422`) или
   `ANAMNESIS_WORK_CLAIM_TTL` (по умолчанию `3600`; нечисловое значение
   окружения трактуется как `3600`, значение вне 30…604800 даёт `400`).
   `claim_expires_at = now + ttl`.
4. Если активный claim уже есть:
   - тот же claimant — продление: `renewed=true`, срок сдвигается;
   - другой claimant без `force` — `409 task is already claimed by <agent>
     until <…>`; с `force=true` — только эффективный `admin` (`403` иначе),
     в событии появляется `forced_from`.
5. Истёкший claim не блокирует новый: другой агент может взять задачу без
   `force`, в событии будет `previous=<прежний claimed_by>`, `forced_from`
   останется пустым.
6. `pending` → `active`; `active` остаётся `active`. `paused`/`blocked` в
   claim не принимаются. `claimed_by` и `claim_expires_at` записываются,
   версия увеличивается, пишется событие `claimed`.
   `claim` в ответе: `{claimed_by, claim_expires_at, ttl_seconds, renewed,
   forced_from}`.

`POST /work/tasks/{id}/release` (`{agent?, force?, version?}`) освобождает
аренду: `claimed_by=""`, `claim_expires_at=null`, версия +1, событие
`released`. Если claim нет — `{task, released:false, changed:false}` без
события. Активный чужой claim без `force` — `409 task is claimed by <agent>`;
с `force` — только администратор (`403` иначе). Истёкший чужой claim можно
освободить без `force` (в данных события будет `expired=true`). Release не
меняет статус задачи: задача, взятая из `pending` в `active`, остаётся
`active` и снова становится `ready=true` после освобождения.

Истечение TTL ленивое: фонового воркера, который снимает claim, нет. При
следующем чтении/claim/release сервер сравнивает `claim_expires_at` с текущим
временем; истёкший claim даёт `claim_expired=true`, не мешает `ready` и
перехвату. `claimed_by` при этом не очищается до release или нового claim.
`ready` требует отсутствия **активного** claim, поэтому задача с истёкшим
claim снова попадает в `/work/ready`.

## Журнал событий

`work_event` — append-only: события не обновляются и не удаляются API. Статус
и прогресс — материализованные поля задачи с проверкой при записи; событие
лишь фиксирует изменение. Полный набор `kind` (`EVENT_KINDS`):

| Группа | Значения |
|---|---|
| Генерируемые операциями | `created`, `updated`, `claimed`, `released`, `archived`, `restored`, `session_linked`, `session_unlinked` |
| Явные (через `POST .../events`) | `progress`, `checkpoint`, `report`, `blocked`, `unblocked`, `stage`, `commented`, `review_requested`, `artifact`, `completed`, `reopened`, `cancelled` |
| Автоматические по зависимостям | `blocked`, `unblocked` (с `data.dependency=true`) |

Через `POST /work/tasks/{id}/events` можно передать только явные виды
(`progress`, `checkpoint`, `report`, `blocked`, `unblocked`, `stage`,
`commented`, `review_requested`, `artifact`, `completed`, `reopened`,
`cancelled`); сгенерированные виды (`created`, `updated`, `claimed`,
`released`, `archived`, `restored`, `session_linked`, `session_unlinked`) в
теле отклоняются `400`. В `GET /work/events?kind=` и
`GET /work/tasks/{id}/events?kind=` допустим любой из полного набора.

Тело события: `kind` (обязателен), `body` (до 50000, пробелы не обрезаются),
`data` (JSON-объект, канонический JSON до 16384 байт), `episode_id` (до 128,
необязателен), `version` (опциональная проверка версии задачи). Событие должно
иметь `body` или непустой `data`, кроме статусных видов `blocked`, `unblocked`,
`completed`, `reopened`, `cancelled`; для `progress` обязательно есть
`data.current`/`data.total` (или `progress_current`/`progress_total`), иначе
`400 progress event needs data.current`; `commented` без текста и данных —
`400 event needs body or data`. `report`, `review_requested`, `artifact` — просто
записи журнала: приложений, уведомлений и автоматического создания фактов у
них нет.

Специальные явные события:

- `progress`/`checkpoint` — не для закрытой задачи (`409 task is closed`).
  Если в `data` есть `current`/`total` (или `progress_current`/
  `progress_total`), прогресс задачи обновляется и нормализуется в
  `data.current`/`data.total`; иначе `progress` отклоняется, `checkpoint` просто
  пишется. Событие `checkpoint` с `episode_id` также обновляет
  `last_seen_at` существующей сессии.
- `stage` — не для закрытой задачи; стадия берётся из `data.stage` или `body`,
  обязательна, обновляет `task.stage` и пишется в `data.stage`.
- `completed` — `done`; уже `done` → `duplicate=true` без нового события и без
  изменения версии; `cancelled` → `409 task is cancelled; reopen it first`;
  открытые блокеры → `409`.
- `cancelled` — `cancelled`; уже `cancelled` → duplicate; `done` → `409 task is
  already done; reopen it before cancelling`.
- `reopened` — только из `done`/`cancelled`; переводит в `active`, иначе `409
  task is not closed`.
- `blocked` — переводит в `blocked` (закрытая задача — `409`); уже `blocked` →
  duplicate.
- `unblocked` — только из `blocked`, и только при отсутствии открытых
  `blocks`-блокеров (иначе `409`); переводит в `active`.

**Идемпотентность.** Повторное `completed` у `done`-, `cancelled` у
`cancelled`- и `blocked` у `blocked`-задачи возвращает
`{task, event:null, duplicate:true}` без события и без роста версии. Для
остальных явных событий ключа идемпотентности нет: повторный `POST` добавит
ещё одну запись. Идемпотентны также: повторное ребро зависимости
(`created=false`), повторная привязка факта (`created=false`), повторная
привязка сессии с той же ролью (`created=false, changed=false`), повторные
archive/restore и no-op PATCH (`changed=false`), повторный release без claim
(`released=false`), `POST /work/sessions` (upsert). Повторный
`POST /work/projects` с тем же ключом — `409`, а claim того же агента —
продление (`renewed=true`).

**Пагинация.** У событий нет `offset`; используется `limit` (1…500, по
умолчанию 100), `order=desc|asc` (`desc` по умолчанию) и `before_id`:
условие `id < before_id` применяется при любом порядке. Сортировка — по `id`
(не по `created_at`). Ответ — `{items, total, limit, has_more}`, где `total` —
число событий, подходящих под фильтры (включая `before_id`), а `has_more` —
`true`, если страница заполнена и есть ещё записи. Следующая страница:
`before_id=<id последнего элемента текущей страницы>`.

Фильтры `GET /work/events`: `task_id`, `project` (ключ) или `project_id`,
`episode_id`, `kind`, `actor_id` (точное совпадение строки до 128),
`limit`, `before_id`, `order`. `project` и `project_id` — разные фильтры: если
`project_id` задан, `project` не проверяется и не используется. Неизвестный
`kind` — `400`, неизвестный проект в `project` — `404`. У
`GET /work/tasks/{id}/events` те же `limit/before_id/order/kind/actor_id`, но
задача предварительно проверяется на существование (`404`); фильтр `task_id`
в общем `/work/events` задачу не проверяет и при отсутствии такой задачи
просто вернёт пустой список. `GET /work/projects/{key}/events` — та же лента
с фильтрами `kind`, `actor_id`, `limit`, `before_id`, `order` и событиями
проекта и его задач. `GET /work/events/{id}` возвращает
`{event}` и добавляет в событие массив `facts`; в списках `facts` нет.
События проекта и задачи после архивации задачи/проекта остаются доступны.

## Сессии

`work_session` — карточка сессии для трекера, а не новая система провенанса.
`episode_id` — тот же идентификатор эпизода, что используется в `facts.episode_id`,
но ссылка логическая: сервер не проверяет, что такой эпизод есть в фактах, и не
создаёт/не меняет провенанс фактов. `episode_id` сессии — URL-safe токен
`^[A-Za-z0-9][A-Za-z0-9._:@+\-]{0,127}$` (он попадает в путь
`/work/sessions/{episode_id}`); это ограничение не распространяется на
`episode_id` событий (там достаточно строки до 128). `agent_id` — обычный
slug агента, `title` — до 300.

`POST /work/sessions` — создать или обновить (upsert) карточку:

- новая карточка: `status` по умолчанию `active`, `started_at=last_seen_at=now`,
  `ended_at` — `now` только при `status=ended`, `created_by` — актор; ответ
  `{session, created:true}`;
- существующая: обновляются только переданные поля `agent_id`, `title`,
  `status`, всегда обновляется `last_seen_at`; `created_by` и `started_at` не
  меняются; `status=ended` выставляет `ended_at`, если он был пуст, а любой
  другой статус очищает `ended_at`; ответ `{session, created:false}`.

`PATCH /work/sessions/{episode_id}` меняет `agent_id`, `title`, `status`;
неизвестные поля — `422`. Если переданы `agent_id` или `title`, ответ
`{session, changed:true}` и `last_seen_at=now` (даже если значение совпало с
прежним); если переданы только `status`, совпадающий с текущим, или не
передано ничего — `{session, changed:false}` без обновления `last_seen_at`.
Отдельной версии/`If-Match` у сессии нет. Удаления
сессии через API нет; её можно перевести в `ended` или `paused`.
`GET /work/sessions` фильтрует по `agent_id` и `status`, сортирует по
`last_seen_at DESC, id DESC`, пагинация `limit`/`offset` (50/0, максимум 200).
`GET /work/sessions/{episode_id}` возвращает карточку и `tasks` — связи с
задачами (`{task_id, role, linked_at, title, status, kind, project_id,
archived}`), сначала `primary`, затем по `task_id`.

Создание/изменение сессии само по себе не пишет `work_event`; события
появляются при привязке сессии к задаче (`session_linked`,
`session_unlinked`).

### Связь задачи с сессией

`POST /work/tasks/{id}/sessions` (`{episode_id, role?, agent_id?, title?,
version?}`) связывает сессию с задачей:

- если карточки сессии нет, она создаётся (`status=active`), `agent_id` для неё
  берётся из тела, а при отсутствии — из `task.assignee_agent`; `title` — из
  тела; `created_session=true`;
- если связь уже есть с той же ролью — no-op: `created=false, changed=false`
  (если карточка только что создана — `created_session=true`, но версия
  задачи не меняется);
- новая связь: `role` по умолчанию `primary`; при `primary` прежняя
  `primary`-связь этой задачи становится `supporting`; `created=true`,
  `changed=true`, версия задачи +1, событие `session_linked`
  (`data={episode_id, role, created_session}`);
- смена роли существующей связи: `created=false`, `changed=true`, новая
  `primary` вытесняет прежнюю, версия +1, событие `session_linked`
  (`data={episode_id, role, changed:true}`).

У задачи не больше одной `primary`-сессии (это гарантирует частичный
уникальный индекс `ux_work_task_session_primary`); `supporting`-сессий может
быть много. Возврат: `{task, session, role, created_session, created, changed}`.
Если сессия уже существует, переданные `agent_id`/`title` игнорируются
(карточка не обновляется). Ответ `task` детальный, с актуальными `sessions`.
Архивная задача — `409 task is archived`.

`DELETE /work/tasks/{id}/sessions/{episode_id}` (query/`If-Match` `version`)
удаляет только связь; карточка сессии остаётся, её статус не меняется. Версия
задачи +1, событие `session_unlinked`
(`data={episode_id, role}`), ответ `{task, deleted:true}`. Нет связи — `404`.
Удаление `primary` не назначает новую `primary`; задача может остаться без
основной сессии.

Фильтры задач `episode_id` и `agent_id` используют связи и карточки сессий:
`episode_id` находит задачи, привязанные к этой сессии; `agent_id` — задачи,
где агент указан исполнителем, в `claimed_by` или в `agent_id` связанной
сессии.

## Связи с фактами

Факты не дублируются в задачах: `work_fact_link` хранит только `fact_id` и
ссылку на задачу (`task_id`) **или** событие (`event_id`), ровно одну из двух.
При выдаче сервер читает актуальные `topic`, `kind`, `text`, `archived` из
`facts` того же store (JOIN), поэтому в ответе всегда текущий текст. Связь
можно установить с любым существующим фактом, в том числе архивным (в ответе
`archived=true`); факт из другого store не найден (`404 fact not found`).
Ссылки на несуществующую задачу/событие — `404 task not found`/`event not
found`. Повторная привязка идемпотентна (`created=false`).

- `GET/POST /work/tasks/{id}/facts` — список и привязка факта к задаче;
  элемент списка: `fact_id, topic, kind, text, archived, created_at,
  created_by`. Ответ привязки: `{fact:{id,topic,kind,text,archived}, created,
  link:{id, task_id, fact_id, created_at, created_by}}`.
- `GET/POST /work/events/{event_id}/facts` — то же для события; в `link` вместо
  `task_id` будет `event_id`.
- `DELETE .../facts/{fact_id}` — физически удаляет строку связи, ответ
  `{deleted:true, fact_id}`; нет связи — `404 fact link not found`. Удаление
  связи не меняет версию задачи, не пишет событие и не трогает сам факт.
  Список фактов архивной задачи читается, но привязать новый факт к архивной
  задаче нельзя (`409 task is archived`); отвязка архивную задачу не
  проверяет.
- `GET /work/tasks/{id}` содержит `facts` (ссылки задачи), `GET
  /work/events/{id}` — `facts` события. Отдельных эндпоинтов у фактов для
  «обратного» просмотра задач нет.

Автоматического создания summary-факта или заметки при завершении задачи нет:
если нужна сводка, её создают явным `/remember` и затем связывают. В
PostgreSQL `work_fact_link.fact_id` — FK на `facts(id)` с `ON DELETE CASCADE`.
В SQLite FK не объявлены, но триггер `facts_work_link_ad` (`AFTER DELETE ON
facts`) удаляет связи так же, как каскад: после физического удаления факта
(`/forget`, `/source/forget`, `/dedupe`) `GET .../facts` и `stats.fact_links`
его связей уже не видят.

`GET /work/stats` возвращает сводку:
`{tasks:{by_status:{…}, open, archived, ready}, projects:{by_status:{…}},
sessions:{by_status:{…}}, events, fact_links}`. `tasks.by_status` и `open`
считают неархивные задачи (в том числе задачи архивных проектов), `archived` —
все архивные задачи, `ready` — число готовых задач (как `/work/ready`, только
активные проекты); `events` — все события, `fact_links` — число строк связей.

## REST `/work/*`

Все успешные ответы — `200` и содержат `ok:true`. Токен обязателен на всех
маршрутах (см. «Права и акторы»); ниже «read» и «write» — требуемый скоуп.
Параметры пути `{task_id}`, `{event_id}`, `{fact_id}` — целые; `{project_key}`
и `{episode_id}` — строки, проверяемые сервисом.

### Проекты

| Метод и путь | Права | Параметры / тело | Ответ |
|---|---|---|---|
| `GET /work/projects` | read | `status?` (`active`/`archived`), `include_archived?`, `limit?` 1…200 (50), `offset?` | `{ok, items, total, limit, offset, has_more}` |
| `POST /work/projects` | write | `{key, name?, description?}` | `{ok, project}` |
| `GET /work/projects/{project_key}` | read | — | `{ok, project}` + `task_counts`, `open_tasks` |
| `PATCH /work/projects/{project_key}` | write; смена `status` — владелец/admin | `{name?, description?, status?}` | `{ok, project}` |
| `DELETE /work/projects/{project_key}` | write; владелец/admin (кроме no-op) | — | `{ok, project}`; архивный проект |
| `GET /work/projects/{project_key}/events` | read | `kind?`, `actor_id?`, `limit?` 1…500 (100), `before_id?`, `order?` | `{ok, items, total, limit, has_more}` |

### Задачи

| Метод и путь | Права | Параметры / тело | Ответ |
|---|---|---|---|
| `GET /work/tasks` | read | `project?`, `project_id?`, `status?`, `kind?`, `assignee_agent?`, `agent_id?`, `owner_profile_slug?`, `episode_id?`, `parent_id?`, `ready?`, `blocked?`, `include_archived?`, `limit?` 1…200, `offset?`, `order?` (`id`/`ready`) | `{ok, items, total, limit, offset, has_more}` |
| `POST /work/tasks` | write | `{project?/project_id?, parent_id?, kind?, title, description?, acceptance?, status?, priority?, stage?, owner_profile_slug?, assignee_agent?, progress_current?, progress_total?}` | `{ok, task}` |
| `GET /work/ready` | read | `project?`, `kind?`, `assignee_agent?`, `agent_id?`, `owner_profile_slug?`, `episode_id?`, `parent_id?`, `limit?`, `offset?` | `{ok, items, total, limit, offset, has_more}` |
| `GET /work/tasks/{task_id}` | read | — | `{ok, task}` (детально) |
| `PATCH /work/tasks/{task_id}` | write | изменяемые поля + `version?`/`If-Match` | `{ok, task, changed}` |
| `DELETE /work/tasks/{task_id}` | write; владелец/admin (кроме no-op) | `version?`/`If-Match` | `{ok, task, archived, changed}` |
| `POST /work/tasks/{task_id}/restore` | write; владелец/admin (кроме no-op) | `{version?}`/`If-Match` (тело необязательно) | `{ok, task, archived, changed}` |
| `POST /work/tasks/{task_id}/claim` | write; `force` — admin | `{agent?, ttl_seconds?, force?, version?}` (тело необязательно) | `{ok, task, claim}` |
| `POST /work/tasks/{task_id}/release` | write; `force` — admin | `{agent?, force?, version?}` (тело необязательно) | `{ok, task, released, changed}` |
| `GET /work/tasks/{task_id}/events` | read | `limit?` 1…500, `before_id?`, `order?`, `kind?`, `actor_id?` | `{ok, items, total, limit, has_more}` |
| `POST /work/tasks/{task_id}/events` | write | `{kind, body?, data?, episode_id?, version?}` | `{ok, task, event, duplicate}` |

### Зависимости

| Метод и путь | Права | Параметры / тело | Ответ |
|---|---|---|---|
| `GET /work/tasks/{task_id}/dependencies` | read | — | `{ok, items, incoming, blocked_by}` |
| `POST /work/tasks/{task_id}/dependencies` | write | `{depends_on? / depends_on_id?, relation?}` (`relation` по умолчанию `blocks`) | `{ok, task, dependency, created}` |
| `DELETE /work/tasks/{task_id}/dependencies/{depends_on_id}` | write | `relation?` (по умолчанию `blocks`) | `{ok, task, dependency, unblocked}` |

### Сессии задачи

| Метод и путь | Права | Параметры / тело | Ответ |
|---|---|---|---|
| `GET /work/tasks/{task_id}/sessions` | read | — | `{ok, items, total}` |
| `POST /work/tasks/{task_id}/sessions` | write | `{episode_id, role?, agent_id?, title?, version?}` | `{ok, task, session, role, created_session, created, changed}` |
| `DELETE /work/tasks/{task_id}/sessions/{episode_id}` | write | `version?`/`If-Match` | `{ok, task, deleted:true}` |

### Факты задачи

| Метод и путь | Права | Параметры / тело | Ответ |
|---|---|---|---|
| `GET /work/tasks/{task_id}/facts` | read | — | `{ok, items, total}` |
| `POST /work/tasks/{task_id}/facts` | write | `{fact_id}` | `{ok, fact, created, link}` |
| `DELETE /work/tasks/{task_id}/facts/{fact_id}` | write | — | `{ok, deleted:true, fact_id}` |

### Сессии

| Метод и путь | Права | Параметры / тело | Ответ |
|---|---|---|---|
| `GET /work/sessions` | read | `agent_id?`, `status?`, `limit?` 1…200 (50), `offset?` | `{ok, items, total, limit, offset, has_more}` |
| `POST /work/sessions` | write | `{episode_id, agent_id?, title?, status?}` | `{ok, session, created}` |
| `GET /work/sessions/{episode_id}` | read | — | `{ok, session}` + `tasks` |
| `PATCH /work/sessions/{episode_id}` | write | `{agent_id?, title?, status?}` | `{ok, session, changed}` |

### События и факты событий

| Метод и путь | Права | Параметры / тело | Ответ |
|---|---|---|---|
| `GET /work/events` | read | `task_id?`, `project?`, `project_id?`, `episode_id?`, `kind?`, `actor_id?`, `limit?` 1…500 (100), `before_id?`, `order?` | `{ok, items, total, limit, has_more}` |
| `GET /work/events/{event_id}` | read | — | `{ok, event}` + `facts` |
| `GET /work/events/{event_id}/facts` | read | — | `{ok, items, total}` |
| `POST /work/events/{event_id}/facts` | write | `{fact_id}` | `{ok, fact, created, link}` |
| `DELETE /work/events/{event_id}/facts/{fact_id}` | write | — | `{ok, deleted:true, fact_id}` |
| `GET /work/stats` | read | — | `{ok, tasks, projects, sessions, events, fact_links}` |

## Ответы и ошибки

Успешный ответ — JSON-объект с `"ok": true` и полезной нагрузкой (см.
таблицы). Ошибки — стандартный `{"detail": "текст"}`; ошибки валидации
FastAPI/Pydantic — `422` со списком в `detail`. У моделей запросов
`extra="forbid"`: неизвестное поле в теле даёт `422`. Ограничения полей
(`title` до 300, `priority` 0…100, `ttl_seconds` 30…604800, `limit` 1…200/500
и т. п.) проверяются Pydantic и дают `422`; семантические проверки сервиса
(`work.py`) дают `400`/`403`/`404`/`409` с текстовым `detail`.

| Код | Когда (примеры `detail`) |
|---|---|
| `400` | недопустимый ключ/агент/профиль/`episode_id`, неверный enum, `project (key) or project_id is required`, `project and project_id refer to different projects`, `parent cycle`, `task cannot be its own parent`, `dependency cycle`, `task cannot depend on itself`, `new task status must be one of: pending, active, paused`, `progress_total must be > 0 when progress_current > 0`, `progress_current must be <= progress_total`, `event needs body or data`, `progress event needs data.current`, `If-Match must be a task version (positive integer)`, `version and If-Match disagree` |
| `401` | нет/неверный/отозванный токен: `invalid or missing token`; cookie без токена к `/work/*` не допускается |
| `403` | нет скоупа (`token scope 'read' required`, `token scope 'write' required`), не владелец и не admin (`only the task owner or an admin can archive a task`, `only the task owner or an admin can restore a task`, `only the project owner or an admin can change project status`), `force` без admin (`only an administrator can force a claim`, `only an administrator can force a release`) |
| `404` | `project not found`, `task not found`, `parent task not found`, `dependency not found`, `session not found`, `session link not found`, `event not found`, `fact not found`, `fact link not found` |
| `409` | `project already exists`, `project is archived`, `project has N open task(s); close or archive them first`, `task is archived`, `task is closed`, `task is not claimable in status 'paused'`, `task is blocked by task(s): …`, `task is still blocked by task(s): …`, `task is already claimed by … until …`, `task is claimed by …`, `task is cancelled; reopen it first`, `task is already done; reopen it before cancelling`, `task is not closed`, `task is not blocked`, `parent task is archived`, `dependency task is archived`, `version conflict: expected N, current M`, `version conflict: task was modified concurrently` |
| `422` | ошибки схемы запроса: отсутствие обязательного поля, неверный тип, переполнение длины, лишнее поле, `ttl_seconds` вне 30…604800, `priority` вне 0…100, `limit` вне диапазона, `before_id` < 1, `order` не из `id|ready`, `project_id` < 1 и т. п. |

## MCP-инструменты

`server/anamnesis_mcp.py` предоставляет пять инструментов этапа 4. Все они
ходят в тот же store, что и память (в команде — через `ANAMNESIS_TEAM`), с
тем же токеном и теми же проверками прав/ошибок, что REST:

| Инструмент | Аргументы | Что делает |
|---|---|---|
| `work_ready` | `project?`, `kind?`, `assignee_agent?`, `agent_id?`, `owner_profile_slug?`, `episode_id?`, `parent_id?`, `limit?`, `offset?` | `GET /work/ready` — готовые задачи; пустые строковые фильтры не отправляются |
| `work_create` | `title` (обязателен), `project?`/`project_id?`, `parent_id?`, `kind?`, `description?`, `acceptance?`, `status?`, `priority?`, `stage?`, `owner_profile_slug?`, `assignee_agent?`, `progress_current?`, `progress_total?` | `POST /work/tasks`; пустой `title` отклоняется на клиенте |
| `work_update` | `task_id` (обязателен), `version?`, `parent_id?` (null отвязывает), `kind?`, `title?`, `description?`, `acceptance?`, `status?`, `priority?`, `stage?`, `owner_profile_slug?`, `assignee_agent?`, `progress_current?`, `progress_total?` | `PATCH /work/tasks/{id}`; без единого поля — ошибка клиента |
| `work_checkpoint` | `task_id` (обязателен), `kind?` (`checkpoint` по умолчанию, `progress`), `body?`, `data?` (объект), `current?`, `total?`, `episode_id?`, `version?` | `POST /work/tasks/{id}/events`; `current`/`total` добавляются в `data`, `kind` — в тело |
| `work_link_session` | `task_id`, `episode_id` (обязательны), `role?` (`primary`/`supporting`), `agent_id?`, `title?`, `version?` | `POST /work/tasks/{id}/sessions`; создаёт карточку сессии, если её нет |

Ограничения MCP: нет инструментов для claim/release, архивных операций,
зависимостей, просмотра сессий и связей с фактами — для них используйте REST
или SDK. Схема `work_create` перечисляет все шесть статусов, но сервер при
создании принимает только `pending`/`active`/`paused`; `blocked`/`done`/
`cancelled` вернут `400`. `work_checkpoint` с `kind=progress` без
`current`/`total` (в `data` или аргументах) также вернёт `400`.

## Python и JavaScript SDK

SDK повторяют REST; аргументы и форма ответа совпадают с HTTP (например,
`work_project_update(key, **fields)` отправляет только переданные поля). В JS
имена методов — `camelCase`, и для всех них добавлены `snake_case`-алиасы
(`work_stats` → `workStats` и т. п.). Полные сигнатуры — в
[`sdk/README.md`](../sdk/README.md).

| Python | JavaScript | REST |
|---|---|---|
| `work_stats()` | `workStats()` | `GET /work/stats` |
| `work_projects(status="", include_archived=False, limit=50, offset=0)` | `workProjects(options)` | `GET /work/projects` |
| `work_project_create(key, name="", description="")` | `workProjectCreate(key, name, description)` | `POST /work/projects` |
| `work_project(key)` | `workProject(key)` | `GET /work/projects/{key}` |
| `work_project_update(key, **fields)` | `workProjectUpdate(key, fields)` | `PATCH /work/projects/{key}` |
| `work_project_archive(key)` | `workProjectArchive(key)` | `DELETE /work/projects/{key}` |
| `work_project_events(key, kind="", actor_id="", limit=100, before_id=None, order="desc")` | `workProjectEvents(key, options)` | `GET /work/projects/{key}/events` |
| `work_ready(...)` | `workReady(options)` | `GET /work/ready` |
| `work_tasks(...)` | `workTasks(options)` | `GET /work/tasks` |
| `work_task_create(title, project="", *, project_id=None, **fields)` | `workTaskCreate(input)` | `POST /work/tasks` |
| `work_task(task_id)` | `workTask(taskId)` | `GET /work/tasks/{id}` |
| `work_task_update(task_id, **fields)` | `workTaskUpdate(taskId, fields)` | `PATCH /work/tasks/{id}` |
| `work_task_archive(task_id, version=None)` | `workTaskArchive(taskId, version)` | `DELETE /work/tasks/{id}?version=` |
| `work_task_restore(task_id, version=None)` | `workTaskRestore(taskId, version)` | `POST /work/tasks/{id}/restore` |
| `work_claim(task_id, agent="", ttl_seconds=None, force=False, version=None)` | `workClaim(taskId, options)` | `POST /work/tasks/{id}/claim` |
| `work_release(task_id, agent="", force=False, version=None)` | `workRelease(taskId, options)` | `POST /work/tasks/{id}/release` |
| `work_events(...)` | `workEvents(options)` | `GET /work/events` |
| `work_event(event_id)` | `workEvent(eventId)` | `GET /work/events/{id}` |
| `work_task_events(task_id, kind="", actor_id="", limit=100, before_id=None, order="desc")` | `workTaskEvents(taskId, options)` | `GET /work/tasks/{id}/events` |
| `work_task_event_add(task_id, kind, body="", data=None, episode_id="", version=None)` | `workTaskEventAdd(taskId, kindOrEvent, options)` | `POST /work/tasks/{id}/events` |
| `work_checkpoint(task_id, kind="checkpoint", body="", data=None, episode_id="", version=None)` | `workCheckpoint(taskId, options)` | то же событие `checkpoint`/`progress` |
| `work_dependencies(task_id)` | `workDependencies(taskId)` | `GET /work/tasks/{id}/dependencies` |
| `work_dependency_add(task_id, depends_on, relation="blocks")` | `workDependencyAdd(taskId, dependsOn, relation)` | `POST /work/tasks/{id}/dependencies` |
| `work_dependency_remove(task_id, depends_on_id, relation="blocks")` | `workDependencyRemove(taskId, dependsOnId, relation)` | `DELETE /work/tasks/{id}/dependencies/{depends_on_id}?relation=` |
| `work_task_sessions(task_id)` | `workTaskSessions(taskId)` | `GET /work/tasks/{id}/sessions` |
| `work_link_session(task_id, episode_id, role="primary", agent_id="", title="", version=None)` | `workLinkSession(taskId, episodeId, options)` | `POST /work/tasks/{id}/sessions` |
| `work_unlink_session(task_id, episode_id, version=None)` | `workUnlinkSession(taskId, episodeId, version)` | `DELETE /work/tasks/{id}/sessions/{episode_id}` |
| `work_task_facts(task_id)` | `workTaskFacts(taskId)` | `GET /work/tasks/{id}/facts` |
| `work_task_fact_link(task_id, fact_id)` | `workTaskFactLink(taskId, factId)` | `POST /work/tasks/{id}/facts` |
| `work_task_fact_unlink(task_id, fact_id)` | `workTaskFactUnlink(taskId, factId)` | `DELETE /work/tasks/{id}/facts/{fact_id}` |
| `work_sessions(agent_id="", status="", limit=50, offset=0)` | `workSessions(options)` | `GET /work/sessions` |
| `work_session_create(episode_id, agent_id="", title="", status="active")` | `workSessionCreate(episodeId, options)` | `POST /work/sessions` |
| `work_session(episode_id)` | `workSession(episodeId)` | `GET /work/sessions/{episode_id}` |
| `work_session_update(episode_id, **fields)` | `workSessionUpdate(episodeId, fields)` | `PATCH /work/sessions/{episode_id}` |
| `work_event_facts(event_id)` | `workEventFacts(eventId)` | `GET /work/events/{id}/facts` |
| `work_event_fact_link(event_id, fact_id)` | `workEventFactLink(eventId, factId)` | `POST /work/events/{id}/facts` |
| `work_event_fact_unlink(event_id, fact_id)` | `workEventFactUnlink(eventId, factId)` | `DELETE /work/events/{id}/facts/{fact_id}` |

JS-опции принимают `camelCase` (`projectId`, `assigneeAgent`, `beforeId`,
`ttlSeconds`, `episodeId`, `includeArchived`, …) и `snake_case`; `workTaskCreate`
требует `title` и бросает `TypeError` без него; `workTaskEventAdd` принимает
либо `(taskId, kind, options)`, либо `(taskId, {kind, ...})`. Python
`work_task_create` требует `title` позиционно, остальные поля передаются
именованно. `work_checkpoint` в обоих SDK — тонкая обёртка над добавлением
события `checkpoint`/`progress` (`data` можно передать с `current`/`total`).

## Пример

```bash
BASE="$ANAMNESIS_URL"
H=(-H "X-Context-Token: $ANAMNESIS_TOKEN" -H 'Content-Type: application/json')

# проект и задача
curl -s "${H[@]}" -X POST "$BASE/work/projects" \
  -d '{"key":"release","name":"Релиз 0.3"}'
curl -s "${H[@]}" -X POST "$BASE/work/tasks" \
  -d '{"project":"release","title":"Проверить миграцию v5","kind":"task"}'

# взять в работу на час и записать чекпоинт
curl -s "${H[@]}" -X POST "$BASE/work/tasks/1/claim" \
  -d '{"agent":"worker-1","ttl_seconds":3600}'
curl -s "${H[@]}" -X POST "$BASE/work/tasks/1/events" \
  -d '{"kind":"checkpoint","body":"Схема проверена","data":{"current":1,"total":2}}'

# привязать факт и закрыть задачу (с проверкой версии)
curl -s "${H[@]}" -X POST "$BASE/work/tasks/1/facts" -d '{"fact_id":42}'
curl -s "${H[@]}" -X PATCH "$BASE/work/tasks/1" \
  -d '{"status":"done","version":3}'

# лента проекта
curl -s -G "$BASE/work/events" "${H[@]:0:2}" \
  --data-urlencode 'project=release' --data-urlencode 'order=asc'
```

## Ограничения

- **UI только на этапе 5.** HTML/JS-страниц `/ui` для задач нет; `/work/*` —
  token-only API. Актор `account` в резолвере подготовлен для будущего
  `/ui/api`, но публичный `/work/*` cookie-сессию не принимает.
- **Нет автоматического извлечения задач из чата** и интеграции с DSH-хуком /
  `session_ingest`: карточки сессий, задачи и события создаются только явным
  запросом с явным актором. Задач «из воздуха» сервер не придумывает.
- **Факты не дублируются** в задачах и не создаются автоматически при
  завершении; `work_fact_link` — только ссылки. Обратного индекса «какие
  задачи ссылаются на факт» в API нет.
- **Нет физического удаления** проектов и задач: только архивация
  (`archived_at`/`status='archived'`). События append-only, удаления через API
  нет; удалить можно только рёбра зависимостей и связи (сессии/факты).
  Сессии не удаляются, а переводятся в `ended`/`paused`.
- **Нет спринтов, Гантта, бюджетов, настраиваемых workflow, артефактов и
  вложений.** `artifact`, `report`, `review_requested` — только виды записей
  журнала; уведомлений и ревью-очереди нет. Комментарии — события
  `commented`. Цель — `kind=goal`, отдельной сущности goals нет.
- **TTL claim ленивый**: фонового снятия истёкших claim и автозакрытия
  сессий нет. Срок проверяется при чтении/claim/release.
- **Нет гранулярного ACL** внутри store: роли действуют на весь store; поля
  `assignee_agent`, `owner_profile_slug` и `claimed_by` — метки, а не права.
  «Владелец» для архива/статуса проекта — создатель записи (`created_by`), а
  не профиль.
- **MCP покрывает не всё:** есть только `work_ready`, `work_create`,
  `work_update`, `work_checkpoint`, `work_link_session`; claim/release,
  зависимости, архив и факты — через REST/SDK.
- **Версионирование только у задач**: у проектов, сессий и связей нет
  `version`/`If-Match`; у некоторых операций с задачей (см. выше) версия не
  растёт. `ETag` не выставляется.
- **Блокировка и `ready` — вычисляемые**, а не хранимые: статус `blocked`
  (явный) и `blocked=true` (зависимости) — разные вещи; архивация родителя не
  меняет `parent_id` детей.
- **SQLite и PostgreSQL различаются по FK**: в PostgreSQL связи с задачами,
  сессиями и фактами удаляются каскадом; в SQLite FK не объявлены, но
  физическое удаление факта через `/forget`/`/source/forget`/`/dedupe`
  удаляет его `work_fact_link` триггером `facts_work_link_ad` (задачи,
  сессии и события через API физически не удаляются). Выдача по связям в
  обоих случаях читает только существующие факты.
- **Данные трекера не попадают в `/recall`, FTS, векторы, граф, MemFS,
  `/doctor` и `/health`**; для сводки есть `GET /work/stats`. Бэкап — общий
  бэкап store (SQLite-файл/файлы или `pg_dump`), отдельных команд архивации
  нет.
