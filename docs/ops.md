# Эксплуатация

## Установка

```bash
sudo install -d /opt/contextd /srv/contextd /etc/contextd
python3 -m venv /opt/contextd/.venv
/opt/contextd/.venv/bin/pip install fastapi uvicorn httpx pydantic sqlite-vec
sudo install -m 644 server/contextd.py /opt/contextd/
sudo install -m 755 server/session_ingest.py /opt/contextd/
```

`/etc/contextd/contextd.env` (права `640`, владелец root + сервисный пользователь):

```ini
CONTEXTD_DB=/srv/contextd/context.db
CONTEXTD_TOKEN=<32+ случайных символа>
CONTEXTD_BUDGET=800
CONTEXTD_EMBED_URL=http://127.0.0.1:8081/v1/embeddings
CONTEXTD_EMBED_MODEL=bge-m3
CONTEXTD_EMBED_DIM=1024
CONTEXTD_FTS_W=1.0
CONTEXTD_VEC_W=0.5
CONTEXTD_CHAT_MAX_CHARS=900
CONTEXTD_EMBED_MAX_CHARS=1000
# CONTEXTD_RERANK_URL=http://127.0.0.1:8083/rerank
```

Веса `1.0 / 0.5` — дефолты кода. Пара `0.3 / 1.0` встречается в ранних замерах
и старых конфигах: это прежний дефолт, снятый после замеров
`docs/research/measurement-traps.md` §4.6. Переопределять их без своего замера
не стоит — состав выдачи меняется заметно.

Токен генерируется один раз:

```bash
python3 -c 'import secrets;print(secrets.token_urlsafe(32))'
```

Пустой `CONTEXTD_TOKEN` штатно выключает проверку токена (это для тестов), но
на внешнем адресе служба с ним **не стартует**: `_check_exposure()` в `lifespan`
видит `--host 0.0.0.0` без токена и падает с сообщением в журнале. Так пропущенная
строка в env-файле — это отказ стартовать, а не открытая память для всей сети.

Юнит `deploy/contextd.service`: `Restart=always`, `StartLimitBurst=5`,
`EnvironmentFile=/etc/contextd/contextd.env`, uvicorn с `--no-access-log`
(доступ пишется в journal и там же теряется в шуме).

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now contextd
systemctl status contextd
```

## Перезапуск без sudo

Юнит работает от имени `user`, но `systemctl restart` требует root. Если root под
рукой только через пароль, работает такой приём:

```bash
pid=$(systemctl show -p MainPID --value contextd)
kill "$pid"          # Restart=always поднимет новую версию через ~3 с
```

Не `pkill -f contextd`: шаблон совпадёт с собственной командой ssh и убьёт сессию.

## Диагностика

```bash
curl -s localhost:8090/health | jq
journalctl -u contextd -n 50 --no-pager
journalctl -u contextd | grep recall_hook | tail -5   # n, длина запроса, темы
```

`/health` отвечает даже когда векторная часть мертва:

| Поле | Норма | Что значит отклонение |
|---|---|---|
| `vectors` | `true` | `false` — нет `CONTEXTD_EMBED_URL` или ни один бэкенд не поднялся |
| `sqlite_vec` | `true` | `false` — `sqlite-vec` не установлен: поиск только лексикой |
| `facts` | растёт | падает — кто-то зовёт `/forget` (индексаторы делают это штатно) |

Журнал `recall_hook` пишет `n`, длину запроса и темы, без текста — этого хватает,
чтобы понять, сработал хук или нет.

## Тюнинг выдачи

Порядок, который избавляет от гадания:

1. Снять baseline: `bench/recall_bench.py --gold bench/gold.json` (попал/не попал).
2. Менять по одному: `fts_w`, `max_chars`, `per_topic`, `budget`.
3. Сравнить MRR и gold-hit, а не «на глаз».
4. Дефолты менять только если улучшение держится на двух наборах запросов.

Известные безопасные диапазоны: `fts_w` 0.15–0.5 (ниже 0.15 роняет gold-кейс),
`max_chars` 200–400, `per_topic` 2–3, `budget` 350–800.

## Тесты и CI

Тесты гоняются локально и на GitHub; на Forgejo автозапуска нет, и это осознанно.

| Где | Что | Почему так |
|---|---|---|
| Локально: `scripts\check.cmd` | `py_compile` всех серверных и инжест-модулей + `pytest tests -q` | основной контроль перед пушем; занимает ~30 с |
| GitHub Actions: `.github/workflows/ci.yml` | те же шаги на Python 3.12 и 3.13 | Forgejo-инстанс без runner'а; заводить второй сервис ради прогона тестов дороже, чем смысл |
| Forgejo | только хранение и история | основной ремоут для проекта |

Расхождения, которые надо помнить:

- прод и индексаторы работают на **Python 3.14**, CI проверяет 3.12/3.13; тесты
  написаны так, чтобы проходить на всех трёх (никаких новых синтаксисов, только
  stdlib), но версия на проде CI не покрыта.
- `dsh_sessions.py` требует `zstandard` (`ingest/requirements.txt`), в CI-зависимостях
  сервера её нет — этот индексатор проверяется только `py_compile`.

## Сроки и ревью записи

Три временные колонки отвечают на разные вопросы, путать их нельзя:

* `invalid_at` — «перестало быть правдой»: погашено новой версией или
  `/verify outdated`, в обычную выдачу не идёт, в историю — да;
* `expires_at` — «устарело само»: TTL, запись не выдаётся, физически остаётся;
* `review_after` — «пора перепроверить»: выдаётся как обычно, с `stale: true`.

`review_after = verified_at + срок по типу`:

| класс типов | срок | env |
|---|---|---|
| `settings`/`config`/`preference` | 30 дней | `CONTEXTD_REVIEW_FAST` |
| `fact`/`decision`/`discovery`/`pattern` | 60 дней | `CONTEXTD_REVIEW_MID` |
| `architecture`/`bugfix`/`policy`/`skill`/`chat` | 180 дней | `CONTEXTD_REVIEW_SLOW` |
| следы хода (`reasoning`/`tool`/`trace`) | не проверяются | — |

Просроченная запись не удаляется и не прячется: `/recall` и `/recall_hook`
помечают её (`stale: true`, в хуке — `[stale]`), а `/stale` отдаёт список.
Дальше её подтверждают (`POST /verify confirm`), гасят (`outdated`) или
подтверждают по источнику (`POST /source/verify` — индексатор видит, что
файл не изменился).

Первая простановка сроков старым записям размазана: `review_after` = сейчас
+ (`id % срок_типа` + 1) дней, чтобы в день выката не проснулась вся база
разом. Дальше срок двигают только подтверждения.

## Схема с эмбеддером

```bash
llama-server -m /srv/models/bge-m3-q8.gguf --embeddings -c 8192 --port 8081
```

`CONTEXTD_EMBED_URL=http://127.0.0.1:8081/v1/embeddings`, `CONTEXTD_EMBED_DIM=1024`.
Модель принимает **не больше 512 токенов** на вход — поэтому индексаторы режут
чанки до 700 символов, а сервис на длинный или плотный текст (код, CJK, длинные
URL) делит вход рекурсивно: сначала по `CONTEXTD_EMBED_MAX_CHARS=800`, при
повторном отказе — ещё пополам, до трёх уровней, векторы частей усредняются и
нормализуются. Успешное деление видно в `/health` как `metrics.embed_split`.
Отказы, которые не лечатся делением, считаются в `metrics.embed_fail`.

На CPU (i3-4170T) один эмбеддинг ~140 мс, то есть `/recall` упирается в него.
Если задержка критична — кешировать эмбеддинг запроса или держать модель на GPU
с Vulkan.

**Модель запоминается в базе.** На первом старте `_sync_embed_meta` пишет
`embed_model`/`embed_dim` в таблицу `meta`. Если потом в env поставить другую
модель или размерность, `/health` поднимет `embed_mismatch: true`, а
инкрементальный `/reindex` начнёт отвечать `400` (векторы двух моделей
несовместимы). Пересчёт: `POST /reindex?force=true` — сотрёт векторы, обновит
метаданные и посчитает заново. Возврат к прежней модели тоже снимает флаг.
Проверка после смены: `/health` → `embed_mismatch: false` и `vec_rows` растёт.

## Бэкап

```bash
sqlite3 /srv/contextd/context.db ".backup /srv/contextd/backups/ctx-$(date +%F).db"
find /srv/contextd/backups -name 'ctx-*.db' -mtime +14 -delete
```

`.backup`, а не `cp`: на живой базе с WAL копия файла может поймать половину
транзакции. Восстановление — остановить сервис, положить файл, запустить.

## Обслуживание

```sql
-- инварианты
select (select count(*) from facts) facts,
       (select count(*) from facts_fts) fts,
       (select count(*) from fact_keys) keys;

-- мусор, который почему-то прошёл
select id, kind, length(text), substr(text,1,60) from facts
 where length(text) < 40 and kind not in ('fact','constraint') limit 20;
```

`VACUUM` — только после массовых удалений и **на остановленном сервисе**, иначе
блокировка на минуты. Перед `VACUUM` — бэкап: база на 177 МБ требует свободного
места под копию.

## Рост

| Что растёт | Оценка |
|---|---|
| `facts` + `facts_fts` | ~2.5 КБ на запись |
| `fact_vec` | ~4 КБ на запись (1024 float32) |
| `ingest_queue` | только невыполненные задачи; завершённые удаляются сразу |

Очередь раньше была журналом и стала главным пожирателем: на боевой базе
1,46 млн строк, все `done`, 927 МБ — больше, чем текст всех фактов (61 МБ).
С версии с prune `_queue_mark(qid, 'done')` удаляет строку, а `_queue_prune()`
вычищает `error` и застрявшие `running` старше `CONTEXTD_QUEUE_KEEP_DAYS`
(по умолчанию сутки, `0` отключает): на старте из `_migrate()` и раз в
`CONTEXTD_QUEUE_PRUNE_EVERY` секунд (600) из воркера. Пока снос был только на
старте, между рестартами журнал снова рос — ровно тот же сценарий, что и с
успешными строками. Битый payload воркер не вешает: `_claim` разбирает JSON
**до** отметки `running` и кладёт нечитаемую строку в `error` с причиной —
раньше один испорченный payload оставлял в `running` всю пачку до рестарта.
Замер на копии боевой базы:
`DELETE` 1 194 513 строк — **38,7 с**, файл от этого не уменьшается сам
(страницы уходят в свободный список и переиспользуются). Чтобы вернуть место
на диск, нужен `VACUUM` — вручную, на остановленном сервисе, с запасом места
под копию базы. Замер на той же копии: **2501,9 → 934,9 МБ за 41,8 с**
(`quick_check ok`, 110 248 фактов и 29 015 векторов на месте).

Первый старт новой версии на большой базе — не мгновенный: миграция с чисткой
сирот заняла **57 с** (48 из них — удаление 51 383 сиротских векторов), плюс
чистка очереди ~39 с, итого **полторы-две минуты** простоя. Пик WAL
214 МБ, нужно ~300 МБ свободного места. Читатели при этом не блокируются,
писатели получают `database is locked` на секунды-минуты, а второй процесс на
той же базе ломает схему — поэтому рестарт только через юнит, не «второй
uvicorn рядом». Подробный чеклист — `deploy/first-start.md`.

До сотен тысяч записей SQLite-подход жив: FTS5 и `vec0` работают по индексу.
Дальше — вопрос не скорости, а качества: 100 тыс. чанков чата утопят ручные факты,
и понадобится либо более жёсткая тематизация, либо отдельная коллекция.

## Что делать, когда не отвечает

1. `systemctl is-active contextd` — `failed` или `activating`.
2. `journalctl -u contextd -n 40` — чаще всего `no such column` после миграции или
   `Address already in use`.
3. `ss -ltnp | grep :8090` — слушает ли порт.
4. `sqlite3 /srv/contextd/context.db 'select 1'` — открывается ли база вообще
   (битый WAL лечится `pragma wal_checkpoint(TRUNCATE)`).
5. Если юнит в `Start request repeated too quickly`: `systemctl reset-failed
   contextd` и только потом `start` — без сброса счётчика он не поднимется даже
   после исправления.
