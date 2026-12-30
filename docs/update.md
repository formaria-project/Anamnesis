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
         /opt/anamnesis/memfs.py; do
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
`llm_consolidator`, `memfs` и `session_ingest` как соседние модули. Одной
подмены `anamnesis.py` недостаточно. Скопируйте и `anamnesis_mcp.py`, если на
сервере используется MCP-сервер.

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
| `/platform/whoami` | прежние поля плюс `profile`, `team`, `space`, `store`, `token_role`, `teams` |
| `/platform/teams` | `ok: true`, список команд (для root допустим пустой список) |
| `/recall` | HTTP 200, есть `items` и `context` |
| PostgreSQL | есть `platform_team`, `platform_profile`, `platform_member`, `profile_slot`, `timeline_event`, `memfs_doc`, `fact_meta`; `SELECT value FROM meta WHERE key='pg_search_schema'` = `4`; `SELECT value FROM meta WHERE key='pg_schema_version'` = `3` |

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
2. Скопируйте `server/*.py` в каталог, откуда запускается uvicorn (плоско).
3. Проверьте `py_compile`, перезапустите процесс и дождитесь `/health`.
4. Проверьте `/health`, `/recall` и `/platform/whoami`.
5. Откат — вернуть сохранённые `.py` и, при необходимости, снимок базы.
