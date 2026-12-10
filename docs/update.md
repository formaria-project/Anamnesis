# Обновление версии на сервере

Короткая процедура для обычного выката, когда база уже доведена схемой и нужно
только заменить файл и перезапустить службу. Первый выкат на большой базе с
созданием схемы и чисткой сирот описан отдельно в
[`first-start.md`](first-start.md) — там же объяснения, почему шаги именно такие.

Замеры ниже — с боевого srv-ai 09.12.2026: база 0,74 ГБ, 121 423 факта,
31 955 векторов, миграция на доведённой схеме **6–27 с** простоя, WAL не растёт.

## 0. Что должно быть на входе

| Проверка | Команда | Ожидание |
|---|---|---|
| Код компилируется | `.venv/Scripts/python.exe -m py_compile server/contextd.py` | exit 0 |
| Тесты | `.venv/Scripts/python.exe -m pytest tests -q` | все зелёные |
| md5 локального файла | `md5sum server/contextd.py` | записать |
| Место на сервере | `df -h /` | ≥ 2× размер базы |
| Один процесс на базе | `pgrep -af contextd` | ровно один слушает `:8090` |

Второй процесс на той же базе ломает схему и ловит `database is locked` — перед
выкатом убедиться, что тестовых стендов на боевой базе нет.

## 1. Копия для отката

`cp` живой WAL-базы нельзя — только `Connection.backup`:

```bash
ssh srv-ai '/opt/contextd/.venv/bin/python /tmp/ctxbackup.py \
  /srv/contextd/backup-manual/pre-$(git -C /home/user rev-parse --short HEAD).db'
```

Скрипт печатает `quick_check` и сверяет `count(*) from facts` источника и копии.
Число фактов записать: на него ссылаются проверки в шаге 4.

## 2. Подмена файла

```bash
scp server/contextd.py srv-ai:/tmp/contextd-<sha>.py
ssh srv-ai 'md5sum /tmp/contextd-<sha>.py'            # сверить с локальным
ssh srv-ai 'cp -p /opt/contextd/contextd.py /opt/contextd/contextd.py.bak-pre-<sha>'
ssh srv-ai 'install -m 664 /tmp/contextd-<sha>.py /opt/contextd/contextd.py \
  && /opt/contextd/.venv/bin/python -m py_compile /opt/contextd/contextd.py && echo COMPILE_OK'
```

Подмена файла сама по себе ничего не ломает: работающий процесс держит старый
код в памяти, новый подхватится на следующем старте.

## 3. Рестарт — один `kill`, но сначала пустая очередь

**Проверка перед kill:** `/ingest/stats` → `depth: 0`. Если очередь не пуста,
воркер может быть внутри эмбеддинга, и uvicorn повиснет на
«Waiting for background tasks» до `TimeoutStopSec` (90 с), а потом получит
SIGKILL. На боевом 10.12.2026 так и вышло: SIGTERM не отпустил процесс за 90 с,
понадобился `kill -9` по тому же PID (systemd поднял службу через `Restart=always`).

```bash
ssh srv-ai 'pid=$(systemctl show -p MainPID --value contextd); kill "$pid"'
```

`Restart=always` поднимает службу через `RestartSec=3`. **Kill ровно один.**
`StartLimitBurst=5` за 60 с: пять падений подряд → `start-limit-hit`, а
`systemctl start` требует root, которого на сервере нет.

Не `pkill -f contextd` (шаблон совпадёт с собственной командой ssh) и не
`pkill -f uvicorn` (на хосте живут ctxagent, ctxproxy и другие uvicorn).

## 4. Готовность и проверки

Порт вяжется **после** миграции, поэтому `is-active` — не критерий:

```bash
ssh srv-ai 'for i in $(seq 1 40); do sleep 3; \
  curl -sf -m 2 localhost:8090/health >/dev/null && { echo "up ~$((i*3))s"; break; }; done'
curl -s localhost:8090/health
```

| Поле | Ожидание | Что значит отклонение |
|---|---|---|
| `ok` | `true` | `false` — служба живёт, но что-то внутри сломано |
| `facts` | ≥ числа из шага 1 | меньше — кто-то зовёт `/forget`; больше — норма, ingest не останавливали |
| `vec_orphans` | `0` | не ноль — удаление векторов не сработало, смотреть `_migrate` |
| `entities_pending` | `0` после `POST /entity_backfill` | ненулевое — сущности ещё не считали |
| `vec_error` | пусто | текст — векторный канал деградировал, см. журнал |

Плюс журнал и одна живая запись:

```bash
ssh srv-ai 'journalctl -u contextd --since "-3 min" --no-pager | grep -E "миграция|Traceback|Uvicorn running"'
curl -s "localhost:8090/recall?q=<известный_термин>&limit=2"
```

## 5. Откат

```bash
ssh srv-ai 'cp -p /opt/contextd/contextd.py.bak-pre-<sha> /opt/contextd/contextd.py'
ssh srv-ai 'kill $(systemctl show -p MainPID --value contextd)'
```

Если новые миграции уже прошли и откат нужен вместе с базой — только на
остановленной службе (подмена файла под живым процессом ломает схему), то есть
нужен root для `systemctl stop`, либо снимок отдаётся на восстановление
отдельным окном. Всё, что записано после шага 1, при откате базы теряется —
поэтому окно между снимком и рестартом держать коротким.

## 6. После успеха

- Копия из шага 1 живёт день-два, потом удаляется: `rm /srv/contextd/backup-manual/pre-*.db`.
- `VACUUM` после выката не делать: освободившиеся страницы уходят во freelist и
  переиспользуются, а VACUUM требует свободного места под копию и блокирует базу.
- Если выкатывался репозиторий-ветка, а не тег, записать в памяти/README, какой
  именно коммит стоит на проде: `md5sum /opt/contextd/contextd.py` + `git show`.
