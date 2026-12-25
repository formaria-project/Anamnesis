# Обновление версии на сервере

Практическая процедура для выката новой версии Anamnesis на существующий сервер.
Основной production-путь — **PostgreSQL 16 + pgvector**; SQLite остаётся
автономным одиночным режимом. Команды ниже приведены для типовой службы
`contextd` из `deploy/contextd.service`; подставьте свои пути, имя контейнера и
сервиса, если они отличаются.

Перед выкатом убедитесь, что:

- рабочее дерево чистое, тесты зелёные, а нужный коммит уже в `main`;
- на сервере достаточно места под дамп базы (минимум 2× размера БД);
- вы понимаете, какую версию кода заменяете, и сохранили её для отката.

## 1. Зафиксировать версию и сделать бэкап PostgreSQL

Для PostgreSQL-контура (рекомендуемый и боевой путь):

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
DUMP=/srv/contextd/backup-manual/contextd-pg-$STAMP.dump

docker exec contextd-pg pg_dump -U contextd -d contextd -Fc > "$DUMP"
test -s "$DUMP"
docker exec -i contextd-pg pg_restore --list < "$DUMP" | wc -l
sha256sum "$DUMP" > "$DUMP.sha256"
```

Имя контейнера `contextd-pg`, пользователь `contextd` и база `contextd` —
пример; возьмите значения из своего `deploy/postgres.compose.yml` и
`/etc/contextd/contextd.env`. Дамп в формате `-Fc` включает все схемы, включая
`tenant_*`, `u_*` и `t_*`. `pg_restore --list` должен показать непустой список
записей (TOC). Размер дампа для базы с 128 тыс. фактов — около 260 МБ.

Для SQLite-режима используйте согласованный снимок через `Connection.backup`
или `sqlite3 .backup`, а не копирование живого WAL-файла:

```bash
sqlite3 /srv/contextd/context.db ".backup '/srv/contextd/backup-manual/context-$STAMP.db'"
```

Проверьте снимок через `PRAGMA quick_check` и сравните число фактов источника
и копии. Секреты и DSN с паролем в дамп не печатайте.

## 2. Сохранить старый код и установить новый

```bash
cd /home/user/anamnesis            # каталог репозитория; подставьте свой
git status --short                 # должно быть пусто
git rev-parse --short HEAD

CODE_BACKUP=/srv/contextd/backup-manual/code-pre-deploy-$STAMP
mkdir -p "$CODE_BACKUP"
for f in /opt/contextd/contextd.py /opt/contextd/contextd_mcp.py \
         /opt/contextd/pg_store.py /opt/contextd/session_ingest.py \
         /opt/contextd/code_understanding.py /opt/contextd/llm_consolidator.py \
         /opt/contextd/memfs.py; do
  [ -f "$f" ] && cp -p "$f" "$CODE_BACKUP/"
done

STAGE=/home/user/anamnesis-stage-$STAMP
mkdir -p "$STAGE"
cp -a server/*.py "$STAGE/"
/opt/contextd/.venv/bin/python -m py_compile "$STAGE"/*.py

for f in "$STAGE"/*.py; do
  install -m 664 "$f" "/opt/contextd/$(basename "$f")"
done
cmp /opt/contextd/contextd.py "$PWD/server/contextd.py"
```

Почему копируются все `server/*.py`: production-служба запускается с
`WorkingDirectory=/opt/contextd` и импортирует `pg_store`, `code_understanding`,
`llm_consolidator`, `memfs` и `session_ingest` как соседние модули. Одной
подмены `contextd.py` недостаточно. Скопируйте и `contextd_mcp.py`, если на
сервере используется MCP-сервер.

## 3. Рестарт

Сначала убедитесь, что фоновая очередь пуста, а затем перезапустите службу.
`contextd.service` обычно настроен с `Restart=always`: достаточно убить
MainPID. Не используйте `pkill -f contextd` или `pkill -f uvicorn` — шаблон
может задеть другие процессы.

```bash
TOKEN=$(sed -n 's/^CONTEXTD_TOKEN=//p' /etc/contextd/contextd.env | tail -1 | tr -d '"')
curl -s -H "X-Context-Token: $TOKEN" localhost:8090/ingest/stats

OLD=$(systemctl show -p MainPID --value contextd)
echo "old_pid=$OLD"
kill "$OLD"

for i in $(seq 1 120); do
  sleep 2
  NEW=$(systemctl show -p MainPID --value contextd 2>/dev/null || echo 0)
  if [ "$NEW" != "$OLD" ] && [ "$NEW" != "0" ] && curl -sf -m 2 localhost:8090/health >/dev/null; then
    echo "up after ~$((i*2))s, new_pid=$NEW"
    break
  fi
done
systemctl is-active contextd
```

Для базы около 128 тыс. фактов первый старт после волн 11–13 занял примерно
**80 секунд**: создаются новые таблицы и пересобирается `fact_search.document`.
Ждите до 2–3 минут; не запускайте второй процесс на той же базе и не делайте
повторный `kill`, пока идёт миграция.

Если служба не поднялась, смотрите журнал:

```bash
journalctl -u contextd --since '-5 min' --no-pager | tail -100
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
| PostgreSQL | есть `platform_team`, `platform_profile`, `platform_member`, `profile_slot`, `timeline_event`, `memfs_doc`; `SELECT value FROM meta WHERE key='pg_search_schema'` = `3` |

Полезные SQL-проверки для PostgreSQL:

```bash
docker exec contextd-pg psql -U contextd -d contextd -c \
  "SELECT count(*) AS facts FROM facts"
docker exec contextd-pg psql -U contextd -d contextd -c \
  "SELECT count(*), count(doc_len > 0) FROM fact_search"
docker exec contextd-pg psql -U contextd -d contextd -c \
  "SELECT value FROM meta WHERE key='pg_search_schema'"
```

Проверьте журнал на `Traceback` и сообщения о миграции:

```bash
journalctl -u contextd --since '-10 min' --no-pager \
  | grep -Ei 'миграц|Traceback|Uvicorn running|Started server'
```

## 5. Откат

Если новый код не стартует до миграции или ошибка явно связана с кодом:

```bash
# служба должна быть остановлена или перезапущена после подмены
for f in "$CODE_BACKUP"/*.py; do
  install -m 664 "$f" "/opt/contextd/$(basename "$f")"
done
/opt/contextd/.venv/bin/python -m py_compile /opt/contextd/contextd.py
OLD=$(systemctl show -p MainPID --value contextd); kill "$OLD"
```

Миграции Anamnesis аддитивны: старый код обычно продолжает работать после того,
как новые таблицы уже созданы. Если нужна полная откат к дампу базы, служба
должна быть остановлена; восстановление выполняется в отдельную базу или на
остановленном контуре:

```bash
docker exec -i contextd-pg pg_restore -U contextd -d contextd --clean --if-exists < "$DUMP"
```

Не откатывайте базу под работающим процессом. Всё, что записано после дампа,
при полном откате теряется — держите окно обновления коротким.

## 6. После успешного выката

- Запишите установленный коммит и md5/sha256 файлов: `git rev-parse --short HEAD`,
  `sha256sum /opt/contextd/contextd.py`.
- Храните дамп и копию кода день-два; затем удалите старые бэкапы по политике
  хранения.
- Проверьте, что новые клиентские возможности (команды, SDK, MCP) работают на
  тестовом профиле/команде, и только после этого объявляйте выкат завершённым.
- Повторный выкат выполняйте с новым `STAMP`; не перезаписывайте предыдущие
  бэкапы.

## 7. Кратко для SQLite-одиночки

1. Остановите запись или снимите `.backup`.
2. Скопируйте `server/*.py` в каталог, откуда запускается uvicorn (плоско).
3. Проверьте `py_compile`, перезапустите процесс и дождитесь `/health`.
4. Проверьте `/health`, `/recall`, а после волны 13 — `/platform/whoami`.
5. Откат — вернуть сохранённые `.py` и, при необходимости, снимок базы.
