# Первый выкат новой версии: чеклист

> **Исторический документ.** Он описывает выкат `65c3da3 -> 803bed9` (2026-12-01) и
> упоминает Qdrant и старую форму `/health` — на 10.12.2026 Qdrant выпилен, полей
> `qdrant`/`qdrant_points` больше нет. Актуальная процедура обычного обновления —
> `docs/update.md`; сверять с текущим кодом, а не с этим чеклистом.

Выкат `65c3da3` → `803bed9` (HEAD, 15 коммитов) на srv-ai: подмена одного файла
`/opt/contextd/contextd.py`, миграция боевой базы на месте, откат — возврат файла
(и копии базы, если понадобится).

Числа ниже сняты с живого сервера 2026-12-01, 23:20–23:35 (+0330). Если `facts` или
свободное место расходятся — сверьтесь заново, не подставляйте числа из текста.

Все команды на сервер идут через переменную (объявить один раз в сессии):

```bash
SSH="ssh -i ~/.ssh/id_ed25519_srvai user@192.168.88.161"
```

Прод на всё время чтения — только чтение: ни рестартов, ни записей в `/opt` и `/srv`,
ни `POST`-эндпоинтов.

## 0. С чем стартуем (проверено на живом сервере)

| Что | Команда | Факт |
|---|---|---|
| Код на проде | `md5sum /opt/contextd/contextd.py` | `c35db112ca22e875cb1d6b4289a5c854` — побайтно равен `git show 65c3da3:server/contextd.py`; до HEAD 15 коммитов |
| Раздел с базой | `df -h /srv/contextd` | `/` 98G, занято 39G, **свободно 55G**; у `/srv` своего раздела нет — всё на корневом LV |
| Питон | `/opt/contextd/.venv/bin/python -V` | Python 3.14.4, SQLite 3.46.1 |
| Пакеты | `…/pip list \| grep -Ei 'fastapi\|uvicorn\|sqlite-vec'` | fastapi 0.162.0, uvicorn 0.54.0, httpx 0.28.1, pydantic 2.14.3, sqlite-vec 0.1.9 |
| ExecStart | `systemctl cat contextd` | `/opt/contextd/.venv/bin/uvicorn contextd:app --host 0.0.0.0 --port 8090 --no-access-log`; User=user, Restart=always, RestartSec=3, CanReload=no, StartLimitBurst=5 за 60 с |
| env | `stat -c '%U:%G %a'`, `grep -vE '^\s*#\|^\s*$'` | `640 root:user`, 307 B, 8 переменных: `CONTEXTD_DB`, `CONTEXTD_TOKEN`, `CONTEXTD_BUDGET`, `CONTEXTD_EMBED_URL`, `CONTEXTD_EMBED_MODEL`, `CONTEXTD_EMBED_DIM`, `CONTEXTD_QDRANT_URL`, `CONTEXTD_QDRANT_COLLECTION`. Веса FTS/VEC и TTL в env не заданы — работают дефолты кода |
| sqlite3 CLI | `which sqlite3` | **нет** → `.backup` и `quick_check` только через `/opt/contextd/.venv/bin/python` |
| sudo | `sudo -n true` | exit 1, `sudo: interactive authentication is required` (user в группе sudo 27, но пароль спрашивает) |
| База | `stat -c %s` | 2 630 406 144 B (2,45 GiB), journal_mode=WAL, page_size 4096; 110 687 фактов, 110 687 ключей, 110 687 в FTS, 79 257 векторов, **50 131 сирота** (на 23:39) |
| `/health` сейчас | `curl -s localhost:8090/health` | `ok:true, facts:110687, pinned:3, vectors:true, qdrant:false, sqlite_vec:true` — старой формы, без `vec_orphans` |
| Права | `stat -c '%U:%G %a'` | `/srv/contextd` user:user 755, `/srv/contextd/backups` **root:root 755**, `/opt/contextd` user:user 755, `contextd.py` user:user 664 |

Три вывода, на которых держится весь чеклист:

- **sudo без пароля нет** → плановый рестарт идёт через `kill MainPID` (раздел 8).
- **бинарь и база лежат в каталогах `user`** → подмена файла и копия базы делаются без root.
- **sqlite3 CLI нет** → `.backup` и `quick_check` только через python из venv.

`facts` и число векторов — не константы: `session-ingest` пишет каждые 10 минут (за 20 минут
наблюдения `facts` вырос с 110 685 до 110 687, векторов стало на 2 больше). Сироты при этом
не растут: 50 131 во всех замерах. Поэтому ожидания ниже заданы формулами от трёх чисел,
которые снимаются прямо перед выкатом в п. 3.4 — `FACTS0`, `VEC0`, `ORPH0`. Числа вида
«110 687» — снимок на 2026-12-01 23:39, не эталон.

## 1. Что меняется в базе

`_migrate()` идемпотентна и идёт на старте, до того как uvicorn начнёт слушать порт.

| Шаг | Что делает | Строка в journal |
|---|---|---|
| TTL | `ALTER TABLE facts` +4 колонки: `expires_at`, `review_after`, `duplicate_count`, `revision_count` | `contextd: миграция — TTL (expires_at/review_after/counters)` |
| Сущности | `ALTER TABLE facts ADD ent_at`, `CREATE TABLE fact_entity` | `contextd: миграция — facts.ent_at (сущности)` |
| Сироты | `DELETE FROM fact_vec` на `ORPH0` строк (сейчас 50 131) | `contextd: миграция — убрано <ORPH0> сиротских векторов` |

Не сработают (в базе уже есть): `priority`, `valid_from/invalid_at`, `ключи для N фактов`.
Если такая строка всё-таки появилась — база не та, что вы думали: остановитесь.

Цена (замер на копии боевой базы): **57 237 мс**, пик WAL **214 МБ**, читатели не
блокируются, писатели после `busy_timeout=5 с` получают `database is locked`.
Второй процесс на той же базе ломает схему — поэтому в разделе 9 отдельно проверяется,
что на 8090 и на боевой базе ровно один процесс.

Новых зависимостей нет: диф импортов `65c3da3..HEAD` — только `timedelta`, `time`,
`unicodedata` из stdlib. `pip install` не нужен, venv не трогаем.

## 2. Окно

- Порт вяжется **после** lifespan, поэтому всю миграцию клиент получает
  `connection refused`, а не 500. Ожидайте 60–90 с.
- `systemctl is-active` в это время уже `active` (Type=simple) — это не критерий готовности.
- Клиенты (ctxproxy 8088, ctxagent 8091, хук open-webui) в этом окне теряют запросы:
  буфера у них нет. Не деплойте сразу после `/remember`.
- `session-ingest.timer` стреляет каждые 10 минут (`TimeoutStartSec=900`). Начинайте сразу
  после его прогона:

```bash
$SSH 'systemctl list-timers session-ingest.timer --no-pager'
```
Ожидание: `NEXT` через ~10 минут, `LAST` только что.

## 3. Подготовка

**3.1 Место.** Нужно ≈5,2 ГБ: копия-стенд 2,45 + копия для отката 2,45 + WAL 0,21.

```bash
$SSH 'df -h /srv/contextd; df -i /srv/contextd | tail -1'
```
Ожидание: `Avail` ≥ 6G (сейчас 55G), инодов свободно ~6,0 млн.

**3.2 Каталог для копий.** `user` владеет `/srv/contextd` и создаёт каталог сам.

```bash
$SSH 'mkdir -p /srv/contextd/backup-manual && stat -c "%U:%G %a %n" /srv/contextd/backup-manual'
```
Ожидание: `user:user 755 /srv/contextd/backup-manual`. В `/srv/contextd/backups` писать
нельзя — `root:root 755`; прошлые копии от 14.11 (66 и 67 МБ) лежат там и остаются как есть.

**3.3 Синтаксис до отправки.**

```bash
cd C:/Users/boot8/work/contextd && .venv/Scripts/python.exe -m py_compile server/contextd.py && md5sum server/contextd.py
```
Ожидание: exit 0, вывод пустой, `md5sum` = `07508abbb15ced6a7d444e4b3a9d1187`. Записать.

**3.4 Базовая линия `FACTS0` / `VEC0` / `ORPH0`.** Один замер, три числа — на них
ссылаются ожидания в разделах 4, 5, 9 и 12.

```bash
$SSH '/opt/contextd/.venv/bin/python -' <<'PY'
import json, sqlite3, sqlite_vec, urllib.request
h = json.load(urllib.request.urlopen("http://localhost:8090/health", timeout=10))
c = sqlite3.connect("file:/srv/contextd/context.db?mode=ro", uri=True, timeout=10)
keys = c.execute("select count(*) from fact_keys").fetchone()[0]
c.enable_load_extension(True); sqlite_vec.load(c); c.enable_load_extension(False)
vec = c.execute("select count(*) from fact_vec").fetchone()[0]
orph = c.execute("select count(*) from fact_vec "
                 "where fact_id not in (select id from facts)").fetchone()[0]
print(f"FACTS0={h['facts']} KEYS={keys} VEC0={vec} ORPH0={orph}")
PY
```
Ожидание: одна строка вида `FACTS0=110687 KEYS=110687 VEC0=79257 ORPH0=50131`.
`KEYS` должен совпасть с `FACTS0`; `ORPH0` — 50 131, если никто не звал `/forget`.
Записать строку в блокнот.

Рядом — что журнал жив и пишется:

```bash
$SSH 'journalctl -u contextd --since "-20 min" --no-pager | tail -3'
```
Ожидание: строки `recall_hook` (новых записей может не быть — сервис тихий).

## 4. Копия базы без остановки сервиса

**Почему не `cp` и не `scp` живого файла:** база в WAL, сервис открывает соединение на
запрос и закрывает его (файлов `-wal`/`-shm` в каталоге между запросами нет — проверено).
`cp` поймает страницы в произвольный момент, а свежие транзакции может не увидеть вовсе.
`sqlite3.Connection.backup` читает через сам SQLite под shared-lock и отдаёт согласованный
снимок, не мешая писателям.

**4.1 Положить скрипт копирования в `/tmp` — один раз на выкат.** Дальше он вызывается
с путём копии как аргументом: разделы 4, 5 и 6 используют его же.

```bash
$SSH 'cat > /tmp/ctxbackup.py' <<'PY'
import os, sqlite3, sys, time

SRC = "/srv/contextd/context.db"
DST = sys.argv[1]
if os.path.exists(DST):
    sys.exit(f"{DST} уже есть — выберите другое имя")

src = sqlite3.connect(f"file:{SRC}?mode=ro", uri=True, timeout=10)
before = {t: src.execute(f"select count(*) from {t}").fetchone()[0]
          for t in ("facts", "fact_keys", "facts_fts")}

t0 = time.time()
dst = sqlite3.connect(DST)
src.backup(dst, pages=4096, sleep=0.05,
           progress=lambda st, left, total: print(f"  осталось {left}/{total}", flush=True))
dst.close(); src.close()
print(f"готово за {time.time() - t0:.1f} с, {os.path.getsize(DST)} байт")

chk = sqlite3.connect(DST)
print("quick_check:", chk.execute("pragma quick_check").fetchall())
after = {t: chk.execute(f"select count(*) from {t}").fetchone()[0]
         for t in ("facts", "fact_keys", "facts_fts")}
print("до:      ", before)
print("в копии: ", after)
print("совпадает:", before == after)
chk.close()
PY
$SSH '/opt/contextd/.venv/bin/python -m py_compile /tmp/ctxbackup.py && ls -l /tmp/ctxbackup.py'
```
Ожидание: `-rw-r--r-- … /tmp/ctxbackup.py`, ошибок компиляции нет.

**4.2 Снять копию-стенд** (пойдёт под сухой прогон в разделе 5).

```bash
$SSH '/opt/contextd/.venv/bin/python /tmp/ctxbackup.py /srv/contextd/backup-manual/dry.db'
```
Ожидание: строки `осталось …` до `осталось 0/…`, затем `готово за … с, 2630… байт`,
`quick_check: [('ok',)]`, `совпадает: True`.

**4.3 Критерии копии** — все три обязательны, иначе копия не годится ни для стенда, ни
для отката:

- `quick_check: [('ok',)]` — любой другой вывод значит копия битая, повторить с другим именем;
- `facts`, `fact_keys`, `facts_fts` в копии равны источнику;
- размер ≥ 2,4 ГиБ (сейчас база 2,45 ГиБ).

Дополнительно — векторы в копии живы (shadow-таблицы `vec0` копируются теми же страницами).
Скрипт читается со stdin, чтобы не путаться с кавычками:

```bash
$SSH '/opt/contextd/.venv/bin/python - /srv/contextd/backup-manual/dry.db' <<'PY'
import sqlite3, sqlite_vec, sys
c = sqlite3.connect(sys.argv[1])
c.enable_load_extension(True); sqlite_vec.load(c); c.enable_load_extension(False)
print("vec", c.execute("select count(*) from fact_vec").fetchone()[0],
      "orphans", c.execute("select count(*) from fact_vec "
                           "where fact_id not in (select id from facts)").fetchone()[0])
PY
```
Ожидание: `vec VEC0 orphans ORPH0` — числа из 3.4 (на 23:39 было `vec 79257 orphans 50131`).
Главное здесь — что `vec` совпало с `VEC0`: shadow-таблицы `vec0` скопировались целиком.

**4.4 Записать `sha256sum` копии** в блокнот — он не изменится, если копию никто не трогал.

```bash
$SSH 'sha256sum /srv/contextd/backup-manual/dry.db'
```

## 5. Сухой прогон нового кода на копии (порт 8098)

Доказывает, что новый файл стартует и миграция проходит — до того, как это увидят клиенты.
Стенд слушает только `127.0.0.1:8098` и работает только с копией.

**5.1 Разложить файл.**

```bash
scp -i ~/.ssh/id_ed25519_srvai server/contextd.py user@192.168.88.161:/tmp/contextd-803bed9.py
$SSH 'mkdir -p /tmp/dry803bed9 && cp -f /tmp/contextd-803bed9.py /tmp/dry803bed9/contextd.py && md5sum /tmp/dry803bed9/contextd.py'
```
Ожидание: md5 = md5 локального файла из 3.3.

**5.2 Запустить стенд** (копия `dry.db`, эмбеддер и qdrant выключены, чтобы стенд ничего
не писал наружу).

```bash
$SSH 'cd /tmp/dry803bed9 && CONTEXTD_DB=/srv/contextd/backup-manual/dry.db \
   CONTEXTD_EMBED_URL= CONTEXTD_QDRANT_URL= CONTEXTD_TOKEN= \
   timeout 300 /opt/contextd/.venv/bin/python -m uvicorn contextd:app \
   --host 127.0.0.1 --port 8098 --no-access-log > /tmp/dry803bed9/log 2>&1 & echo started'
```
Ожидание: `started`; процесс погаснет сам через 300 с.

**5.3 Дождаться и снять `/health` стенда.**

```bash
$SSH 'for i in $(seq 1 30); do sleep 5; curl -sf -m 2 http://127.0.0.1:8098/health >/dev/null && break; done
curl -s http://127.0.0.1:8098/health; echo; grep -E "миграция|vectors qdrant" /tmp/dry803bed9/log'
```
Ожидание: через 60–80 с health новой формы, `vec_orphans: 0`, `vec_rows = VEC0 − ORPH0`
(на момент замера 79 257 − 50 131 = 29 126), в логе три строки миграции из раздела 1.

**5.4 Погасить стенд и убрать копию-стенд** (она уже мигрирована — для отката не годится).

```bash
$SSH 'pkill -f "port 809[8]"; sleep 2; rm -f /srv/contextd/backup-manual/dry.db*; df -h /srv/contextd | tail -1'
```

**Стенд не поднялся или миграция упала — на прод не идём.** Разбираться по логу
`/tmp/dry803bed9/log` (раздел 10).

## 6. Копия для отката (сразу перед рестартом)

**6.1** Тем же скриптом из 4.1, имя с датой:

```bash
$SSH '/opt/contextd/.venv/bin/python /tmp/ctxbackup.py /srv/contextd/backup-manual/ctx-pre-803bed9-'$(date +%Y%m%d-%H%M)'.db'
```
Ожидание: `quick_check: [('ok',)]`, `совпадает: True`. `sha256sum` записать.

**6.2** Эту копию **не трогать** до объявления выката успешным — она единственная точка
возврата базы. Окно между 6.1 и рестартом держите коротким: всё записанное после снимка
при откате базы будет потеряно.

## 7. Подмена бинаря

**7.1 Сверить md5** на сервере с локальным.

```bash
$SSH 'md5sum /tmp/contextd-803bed9.py'
```

**7.2 Бэкап текущего файла** (в `/opt/contextd` уже ~20 старых `.bak`, новый — один и с
понятным именем).

```bash
$SSH 'cp -p /opt/contextd/contextd.py /opt/contextd/contextd.py.bak-pre-803bed9 && md5sum /opt/contextd/contextd.py.bak-pre-803bed9'
```
Ожидание: `c35db112ca22e875cb1d6b4289a5c854` — это ровно `65c3da3`.

**7.3 Положить новый и проверить компиляцию.**

```bash
$SSH 'install -m 664 /tmp/contextd-803bed9.py /opt/contextd/contextd.py && md5sum /opt/contextd/contextd.py && /opt/contextd/.venv/bin/python -m py_compile /opt/contextd/contextd.py && echo COMPILE_OK'
```
Ожидание: md5 = `07508abbb15ced6a7d444e4b3a9d1187`, `COMPILE_OK`. Права `664 user:user` —
`install` под `user` работает без root.

Работающий процесс держит старый код в памяти: подмена файла сама по себе ничего не меняет
и ничего не ломает. Новый код подхватится на следующем старте.

## 8. Рестарт без root (kill MainPID)

`sudo -n` не работает, поэтому это основной путь.

```bash
$SSH 'systemctl show -p MainPID -p NRestarts --value contextd'
```
Ожидание: две строки, pid ≠ 0 (на момент замера 506083, NRestarts=4).

**8.1 Отправить SIGTERM главному процессу.**

```bash
$SSH 'pid=$(systemctl show -p MainPID --value contextd); [ "$pid" != "0" ] && kill "$pid" && echo "SIGTERM -> $pid"'
```
Что происходит: uvicorn ловит SIGTERM, гасит сервер, выходит с кодом 0; `Restart=always`
поднимает новый процесс через `RestartSec=3`; `_migrate()` работает ~57 с.

Из этих 57 с — **46–55 с на одну транзакцию** `DELETE FROM fact_vec WHERE fact_id NOT IN
(facts)`: миграция чистит 51 383 сироты по 0,85–1,1 мс на строку. Всё остальное вместе
меньше секунды; WAL при этом пикует до 215 МБ и после `close` уходит в ноль.

**VACUUM не делать.** Освободившиеся 211 МБ остаются во freelist, файл от чистки не
вырос (+2,2 МБ), страницы переиспользуются. VACUUM потребует ещё ~2,7 ГБ свободного
места и минуты записи ради нуля. Повторный старт на доведённой схеме стоит 2,7 с —
«первый старт» бывает один раз.

Читатели миграцию не замечают: замер с параллельным клиентом — 86 запросов из 86
прошли, максимум 4,5 мс (WAL). Писатели получают `database is locked` мгновенно, но
порт в это время ещё не слушается — на практике их нет.

**8.2 Ждать готовности** (не `is-active`!).

```bash
$SSH 'for i in $(seq 1 40); do sleep 3; if curl -sf -m 2 localhost:8090/health >/dev/null; then echo "поднялся за ~$((i*3)) с"; break; fi; done'
```
Ожидание: `поднялся за ~60–90 с`. Всё это время curl даёт `connection refused` — норма.

Правила, без которых путь опасен:

- **Не `pkill -f contextd`** — шаблон совпадёт с собственной командой ssh (проверено:
  `pgrep -af "port 8090"` в той же команде возвращает сам `bash -c`). Для счёта процессов —
  `ss -ltnp | grep ':8090'`.
- **Не `pkill -f uvicorn`** — на хосте ещё четыре uvicorn: ctxproxy 8088, ctxagent 8091,
  open-webui 8080, стенд 8097.
- **`Restart=always` + `StartLimitBurst=5` за 60 с**: пять падений за минуту → `start-limit-hit`,
  юнит мёртв. `systemctl reset-failed` и `systemctl start` требуют root, которого нет.
  Отсюда правило: **один kill на выкат**. Если после него процесс упал на импорте — сначала
  верните `.bak` (раздел 10) и только потом думайте о старте; поднять остановленный юнит
  без root нельзя.
- `TimeoutStopSec` не задан → если процесс не умер за 90 с, systemd добьёт его SIGKILL.

Если root под рукой (интерактивный `sudo -v` проходит): `sudo systemctl restart contextd`.
`reload` не поможет — `CanReload=no`.

## 9. После старта: что проверить

**9.1 `/health` отвечает и новой формы.**

```bash
$SSH 'curl -s localhost:8090/health | /opt/contextd/.venv/bin/python -m json.tool'
```

| Поле | Ожидание | Что значит отклонение |
|---|---|---|
| `ok` | `true` | `false` — сервис живёт, но что-то внутри сломано |
| `facts` | ≥ `FACTS0` (сейчас 110 687) | меньше — кто-то зовёт `/forget`; ровно `FACTS0` — с момента снимка ничего не писали; больше — норма, ingest не останавливали |
| `pinned` | 3 | |
| `expired` | 0 | старым записям TTL не проставляется, гаснуть нечему |
| `due_review` | 0 | то же |
| `with_ttl` | 0 | TTL получат только новые записи — норма, а не сбой миграции |
| `entities` | 0 | таблица `fact_entity` создана пустой |
| `entities_pending` | равно `facts` | у всех фактов `ent_at IS NULL`; бэкфилл — отдельный `POST /entity_backfill`, в этот выкат не входит |
| `vectors` | `true` | `false` — эмбеддер или оба векторных бэкенда недоступны |
| `qdrant` | `false` | стало `true` — коллекция создалась на старте (`PUT` в `_ensure_qdrant`), новые векторы уходят в qdrant. Не ошибка, но зафиксируйте отдельно |
| `qdrant_points` | `null` при `qdrant:false` | |
| `sqlite_vec` | `true` | `false` — расширение не загрузилось, поиск только лексикой |
| `vec_error` | `null` | строка — текст исключения, читать её, а не гадать |
| `vec_rows` | `VEC0 − ORPH0` (79 257 − 50 131 = **29 126**) | меньше — миграция удалила лишнее; сильно больше — росли сироты |
| `vec_orphans` | **0** | не 0 — миграция не дошла до удаления сирот, главный признак неудачи |
| `db` | `/srv/contextd/context.db` | не тот путь — юнит смотрит не туда |

Ключи нового ответа по порядку: `ok, facts, pinned, expired, due_review, with_ttl, entities,
entities_pending, vectors, qdrant, qdrant_points, sqlite_vec, vec_error, vec_rows,
vec_orphans, metrics, db`. **Если `vec_orphans` в ответе нет — работает старый код.**

**9.2 Миграция прошла** — в журнале три строки из раздела 1.

```bash
$SSH 'journalctl -u contextd --since "-10 min" --no-pager | grep -E "миграция|vectors qdrant|tartup|rror|locked|no such"'
```
Ожидание (примерно в этом порядке):

```
contextd: миграция — TTL (expires_at/review_after/counters)
contextd: миграция — facts.ent_at (сущности)
contextd: миграция — убрано 50131 сиротских векторов   ← число равно ORPH0 из 3.4
contextd: vectors qdrant=False sqlite_vec=True
Application startup complete.
```
Число удалённых сирот должно совпасть с `ORPH0` из 3.4 (= `orphans` из 4.3). Строк `no such column`,
`database is locked`, `Traceback` быть не должно.

**9.3 Сирот ноль** — либо `vec_orphans: 0` в 9.1, либо напрямую по базе.

```bash
$SSH '/opt/contextd/.venv/bin/python -' <<'PY'
import sqlite3, sqlite_vec
c = sqlite3.connect("file:/srv/contextd/context.db?mode=ro", uri=True, timeout=10)
c.enable_load_extension(True); sqlite_vec.load(c); c.enable_load_extension(False)
print(c.execute("select count(*) from fact_vec "
                "where fact_id not in (select id from facts)").fetchone()[0])
PY
```
Ожидание: `0`. Запрос занимает ~60 мс (замер до выката) — долгой паузы быть не должно.

**9.4 На 8090 ровно один процесс** (и он на боевой базе).

```bash
$SSH 'ss -ltnp | grep ":8090"; pgrep -af "port 809[0]"'
```
Ожидание: одна строка `LISTEN … 0.0.0.0:8090 … users:(("uvicorn",pid=…))` и один процесс.
Скобки в шаблоне `809[0]` обязательны: без них `pgrep` находит собственную строку ssh.

На хосте есть лишний, но безобидный второй инстанс: pid 505580, порт 8097, `cwd=/tmp/ctxrun`,
`CONTEXTD_DB=/tmp/ctx_test2.db`, живёт с 26.11. Он на другой базе, бою не мешает и схему
не ломает — но `/health` на 8097 показывает стенд, а не прод. Если он мешает считать
процессы, гасите его отдельно (`kill 505580`), не путая с 506083.

**9.5 Функциональный smoke** — поиск реально работает.

```bash
$SSH 'TOKEN=$(grep -m1 "^CONTEXTD_TOKEN=" /etc/contextd/contextd.env | cut -d= -f2-)
curl -s -G localhost:8090/recall --data-urlencode "q=сопло" --data-urlencode "limit=2" \
     -H "x-context-token: $TOKEN" | head -c 300; echo'
```
Ожидание: JSON с `matched:true` и непустым `items`. `401` — токен не прочитался (файл
`640 root:user`, `user` читает по группе); `matched:false` — смотреть `reason`.

**9.6 Рестартов не прибавилось и юнит в норме.**

```bash
$SSH 'systemctl show -p NRestarts -p MainPID contextd; systemctl status contextd --no-pager | head -6'
```
Ожидание: `NRestarts` вырос ровно на 1 относительно 8.1 (был 4), `active (running)`.

## 10. Если не поднялся

Сначала журнал — строка почти всегда называет причину.

```bash
$SSH 'journalctl -u contextd --since "-15 min" --no-pager | tail -40'
$SSH 'systemctl status contextd --no-pager | head -12'
$SSH 'ss -ltnp | grep ":8090"'
```

| Строка в journal | Что значит | Что делать |
|---|---|---|
| `ModuleNotFoundError: No module named 'contextd'` | uvicorn не нашёл модуль: не тот `WorkingDirectory` или файл переименован | `systemctl cat contextd` → `WorkingDirectory=/opt/contextd`, там должен лежать `contextd.py` |
| `SyntaxError` / `ImportError` / `AttributeError` на импорте | файл битый или недоотправлен | вернуть `.bak` (ниже) |
| `sqlite3.OperationalError: no such column: …` | код новее схемы, т.е. `_migrate()` не дошла до этой колонки | смотреть выше по логу, где упала первая ошибка |
| `sqlite3.OperationalError: database is locked` | на базе второй писатель или долгий чужой процесс | `pgrep -af contextd` — на боевой базе должен быть один; стенд 8097 живёт на `/tmp/ctx_test2.db` и не виноват |
| `OSError: [Errno 98] address already in use` | 8090 занят: старый процесс не умер | `ss -ltnp \| grep :8090` → кто держит → `kill <pid>` |
| `contextd: sqlite-vec disabled (…)` | расширение не загрузилось, векторы выключены | `/health` покажет `sqlite_vec:false` и текст в `vec_error`; поиск живёт на FTS — не повод откатывать, но зафиксировать |
| `contextd: qdrant unavailable (…)` | `PUT` коллекции не прошёл (при `qdrant:false` это норма) | ничего, пока `vectors:true` |
| `start-limit-hit` / `Start request repeated too quickly` | юнит исчерпал 5 рестартов за 60 с и стоит | без root не поднять: `reset-failed` + `start` только через sudo |
| `connection refused` дольше 2 минут, процесс жив | миграция идёт дольше замера | `ps -o etime,args -p $(systemctl show -p MainPID --value contextd)` и `df -h` (214 МБ WAL не влезли?) |

**Откат бинаря** (работает, пока процесс жив или пока юнит ещё перезапускается):

```bash
$SSH 'cp -p /opt/contextd/contextd.py.bak-pre-803bed9 /opt/contextd/contextd.py && md5sum /opt/contextd/contextd.py'
$SSH 'pid=$(systemctl show -p MainPID --value contextd); [ "$pid" != "0" ] && kill "$pid" && echo "SIGTERM -> $pid"'
```
Ожидание: md5 снова `c35db112…`; через ~5 с `/health` отвечает **старой** формой — без
`vec_orphans` и `entities`. Это и есть признак, что вернулся старый код.

Если юнит уже в `start-limit-hit` (процесса нет), файл откатить всё равно, но поднять
сервис сможет только root. Поэтому `sudo -v` в интерактивной ssh-сессии проверяется
до выката, а не в момент аварии.

## 11. Откат базы

Нужен только если новая версия испортила данные. Схема обратно совместима: старый код
проверяет наличие колонок и лишние игнорирует, поэтому обычно достаточно откатить бинарь
и оставить базу как есть (вернётся только накопление сирот — тот самый баг, который
чинит выкат).

Полный откат базы требует **остановить юнит**, а это root:

```bash
sudo systemctl stop contextd
sudo mv /srv/contextd/context.db /srv/contextd/context.db.broken-$(date +%Y%m%d-%H%M)
sudo cp /srv/contextd/backup-manual/ctx-pre-803bed9-<дата>.db /srv/contextd/context.db
sudo rm -f /srv/contextd/context.db-wal /srv/contextd/context.db-shm
sudo chown user:user /srv/contextd/context.db
sudo systemctl start contextd
```

Без root этот путь недоступен: подменить файл под работающим процессом нельзя (он держит
дескрипторы и своё состояние SQLite), а `kill` возвращает процесс через 3 с — за это время
2,45 ГиБ не скопировать. Поэтому решение «откатывать базу или нет» принимается до выката,
а не в момент аварии.

Потеря при откате базы — всё, что записали после снимка 6.1: обычно один-два прогона
`session-ingest`.

## 12. Порядок одним взглядом

1. `df` ≥ 6G, таймер `session-ingest` только что отработал, `sudo -v` проверен, `FACTS0/VEC0/ORPH0` записаны.
2. Копия `dry.db`: `quick_check: ok`, счётчики совпали, sha256 записан.
3. Стенд 8098 на `dry.db`: миграция, `vec_orphans: 0`, `vec_rows = VEC0 − ORPH0`. Погасить, копию удалить.
4. Копия `ctx-pre-803bed9-<дата>.db`: `quick_check: ok`, sha256 записан.
5. `md5` → `.bak-pre-803bed9` (`c35db112…`) → `install` нового → `COMPILE_OK`.
6. `kill $(systemctl show -p MainPID --value contextd)`, ждать health ≤ 90 с.
7. `/health`: `vec_orphans: 0`, `vec_rows = VEC0 − ORPH0`, `sqlite_vec: true`, `entities_pending = facts`.
8. Journal: три строки миграции + `Application startup complete`, без `locked`/`no such`.
9. Один процесс на 8090 и на базе; `/recall` отдаёт `matched:true`.
10. Копию из п.4 хранить, пока выкат не проживёт сутки.
