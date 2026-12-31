# Обновление версии на сервере

Практическая процедура обновления Anamnesis на существующем сервере.
Production-бэкенд — **PostgreSQL 16 + pgvector**; SQLite остаётся режимом по
умолчанию и путём отката. Команды ниже приведены для типовой службы
`anamnesis` из `deploy/anamnesis.service`; подставьте свои пути, имя контейнера и
сервиса, если они отличаются.

Перед обновлением убедитесь, что:

- рабочее дерево чистое, тесты зелёные, а нужный коммит уже в `main`;
- на сервере достаточно места под дамп базы (минимум 2× размера БД);
- вы понимаете, какую версию кода заменяете, и сохранили её для отката.

## 1. Зафиксировать версию и сделать бэкап PostgreSQL

Для PostgreSQL-контура:

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
DUMP=/srv/anamnesis/backups/anamnesis-pg-$STAMP.dump

docker exec anamnesis-pg pg_dump -U anamnesis -d anamnesis -Fc > "$DUMP"
test -s "$DUMP"
docker exec -i anamnesis-pg pg_restore --list < "$DUMP" | wc -l
sha256sum "$DUMP" > "$DUMP.sha256"
```

Имя контейнера `anamnesis-pg`, пользователь `anamnesis` и база `anamnesis` —
пример; возьмите значения из своего `deploy/postgres.compose.yml` и
`/etc/anamnesis/anamnesis.env`. Дамп в формате `-Fc` включает все схемы, включая
`tenant_*`, в том числе store-схемы `tenant_u_*` и `tenant_t_*`.
`pg_restore --list` должен показать непустой список записей (TOC).

Для SQLite-режима используйте согласованный снимок через `Connection.backup`
или `sqlite3 .backup`, а не копирование живого WAL-файла:

```bash
sqlite3 /srv/anamnesis/context.db ".backup '/srv/anamnesis/backups/context-$STAMP.db'"
```

Проверьте снимок через `PRAGMA quick_check` и сравните число фактов источника
и копии. Секреты и DSN с паролем в дамп не печатайте.

## 2. Сохранить старый код и установить новый

```bash
cd ~/anamnesis                     # каталог репозитория; подставьте свой
git status --short                 # должно быть пусто
git rev-parse --short HEAD

CODE_BACKUP=/srv/anamnesis/backups/code-pre-deploy-$STAMP
mkdir -p "$CODE_BACKUP"
for f in /opt/anamnesis/anamnesis.py /opt/anamnesis/anamnesis_mcp.py \
         /opt/anamnesis/pg_store.py /opt/anamnesis/session_ingest.py \
         /opt/anamnesis/code_understanding.py /opt/anamnesis/llm_consolidator.py \
         /opt/anamnesis/memfs.py /opt/anamnesis/auth.py /opt/anamnesis/work.py \
         /opt/anamnesis/auth_oidc.py; do
  [ -f "$f" ] && cp -p "$f" "$CODE_BACKUP/"
done

STAGE=/tmp/anamnesis-stage-$STAMP
mkdir -p "$STAGE"
cp -a server/*.py "$STAGE/"
/opt/anamnesis/.venv/bin/python -m py_compile "$STAGE"/*.py

for f in "$STAGE"/*.py; do
  install -m 664 "$f" "/opt/anamnesis/$(basename "$f")"
done
cmp /opt/anamnesis/anamnesis.py "$PWD/server/anamnesis.py"
```

Почему копируются все `server/*.py`: служба запускается с
`WorkingDirectory=/opt/anamnesis` и импортирует `pg_store`, `code_understanding`,
`llm_consolidator`, `memfs`, `session_ingest`, `auth` и `auth_oidc` как соседние
модули, а `anamnesis.py` этапа 4 дополнительно импортирует `work` (REST
`/work/*` и логика трекера). Одной подмены `anamnesis.py` недостаточно.
Скопируйте и
`anamnesis_mcp.py`, если на сервере используется MCP-сервер.

Для локального входа этапа 3 установите зависимость в venv службы (она уже
входит в `requirements.txt` как `argon2-cffi>=25.1.0`, а `requirements-auth.txt`
фиксирует проверенные версии `argon2-cffi` и транзитивных пакетов):

```bash
/opt/anamnesis/.venv/bin/pip install -r requirements-auth.txt
/opt/anamnesis/.venv/bin/python -c "import argon2; print(argon2.__version__)"
```

Проверяйте импорт тем же интерпретатором, которым запускается служба. Если
пакет установлен в отдельный каталог, пробросьте его через `PYTHONPATH` в
окружении службы; не подменяйте venv.

## 3. Рестарт

Сначала убедитесь, что фоновая очередь пуста, а затем перезапустите службу.
`anamnesis.service` обычно настроен с `Restart=always`: достаточно убить
MainPID. Не используйте `pkill -f anamnesis` или `pkill -f uvicorn` — шаблон
может задеть другие процессы.

```bash
TOKEN=$(sed -n 's/^ANAMNESIS_TOKEN=//p' /etc/anamnesis/anamnesis.env | tail -1 | tr -d '"')
curl -s -H "X-Context-Token: $TOKEN" localhost:8090/ingest/stats

OLD=$(systemctl show -p MainPID --value anamnesis)
echo "old_pid=$OLD"
kill "$OLD"

for i in $(seq 1 120); do
  sleep 2
  NEW=$(systemctl show -p MainPID --value anamnesis 2>/dev/null || echo 0)
  if [ "$NEW" != "$OLD" ] && [ "$NEW" != "0" ] && curl -sf -m 2 localhost:8090/health >/dev/null; then
    echo "up after ~$((i*2))s, new_pid=$NEW"
    break
  fi
done
systemctl is-active anamnesis
```

Первый старт после крупного обновления может занять время: создаются новые
таблицы и пересобирается `fact_search.document`. Дождитесь, пока `/health` не
начнёт отвечать; не запускайте второй процесс на той же базе и не делайте
повторный `kill`, пока идёт миграция.

Если включаете веб-вход (`ANAMNESIS_UI=1`), сначала создайте локального
администратора или настройте OIDC (раздел 8): с `ANAMNESIS_UI=1` и без единого
способа входа служба намеренно не стартует.

Если служба не поднялась, смотрите журнал:

```bash
journalctl -u anamnesis --since '-5 min' --no-pager | tail -100
```

## 4. Проверки после старта

```bash
curl -s localhost:8090/health
curl -s -H "X-Context-Token: $TOKEN" localhost:8090/platform/whoami
curl -s -H "X-Context-Token: $TOKEN" localhost:8090/platform/teams
curl -s -G -H "X-Context-Token: $TOKEN" \
  --data-urlencode 'q=Anamnesis' --data-urlencode 'limit=1' \
  --data-urlencode 'track_hits=false' localhost:8090/recall
```

Ожидания:

| Проверка | Что должно быть |
|---|---|
| `/health` | `ok: true`, `facts` не меньше значения до обновления, `vec_orphans: 0`, `vec_error` пуст |
| `/health` | `embed_model` совпадает с `embed_model_stored`, `embed_mismatch: false` |
| `/health` | `ui_enabled` отражает `ANAMNESIS_UI`; `auth.local`, `auth.oidc`, `auth.oidc_provider`, `auth.break_glass` — фактическую настройку входа (без имён аккаунтов и секретов) |
| `/platform/whoami` | прежние поля плюс `profile`, `team`, `space`, `store`, `token_role`, `teams` |
| `/platform/teams` | `ok: true`, список команд (для root допустим пустой список) |
| `/recall` | HTTP 200, есть `items` и `context` |
| PostgreSQL | есть `platform_team`, `platform_profile`, `platform_member` (с `source`), `profile_slot`, `timeline_event`, `memfs_doc`, `fact_meta`, `platform_account`, `platform_identity`, `platform_session`, `platform_auth_event`, `platform_auth_flow`, `platform_group_map`, `platform_policy`, `work_project`, `work_task`, `work_dependency`, `work_session`, `work_task_session`, `work_event`, `work_fact_link`; в `facts` есть `category`, `policy_version`, `policy_ref`, `useful_count`, `wrong_count`; `SELECT value FROM meta WHERE key='pg_search_schema'` = `4`; `SELECT value FROM meta WHERE key='pg_schema_version'` = `8` |

Полезные SQL-проверки для PostgreSQL:

```bash
docker exec anamnesis-pg psql -U anamnesis -d anamnesis -c \
  "SELECT count(*) AS facts FROM facts"
docker exec anamnesis-pg psql -U anamnesis -d anamnesis -c \
  "SELECT count(*), count(doc_len > 0) FROM fact_search"
docker exec anamnesis-pg psql -U anamnesis -d anamnesis -c \
  "SELECT value FROM meta WHERE key='pg_search_schema'"
docker exec anamnesis-pg psql -U anamnesis -d anamnesis -c \
  "SELECT value FROM meta WHERE key='pg_schema_version'"
docker exec anamnesis-pg psql -U anamnesis -d anamnesis -c \
  "SELECT count(*) FROM fact_meta"
docker exec anamnesis-pg psql -U anamnesis -d anamnesis -c \
  "SELECT count(*) FROM platform_account"
docker exec anamnesis-pg psql -U anamnesis -d anamnesis -c \
  "SELECT column_default FROM information_schema.columns WHERE table_schema='public' AND table_name='platform_member' AND column_name='source'"
docker exec anamnesis-pg psql -U anamnesis -d anamnesis -c \
  "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='facts' AND column_name IN ('category','policy_version','policy_ref') ORDER BY column_name"
```

Проверьте журнал на `Traceback` и сообщения о миграции:

```bash
journalctl -u anamnesis --since '-10 min' --no-pager \
  | grep -Ei 'миграц|Traceback|Uvicorn running|Started server'
```

## 5. Откат

Если новый код не стартует до миграции или ошибка явно связана с кодом:

```bash
# служба должна быть остановлена или перезапущена после подмены
for f in "$CODE_BACKUP"/*.py; do
  install -m 664 "$f" "/opt/anamnesis/$(basename "$f")"
done
/opt/anamnesis/.venv/bin/python -m py_compile /opt/anamnesis/anamnesis.py
OLD=$(systemctl show -p MainPID --value anamnesis); kill "$OLD"
```

Миграции Anamnesis аддитивны: старый код обычно продолжает работать после того,
как новые таблицы уже созданы. Если нужна полная откат к дампу базы, служба
должна быть остановлена; восстановление выполняется в отдельную базу или на
остановленном контуре:

```bash
docker exec -i anamnesis-pg pg_restore -U anamnesis -d anamnesis --clean --if-exists < "$DUMP"
```

Не откатывайте базу под работающим процессом. Всё, что записано после дампа,
при полном откате теряется — держите окно обновления коротким.

Схема v4 этапа 3 аддитивна: старый код после её применения обычно продолжает
работать — новые таблицы он не читает, а `platform_member.source` имеет
`DEFAULT 'manual'`, поэтому старые вставки членств проходят. Откат кода убирает
маршруты `/ui` и API входа; аккаунты, сессии и OIDC-потоки остаются в базе до
восстановления дампа или следующего обновления. Для полного отката к прежнему
состоянию восстановите дамп базы (служба должна быть остановлена).

## 6. После успешного обновления

- Запишите установленный коммит и md5/sha256 файлов: `git rev-parse --short HEAD`,
  `sha256sum /opt/anamnesis/anamnesis.py`.
- Храните дамп и копию кода до подтверждения стабильности; затем удаляйте
  старые бэкапы по принятой у вас политике хранения.
- Проверьте, что новые клиентские возможности (команды, SDK, MCP) работают на
  тестовом профиле/команде, и только после этого считайте обновление завершённым.
- Повторное обновление выполняйте с новым `STAMP`; не перезаписывайте предыдущие
  бэкапы.

## 7. Кратко для SQLite-одиночки

1. Остановите запись или снимите `.backup`.
2. Установите зависимости в интерпретатор службы: полный
   `pip install -r requirements.txt` или для этапа 3
   `pip install -r requirements-auth.txt` (argon2-cffi).
3. Скопируйте `server/*.py` (включая `auth.py` и `auth_oidc.py`) в каталог,
   откуда запускается uvicorn (плоско).
4. Проверьте `py_compile`, перезапустите процесс и дождитесь `/health`.
5. Проверьте `/health`, `/recall` и `/platform/whoami`.
6. Если нужен веб-вход, задайте `ANAMNESIS_UI=1`, создайте локального
   администратора или настройте OIDC (раздел 8) и перезапустите службу.
7. Откат — вернуть сохранённые `.py` и, при необходимости, снимок базы.

## 8. Этап 3: аккаунты, вход и схема v4

Порядок включения локальных аккаунтов и OIDC после обновления кода
(разделы 1–5). Процедуру стоит сначала проверить на копии рабочего контура;
бэкап и окно обслуживания обязательны.

### 8.1. Зависимость

Локальный вход использует Argon2id из `argon2-cffi`. Пакет уже в
`requirements.txt` (`argon2-cffi>=25.1.0`); установите его в интерпретатор
службы и проверьте импорт:

```bash
/opt/anamnesis/.venv/bin/pip install -r requirements-auth.txt
/opt/anamnesis/.venv/bin/python -c "import argon2; print(argon2.__version__)"
```

`requirements-auth.txt` фиксирует проверенные версии `argon2-cffi` и
транзитивных пакетов. Без пакета локальный парольный вход недоступен, а
`ANAMNESIS_UI=1` при наличии парольных аккаунтов не стартует. Устанавливайте
пакет до `bootstrap` и включения UI.

### 8.2. Схема

SQLite: при старте `init_db()`/`_migrate()` создаёт таблицы входа из `SCHEMA`
(`IF NOT EXISTS`) и добавляет `platform_member.source`, если колонки ещё нет.
Отдельная команда миграции не нужна. PostgreSQL: `init_pg` применяет миграцию
v4 (на этапе 3 `PG_SCHEMA_VERSION = 4`; после этапов 4–7 и P1 поиска
текущая — 8, см. разделы 9–12) к `public` при старте; схемы `tenant_*` получают её
при первом обращении к store. Миграция идемпотентна и сохраняет данные; старые
членства получают `source='manual'`. Сделайте `pg_dump`/`.backup` (раздел 1) до
старта нового кода. Подробности — [postgres.md](postgres.md) и
[storage.md](storage.md).

### 8.3. Локальный администратор

Команды выполняйте из каталога репозитория интерпретатором службы с теми же
`ANAMNESIS_*`, что у сервиса (backend, DSN или путь SQLite). Удобно указать
файл окружения:

```bash
cd ~/anamnesis
export ANAMNESIS_ENV_FILE=/etc/anamnesis/anamnesis.env
/opt/anamnesis/.venv/bin/python scripts/auth_admin.py bootstrap --username admin
```

`bootstrap` создаёт локальный root-аккаунт, личный профиль и его store, пишет
аудит `account_create` и `root_grant`. Если root уже существует, команда
отказывается работать без `--force`. Пароль можно передать через `--password`
(виден в списке процессов), через `--password-stdin` или ввести интерактивно;
без терминала и без этих флагов скрипт сгенерирует случайный пароль и напечатает
его один раз. Остальные команды (`account create/list/passwd/disable/enable`,
`root grant/revoke`, `identity link/unlink`, `sessions list/revoke`) и флаги
описаны в [ops.md](ops.md#аутентификация-аккаунты-и-oidc-этап-3).

### 8.4. OIDC/Authentik (по желанию)

Для входа через Authentik задайте в env-файле четыре обязательные переменные
(все одновременно) и зарегистрируйте redirect URI в провайдере:

```dotenv
ANAMNESIS_OIDC_ISSUER=https://id.example.com/application/o/anamnesis/
ANAMNESIS_OIDC_CLIENT_ID=CHANGE_ME
ANAMNESIS_OIDC_CLIENT_SECRET=CHANGE_ME
ANAMNESIS_OIDC_REDIRECT_URI=https://anamnesis.example.com/ui/auth/oidc/callback
```

`ISSUER` и `REDIRECT_URI` должны быть `https` (открытый `http` допускается
только для loopback); issuer из discovery должен совпадать с заданным.
Необязательные переменные и значения по умолчанию: `PROVIDER=authentik`,
`SCOPES="openid profile email"` (обязательно с `openid`), `TIMEOUT=10`,
`AUTO_CREATE=0`, `ALLOWED_DOMAINS`/`ALLOWED_GROUPS` пустые, `LINK_EMAIL=0`,
`FLOW_TTL=600`. `AUTO_CREATE=1` требует `ALLOWED_DOMAINS` и/или
`ALLOWED_GROUPS`; если заданы оба ограничения, нужны оба условия, а домен
проверяется только по подтверждённому email. Правила «группа IdP → команда,
роль, root» задаются через `/platform/group-map` root-токеном; ручные членства
и локальный root синхронизация не перезаписывает. Полный контракт —
[auth.md](auth.md), [ops.md](ops.md) и [teamwork.md](teamwork.md).

### 8.5. Включение и проверка

1. Для локального входа выполните `bootstrap` (8.3); для OIDC настройте
   переменные (8.4). Оставьте `ANAMNESIS_TOKEN`, если публичным API-клиентам
   нужен токен: он же служит break-glass root-токеном для админ-API.
2. Добавьте в env-файл `ANAMNESIS_UI=1` (и при необходимости остальные
   `ANAMNESIS_AUTH_*`/`ANAMNESIS_OIDC_*`) и перезапустите службу (раздел 3).
   При `ANAMNESIS_UI=0` маршруты `/ui` отвечают `404`, и вход не включается.
3. Проверьте ответы:

   ```bash
   curl -s localhost:8090/health
   curl -s localhost:8090/ui/auth/methods
   ```

   В `/health` должны быть `ui_enabled: true` и `auth` с фактическими
   `local`/`oidc`/`oidc_provider`/`break_glass`; `/ui/auth/methods` при
   включённом UI возвращает `local` и `oidc` (например, `local: true` после
   bootstrap). Это API входа; сами страницы `/ui` в этом этапе не
   поставляются — они запланированы на этап 5. Публичный API (факты, recall и
   т. д.) по-прежнему требует токен, а не сессию.
4. Для PostgreSQL убедитесь, что в `public` (и в схемах `tenant_*` после первого
   обращения) `SELECT value FROM meta WHERE key='pg_schema_version'` равен `'4'`
   (для базы, обновлённой только до этапа 3; после этапа 4 ожидайте `'5'`, а
   после этапа 7 актуальна `'7'`, см. разделы 9–11), а `platform_account` и
   остальные таблицы входа существуют. Миграцию и
   индексы проверяет тест
   `tests/test_postgres_backend.py::test_pg_schema_v4_auth_tables_indexes_and_migration`
   на отдельной одноразовой базе (`ANAMNESIS_BACKEND=postgres`,
   `ANAMNESIS_TEST_PG_DSN`); рабочую базу для теста не используйте.
5. При ошибке старта с `ANAMNESIS_UI=1` смотрите журнал: причина — нет ни
   одного способа входа, неполная/небезопасная настройка OIDC или отсутствует
   `argon2-cffi` при локальных парольных аккаунтах.

Откат кода описан в разделе 5; аккаунты и сессии при откате кода остаются в
базе, а старый код просто не обслуживает `/ui`. Для полного отката схемы
восстановите дамп, снятый в разделе 1.

## 9. Этап 4: задачи, сессии и журнал процесса и схема v5

Порядок обновления кода и схемы (разделы 1–5). Новых зависимостей и
обязательных переменных окружения нет; необязательная
`ANAMNESIS_WORK_CLAIM_TTL` (по умолчанию `3600`, 30…604800) описана в
[ops.md](ops.md). Контракт и проверки — [work.md](work.md).

### 9.1. Код

1. Скопируйте `server/*.py` штатным циклом из раздела 2: нужны как минимум
   обновлённые `anamnesis.py`, `work.py` (новый модуль), `pg_store.py` и
   `anamnesis_mcp.py` (если используется MCP). `anamnesis.py` импортирует
   `work.py` как соседний модуль; без него сервис не стартует. SDK
   (`sdk/python`, `sdk/javascript`) обновляются на клиентах независимо.
2. Проверьте `py_compile` и что `work.py` установлен рядом с `anamnesis.py`
   (например, `ls /opt/anamnesis/work.py`).
3. Перезапустите службу (раздел 3).

### 9.2. Схема

**SQLite.** При старте `init_db()`/инициализации store таблицы `work_project`,
`work_task`, `work_dependency`, `work_session`, `work_task_session`,
`work_event`, `work_fact_link`, 20 индексов и триггер `facts_work_link_ad`
(чистит связи факта при его физическом удалении) создаются из `SCHEMA` через
`CREATE TABLE/INDEX/TRIGGER IF NOT EXISTS`. Шагов в `_migrate()` нет; старые файлы
`context.db` и `u_*.db`/`t_*.db` получают таблицы при первом открытии. Данные
не меняются, бэкап — раздел 1. Если сервис не стартовал, проверьте, что в
`server/` есть `work.py` (без него `import work` в `anamnesis.py` упадёт).

**PostgreSQL.** `init_pg` применяет `_pg_migrate_schema_v5` к `public` при
старте и к каждой схеме `tenant_*` при первом обращении к store. Миграция
создаёт 7 таблиц `work_*` и 20 индексов, аддитивна и идемпотентна; существующие
таблицы/данные не меняет. После успеха `meta.pg_schema_version = '5'`. Перед
обновлением обязательно сделайте `pg_dump` (раздел 1): дамп включает и
будущие схемы `tenant_*`.

### 9.3. Проверка

1. `curl -s localhost:8090/health` — служба поднялась, бэкенд прежний.
2. `curl -s -H "X-Context-Token: $TOKEN" localhost:8090/work/stats` — `ok:true`
   и нулевые/фактические счётчики. Создайте тестовый проект и задачу в тестовом
   store (или тестовом тенанте):

   ```bash
   curl -s -H "X-Context-Token: $TOKEN" -H 'Content-Type: application/json' \
     -X POST localhost:8090/work/projects -d '{"key":"smoke","name":"Smoke"}'
   curl -s -H "X-Context-Token: $TOKEN" -H 'Content-Type: application/json' \
     -X POST localhost:8090/work/tasks \
     -d '{"project":"smoke","title":"Проверка этапа 4"}'
   ```

   Проверьте `/work/ready`, `claim`/`release` и `GET /work/events?project=smoke`.
   Не создавайте тестовые данные в рабочем store без необходимости; удалить
   проект/задачу физически нельзя, только архивировать.
3. PostgreSQL: `SELECT value FROM meta WHERE key='pg_schema_version'` = `'5'`
   (после P1 поиска актуально `'8'`, раздел 12) и
   наличие 7 таблиц `work_*` в `public` (и в `tenant_*` после обращения);
   подробный SQL — в [ops.md](ops.md) и [postgres.md](postgres.md). Тест
   миграции — `tests/test_postgres_backend.py::test_pg_schema_v5_work_tables_indexes_and_migration`
   на одноразовой БД (`ANAMNESIS_BACKEND=postgres`, `ANAMNESIS_TEST_PG_DSN`);
   рабочую базу для него не используйте.

### 9.4. Откат

Верните сохранённые `.py` из `CODE_BACKUP` (раздел 2/5) и перезапустите службу:
старый код не обслуживает `/work/*`, а таблицы `work_*` в базе остаются.
Миграция v5 аддитивна, поэтому откат кода безопасен; полный откат схемы —
восстановление дампа, снятого до обновления. Отдельного отката «только схемы
work_*» нет. Подробнее — [postgres.md](postgres.md) и [ops.md](ops.md).

## 10. Этап 6: затухание по обращениям, схема v6

Механизм **выключен по умолчанию** (`ANAMNESIS_DECAY=0`). Обновление кода и
схемы безопасно и без включения: история `use_count`/`last_used_at` начинает
собираться только с этого момента, старые записи получают `0`/`''` без
backfill. Включать флаг в эксплуатации — только после замера на своей базе;
методика, формула и ограничения описаны в [retrieval.md](retrieval.md#затухание-по-обращениям-этап-6)
и [ops.md](ops.md).

### 10.1. Код и зависимости

Новых зависимостей и обязательных переменных окружения нет. Необязательные:
`ANAMNESIS_DECAY` (по умолчанию `0`), `ANAMNESIS_DECAY_TAU_DAYS` (`30`),
`ANAMNESIS_DECAY_FREQ_CAP` (`10`), `ANAMNESIS_DECAY_POOL_MIN` (`50`).
Обновите `server/anamnesis.py` и `server/pg_store.py` штатным циклом из
раздела 2 (для SQLite достаточно `anamnesis.py` и `pg_store.py`, если он
используется). Флаг читается при импорте модуля: после правки env нужен
перезапуск. Значение `ANAMNESIS_DECAY=1` действует на весь процесс, не на
отдельный store или тенант.

### 10.2. Схема

**SQLite.** `init_db()` создаёт колонки для новых баз; `_migrate()` на каждом
старте добавляет `ALTER TABLE facts ADD COLUMN use_count INTEGER NOT NULL
DEFAULT 0 CHECK(use_count >= 0)` и `last_used_at TEXT NOT NULL DEFAULT ''`,
если их еще нет. Миграция аддитивна и идемпотентна, выполняется и для
`u_*.db`/`t_*.db`. Данные не переписываются; `hits` остаётся в записи.

**PostgreSQL.** `init_pg` применяет `_pg_migrate_schema_v6` к `public` при
старте и к каждой схеме `tenant_*` при первом обращении к store. Она добавляет
`use_count INTEGER NOT NULL DEFAULT 0` и `last_used_at TEXT NOT NULL DEFAULT
''`, затем CHECK `facts_use_count_chk CHECK (use_count >= 0)` как `NOT VALID`
и делает `VALIDATE CONSTRAINT`; всё через `IF NOT EXISTS`. После успеха
`meta.pg_schema_version = '6'`. `PG_SCHEMA_VERSION` поднимается до `6`,
`PG_SEARCH_SCHEMA_VERSION` остается `"4"`: пересборка `fact_search` и
векторных данных не нужна. Перед обновлением обязательно сделайте `pg_dump`
(раздел 1) — версия схемы фиксируется в каждом store.

### 10.3. Проверка

1. После перезапуска: `curl -s localhost:8090/health` — `ok:true`,
   `"decay_enabled": false` (если флаг не включён). При включённом флаге там
   `true`, а `/recall` возвращает блок `decay` с фактическими параметрами.
2. `GET /recall?q=<слово>&track_hits=true` (явно; по умолчанию `false`)
   должен вернуть у
   элементов `use_count`, `last_used_at`, `score_no_decay`,
   `decay_multiplier`; `GET /memories` — `use_count` и `last_used_at`.
   `track_hits=false` ничего не пишет.
3. PostgreSQL: `SELECT value FROM meta WHERE key='pg_schema_version'` = `'6'`
   (на шаге v6; после P1 поиска актуально `'8'`, раздел 12)
   в `public` (и в `tenant_*` после обращения); в `facts` есть обе колонки, а
   `facts_use_count_chk` валидирован. Подробный SQL — в [ops.md](ops.md) и
   [postgres.md](postgres.md). Тест миграции, типов и CHECK —
   `tests/test_postgres_backend.py::test_pg_schema_v6_usage_columns_and_migration`
   на одноразовой БД (`ANAMNESIS_BACKEND=postgres`, `ANAMNESIS_TEST_PG_DSN`);
   рабочую базу для него не используйте.
4. SQLite: `PRAGMA table_info(facts)` показывает `use_count` и
   `last_used_at`; повторный старт сервиса ничего не меняет.

### 10.4. Откат

Самый простой откат поведения — снять `ANAMNESIS_DECAY` (или поставить `0`) и
перезапустить службу: `score`, порядок и пулы возвращаются к прежним, а
накопленные `use_count`/`last_used_at` остаются в базе. Удалять колонки не
нужно. Откат кода к предыдущей версии безопасен: старый код не знает этих
колонок, а миграция v6 аддитивна. Полный откат схемы — восстановление дампа,
снятого до обновления; отдельного шага «убрать v6» нет.

## 11. Этап 7: политики извлечения, категории и схема v7

Политики извлечения задаются администратором и по умолчанию **не заданы**:
без опубликованного документа сервер, LLM intake, Dream и `session_ingest`
работают по-прежнему. `session_ingest` не получает политику, пока не включён
`INGEST_POLICY` или флаг `--policy`. Документ, поля, области, наследование и
ограничения — в [policies.md](policies.md); контракт API — в
[platform.md](platform.md) и [api.md](api.md).

### 11.1. Код и зависимости

1. Скопируйте `server/*.py` штатным циклом из раздела 2. В этапе 7 появился
   новый модуль **`server/extraction_policy.py`**; его импортируют
   `anamnesis.py` и `session_ingest.py`, поэтому без файла рядом сервис и CLI
   не стартуют (`ModuleNotFoundError`), даже если политика не используется.
   Также обновляются `anamnesis.py`, `session_ingest.py`, `pg_store.py` и
   `llm_consolidator.py`.
2. Новых зависимостей и обязательных переменных окружения нет. SDK-методы
   политик (`sdk/python/anamnesis.py`, `sdk/javascript/anamnesis.mjs`)
   обновляются на клиентах независимо; существующие клиенты продолжат
   работать без них.
3. Переменные `session_ingest`: `INGEST_POLICY` (по умолчанию пусто/выключено;
   включает запрос политики при значениях `1/true/yes/on/auto`), `INGEST_TEAM`
   (необязательный slug команды для `X-Context-Team`), флаг `--policy`
   (включает политику на один запуск) и `--decisions-out PATH` (JSON решений
   для аудита). При включённой политике ошибка её получения или обработки
   возвращает код 1 и оставляет файл в inbox; без действующей политики
   (`applied=false`) используется прежний промпт с предупреждением в stderr.
4. Проверьте `py_compile` и наличие `extraction_policy.py` рядом с
   `anamnesis.py`/`session_ingest.py`. Перезапустите службу (раздел 3).

### 11.2. Схема

**SQLite.** `_migrate()` на старте проверяет и добавляет `ALTER TABLE facts ADD
COLUMN category TEXT NOT NULL DEFAULT ''`, `policy_version INTEGER NOT NULL
DEFAULT 0` и `policy_ref TEXT NOT NULL DEFAULT ''`; затем создаёт частичный
`ix_facts_category`. Новые базы получают колонки из `SCHEMA`; таблица
`platform_policy` приходит из `SCHEMA` через `IF NOT EXISTS`. Миграция
выполняется и для `context.db`, и для `u_*.db`/`t_*.db`, аддитивна и
идемпотентна. Старые записи получают `''`/`0`/`''`, задним числом политику не
приписываем. В тенантных файлах `platform_policy` — пустая копия; политики
читаются только из default.

**PostgreSQL.** `init_pg` применяет `_pg_migrate_schema_v7` к `public` при
старте и к каждой схеме `tenant_*` при первом обращении к store. Миграция
добавляет три колонки `facts` через `IF NOT EXISTS`, CHECK
`facts_policy_version_chk (policy_version >= 0)` через `NOT VALID` +
`VALIDATE`, частичный `ix_facts_category`, таблицу `platform_policy` и
`ix_platform_policy_scope`. Она аддитивна и идемпотентна, существующие данные
не переписывает. После успеха `meta.pg_schema_version = '7'` (на шаге v7;
после P1 поиска актуально `'8'`, раздел 12);
`PG_SCHEMA_VERSION` поднимается до `7`, `PG_SEARCH_SCHEMA_VERSION` остаётся
`"4"` — пересборка `fact_search` и векторов не нужна. Перед обновлением
обязательно сделайте `pg_dump` (раздел 1). Тест миграции, колонок, CHECK,
индексов и отката к v6 —
`tests/test_postgres_backend.py::test_pg_schema_v7_policy_columns_and_migration`.

### 11.3. Включение и проверка

1. После обновления и перезапуска поведение прежнее: `GET /policy/extraction`
   с read-токеном возвращает `applied:false` (`reason:"no_policy"`), а
   `GET /platform/policy` — `exists:false` с документом по умолчанию.
2. Опубликуйте политику (нужен admin/root нужной области; ниже — тенант
   `default`):

   ```bash
   curl -s -X PUT "$ANAMNESIS_URL/platform/policy" \
     -H "X-Context-Token: $ADMIN_TOKEN" -H 'Content-Type: application/json' \
     -d '{"scope":"tenant","id":"default","policy":{
          "enabled":true,"include":["deploy"],"max_facts_per_session":20,
          "categories":[{"name":"runbook","description":"Как запускать"}]}}'
   ```

   Проверьте `GET /platform/policy?scope=tenant&id=default`,
   `GET /platform/policy/versions?scope=tenant&id=default` (новые версии
   сначала) и `GET /policy/extraction` под тем токеном, от имени которого
   работает `session_ingest` или агент. Повторный `PUT` с тем же
   `expected_version` создаёт следующую версию; устаревшее значение даёт
   `409`. Права и области описаны в [policies.md](policies.md).
3. Только после публикации включайте извлечение: `INGEST_POLICY=1` (или
   `--policy`) для `session_ingest`, затем запустите его с `--dry-run` и
   `--decisions-out /tmp/decisions.json`. LLM intake и Dream подхватывают
   действующую политику автоматически при настроенной LLM; ручной
   `/remember` политику не применяет.
4. PostgreSQL: `SELECT value FROM meta WHERE key='pg_schema_version'` = `'7'`
   на шаге v7 (после P1 поиска — `'8'`) в `public` (и в `tenant_*` после
   обращения); в `facts` есть три колонки,
   CHECK `facts_policy_version_chk` валидирован; существуют
   `platform_policy` и индексы `ix_facts_category`,
   `ix_platform_policy_scope`. SQL-проверки — в [ops.md](ops.md) и
   [postgres.md](postgres.md).
5. Тесты: `tests/test_extraction_policy.py`, `tests/test_policy_apply.py`,
   SDK-тесты (`tests/test_sdk.py`, `sdk/javascript/test.mjs`) и PostgreSQL-модуль
   из п. 11.2 на одноразовой БД. Для PostgreSQL не используйте рабочую базу и
   пересоздавайте тестовую БД перед повтором.

### 11.4. Откат

Самый простой откат поведения — опубликовать новую версию с `"enabled":false`
для той же области: `/policy/extraction` вернёт `applied:false` с причиной
`disabled`, LLM intake/Dream и `session_ingest` вернутся к прежним правилам и
промптам. Старые записи, категории и провенанс не меняются, удалять политики
не нужно. Отключённая политика не откатывается к родительской: явное
выключение области сильнее наследования.

Откат кода к предыдущему коммиту безопасен: старый код не знает
`platform_policy` и колонок `facts.category`/`policy_version`/`policy_ref`,
а миграция v7 аддитивна. Если `session_ingest` остаётся новым, оставьте
`extraction_policy.py` рядом с ним или откатите и его. Полный откат схемы —
восстановление дампа, снятого до обновления; отдельного шага «убрать v7» нет.

## 12. P1 поиска: обратная связь, `min_score`, диагностика вектора и морфология (схема v8)

### 12.1. Код и зависимости

Новых зависимостей и обязательных env нет. Обновляются `server/anamnesis.py`
(`GET /recall`, `POST /feedback`, ранжирование, FTS-стеммер запроса),
`server/pg_store.py` (схема v8), `server/anamnesis_mcp.py` (инструменты
`memory_search` с `min_score`/`track_hits` и новый `memory_feedback`), SDK
(`feedback`, `min_score`, `track_hits`), тесты и документация. FTS-индекс
`fact_search` **не пересобирается**: `PG_SEARCH_SCHEMA_VERSION` остаётся `4`,
морфология применяется только к запросу.

### 12.2. Схема

SQLite: `_migrate()` при старте добавляет `facts.useful_count` и
`facts.wrong_count` (`INTEGER NOT NULL DEFAULT 0`, CHECK `>= 0`). PostgreSQL:
миграция v8 (`_pg_migrate_schema_v8`) добавляет те же две колонки и CHECK
`facts_useful_count_chk`/`facts_wrong_count_chk` через `ADD COLUMN IF NOT
EXISTS` + `NOT VALID`/`VALIDATE`; выполняется для `public` при старте и для
`tenant_*` при первом обращении. После успеха `meta.pg_schema_version = '8'`,
`PG_SCHEMA_VERSION` поднимается до `8`. Старые записи получают `0`/`0` без
backfill. Миграция аддитивна и идемпотентна, индекс и векторы не
пересобираются. Перед обновлением сделайте `pg_dump` (раздел 1). Тест
миграции, колонок, CHECK и отката к v7 —
`tests/test_postgres_backend.py::test_pg_schema_v8_feedback_columns_and_migration`.

### 12.3. Включение и проверка

Отдельного флага включения нет. После перезапуска:

1. `GET /recall?q=<слово>` больше не обновляет `hits`/`use_count`/
   `last_used_at` (дефолт `track_hits=false`); с явным `track_hits=true`
   обновляет их одним батчем.
2. В ответе `/recall` есть `min_score`, `dropped.score`, `vector_reason`,
   `vector_error`, `vector_used`, `feedback_multiplier`, `useful_count`,
   `wrong_count` и блок `feedback`; без `min_score` и оценок порядок прежний.
   `/memories` отдаёт `useful_count`/`wrong_count`.
3. `POST /feedback` с `{"id": <id>, "verdict": "useful"|"wrong"}` возвращает
   `ok:true`, счётчики и `feedback_multiplier`; несуществующий id → `404`,
   другой verdict → `422`. Оценка не меняет usage и историю версий.
4. Морфология запроса работает по умолчанию: «токенами» находит «токен»,
   «токены»; `ANAMNESIS_FTS_PREFIX=0` возвращает точные словоформы.
   `pg_search_schema` остаётся `4`.
5. PostgreSQL: `SELECT value FROM meta WHERE key='pg_schema_version'` = `'8'`
   в `public` (и в `tenant_*` после обращения); колонки `useful_count`,
   `wrong_count` существуют, оба CHECK валидированы. SQL-проверки — в
   [ops.md](ops.md) и [postgres.md](postgres.md).
6. Тесты: `tests/test_search_p1.py`, `tests/test_lifecycle.py`,
   `tests/test_mcp_new_tools.py`, SQLite-набор целиком, `tests/test_sdk.py`,
   `sdk/javascript/test.mjs`, PostgreSQL-модуль на одноразовой БД. Для
   PostgreSQL не используйте рабочую базу и пересоздавайте тестовую БД перед
   повтором.

### 12.4. Откат

Колонки `useful_count`/`wrong_count` аддитивны: старый код их не читает и
продолжает работать; удалять их или откатывать дамп не нужно. Морфологию
можно выключить без отката кода: `ANAMNESIS_FTS_PREFIX=0` и перезапуск.
`min_score` и `/feedback` — необязательные возможности: перестаньте их
вызывать / передавать. Чтобы вернуть прежнюю статистику обращений, явно
передавайте `track_hits=true`. Полный откат схемы — восстановление дампа,
снятого до обновления; отдельного шага «убрать v8» нет.
