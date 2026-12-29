# Эксплуатация

## Установка

```bash
sudo install -d /opt/anamnesis /srv/anamnesis /etc/anamnesis
python3 -m venv /opt/anamnesis/.venv
/opt/anamnesis/.venv/bin/pip install fastapi uvicorn httpx pydantic sqlite-vec
sudo install -m 644 server/anamnesis.py /opt/anamnesis/
sudo install -m 755 server/session_ingest.py /opt/anamnesis/
```

`/etc/anamnesis/anamnesis.env` (права `640`, владелец root + сервисный пользователь):

```ini
ANAMNESIS_DB=/srv/anamnesis/context.db
ANAMNESIS_TOKEN=<32+ случайных символа>
ANAMNESIS_BUDGET=800
ANAMNESIS_EMBED_URL=http://127.0.0.1:8081/v1/embeddings
ANAMNESIS_EMBED_MODEL=bge-m3
ANAMNESIS_EMBED_DIM=1024
ANAMNESIS_FTS_W=1.0
ANAMNESIS_VEC_W=0.5
ANAMNESIS_CHAT_MAX_CHARS=900
ANAMNESIS_EMBED_MAX_CHARS=800
# ANAMNESIS_RERANK_URL=http://127.0.0.1:8083/rerank
```

Веса `1.0 / 0.5` — значения по умолчанию. Меняйте их только после собственных
замеров: состав выдачи меняется заметно.

Токен генерируется один раз:

```bash
python3 -c 'import secrets;print(secrets.token_urlsafe(32))'
```

Пустой `ANAMNESIS_TOKEN` отключает проверку токена (режим для тестов и локального
запуска). При этом `_check_exposure()` в `lifespan` отклоняет запуск с не-loopback
адресом в `--host` и завершает старт с ошибкой в журнале. Пропущенная строка в
env-файле не открывает память для сети.

Юнит `deploy/anamnesis.service`: `Restart=always`, `StartLimitBurst=5`,
`EnvironmentFile=/etc/anamnesis/anamnesis.env`, uvicorn с `--no-access-log`;
access-лог не ведётся.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now anamnesis
systemctl status anamnesis
```

## Перезапуск без sudo

Юнит работает от имени `user`, но `systemctl restart` требует root. Если root под
рукой только через пароль, работает такой приём:

```bash
pid=$(systemctl show -p MainPID --value anamnesis)
kill "$pid"          # Restart=always поднимет новую версию через ~3 с
```

Не `pkill -f anamnesis`: шаблон совпадёт с собственной командой ssh и убьёт сессию.

## Диагностика

```bash
curl -s localhost:8090/health | jq
journalctl -u anamnesis -n 50 --no-pager
journalctl -u anamnesis | grep recall_hook | tail -5   # n, длина запроса, темы
```

`/health` отвечает даже когда векторная часть мертва:

| Поле | Норма | Что значит отклонение |
|---|---|---|
| `vectors` | `true` | `false` — нет `ANAMNESIS_EMBED_URL` или ни один бэкенд не поднялся |
| `sqlite_vec` | `true` | `false` — `sqlite-vec` не установлен: поиск только лексикой |
| `facts` | растёт | падает — кто-то зовёт `/forget` (индексаторы делают это штатно) |

Журнал `recall_hook` пишет `n`, длину запроса и темы, без текста — этого хватает,
чтобы понять, сработал хук или нет.

## Тюнинг выдачи

Порядок, который избавляет от гадания:

1. Снять baseline на своём контрольном наборе (попал/не попал), с `track_hits=false`.
2. Менять по одному: `fts_w`, `max_chars`, `per_topic`, `budget`.
3. Сравнить MRR и gold-hit, а не «на глаз».
4. Дефолты менять только если улучшение держится на двух наборах запросов.

Известные безопасные диапазоны: `fts_w` 0.15–0.5 (ниже 0.15 роняет gold-кейс),
`max_chars` 200–400, `per_topic` 2–3, `budget` 350–800.

### Граф и LLM: что проверить после обновления

1. После рестарта новые таблицы создаются сами. Старые факты достраивает
   фоновый `_graph_backfill_loop` (порции по `ANAMNESIS_GRAPH_BACKFILL_BATCH`,
   пауза между порциями ~2 с, пока `pending_facts` не станет 0). На большой
   базе это занимает время и немного CPU; прогресс —
   `GET /graph/stats` (`pending_facts`, `nodes`, `edges`). Ускорить/повторить:
   `POST /graph/backfill?max_batches=20`. Отключить фон:
   `ANAMNESIS_GRAPH_AUTO_BACKFILL=0` (тогда только ручной вызов).
2. Графовый канал recall по умолчанию выключен. Включайте только при необходимости:
   `ANAMNESIS_GRAPH_W=0.2…0.3`, `ANAMNESIS_GRAPH_HOPS=2`; сравните `hits@5/MRR`
   на своём контрольном наборе до/после на своей базе. `graph_w` можно передать
   только на один запрос для пилотного замера. Ограничители от хабов:
   `ANAMNESIS_GRAPH_MAX_DEGREE` (250), `ANAMNESIS_GRAPH_MAX_FRONTIER` (250) —
   уменьшайте при избыточной задержке, но тогда часть связей будет не достигнута.
   `graph_w=0` гарантированно не запускает графовый запрос.
3. LLM выключена, пока не заданы `ANAMNESIS_LLM_URL` и `ANAMNESIS_LLM_MODEL`.
   Проверка без записи: `POST /llm/consolidate?fact_id=<id>&dry_run=true` и
   `POST /llm/dream?dry_run=true`. Затем статус — `GET /llm/status`:
   `enabled`, `queue`, `last_job`. Первый реальный запуск лучше делать на
   одном факте, а не включать `ANAMNESIS_LLM_AUTO=1` на потоке.
4. Аудит решений: `GET /llm/jobs`, `GET /consolidation?action=llm-update`
   (`llm-add`, `llm-delete`, `llm-dream`, `conflict-resolve`), `GET /conflicts`.
   Автоочередь отключается `ANAMNESIS_LLM_AUTO=0` (ручные вызовы останутся),
   полное отключение — удалением URL/модели; оба изменения читаются при
   рестарте сервиса.
5. Dream по умолчанию раз в сутки (`ANAMNESIS_LLM_DREAM_EVERY=86400`); для
   ручной проверки используйте `POST /llm/dream` или уменьшите интервал в
   тестовом контексте. Он не удаляет факты и не закрывает конфликты; новые
   выводы имеют `source='llm-dream'` и связи `derived_from` к свидетельствам.
6. Бэкапы и миграции остаются прежними: новые таблицы входят в `pg_dump`/
   снимок SQLite. Перед большим backfill/включением LLM сделайте обычный
   бэкап; откат кода безопасен — старый код не читает новые таблицы.
   Подробный контракт — [graph-llm.md](graph-llm.md).

## Тесты и CI

Тесты гоняются локально и в GitHub Actions; CI — основной контроль перед
слиянием изменений.

| Где | Что | Почему так |
|---|---|---|
| Локально: `scripts/check.cmd` | `py_compile` серверных модулей + `pytest tests -q` | быстрый контроль перед изменениями |
| GitHub Actions: `.github/workflows/ci.yml` | SQLite- и PostgreSQL-тесты на Python 3.12 и 3.13, JS SDK | обязательная проверка для pull request и `main` |

CI проверяет SQLite- и PostgreSQL-тесты на Python 3.12 и 3.13 и отдельно JS SDK.
PostgreSQL — production-бэкенд; обычный локальный `pytest` — это SQLite-прогон.
PostgreSQL-тесты требуют `ANAMNESIS_BACKEND=postgres`, `ANAMNESIS_TEST_PG_DSN` и
отдельной одноразовой тестовой базы.

## Консолидация, проход и связи

**Что решает консолидация на входе.** Для отдельных утверждений
(`fact`/`decision`/`constraint`/`settings`) перед записью считается вектор и
ищутся ближайшие живые записи того же типа:

* близость ≥ `ANAMNESIS_SEM_DUP` (0.93), те же числа, та же тема → это дубль
  другими словами: новая строка не создаётся, растёт `duplicate_count`;
* близость ≥ `ANAMNESIS_SEM_NEAR` (0.78), та же тема, другие числа, тип умеет
  вытеснение → новая версия: старая гаснет, появляется связь `supersedes`;
* тот же смысл, другие числа, обычный `fact` → обе записи живы, но связаны
  `contradicts` (два устройства с похожим описанием — не версия друг друга).

Каждое решение пишется в `consolidation_log` и видно через `GET /consolidation`:
если порог оказался слишком мягким, видно, что именно слилось.

**Фоновый проход** (`ANAMNESIS_MAINTENANCE_EVERY`, по умолчанию 6 часов,
`0` — выключить) объединяет оставшиеся дубли, погашает записи с истёкшим
`expires_at`, удаляет сирот `fact_hash`/`fact_entity`/`fact_link` и пересобирает
FTS при расхождении. Ограничение на прогон — `ANAMNESIS_MAINT_PAIRS` (500)
записей.
Каждый прогон (включая `dry_run`) пишется в `maintenance_log`, смотреть —
`GET /maintenance`.

**Связи.** `related` — общие идентификаторы в той же теме (`ANAMNESIS_LINK_DF_MAX`=5000:
сущность, встречающаяся чаще, не связывает), `supersedes` — версии,
`contradicts` — похожий смысл с другими числами, `manual` — руками через
`POST /link`, `duplicate_of` — итог слияния. Автоматически связываются только
отдельные утверждения: чанки файлов и чат не связываются, иначе одна
переиндексация скилов даёт десятки тысяч рёбер. Связи удаляются вместе с
фактом.

## История версий и откат

Версии файлов-источников живут в двух таблицах: `source_version` (когда,
какой хеш, статус, предыдущая версия, заметка) и `version_chunk` (какие
чанки входили в версию). Второе обязательно: неизменившийся чанк переезжает
в новую версию, его `source_hash` меняется, и «версия по хешу» теряла бы
общие куски — дифф и откат без `version_chunk` были бы неполными.

Публикация версии (`POST /source/version`) идемпотентна: повтор того же
хеша не создаёт строку и не двигает даты. Повторный текст, который был
погашен, при публикации снова становится живым (иначе возврат файла к
прежнему содержимому оставлял бы память молчащей).

Откат (`POST /rollback`) восстановлен в памяти и ставит метку
`rollback:<path>`: публикация той же версии файла подавляется, пока файл не
изменился. Файл на диске не переписывается — это отдельное решение.

«Что говорил файл три дня назад» — `GET /version?as_of=…` или
`python scripts/ctx.py show --path … --as-of …` (текст реконструируется по
чанкам, диск не читается). Откат с записью файла на диск —
`ctx.py rollback --path … --to N --write-file <файл>`: старый файл
сохраняется как `<файл>.bak-<время>`.

Проверка целостности — `GET /doctor` или `python scripts/ctx.py doctor`.

## Сроки и ревью записи

Три временные колонки отвечают на разные вопросы, путать их нельзя:

* `invalid_at` — «перестало быть правдой»: погашено новой версией или
  `/verify outdated`, в обычную выдачу не идёт, в историю — да;
* `expires_at` — «устарело само»: TTL, запись не выдаётся, физически остаётся;
* `review_after` — «пора перепроверить»: выдаётся как обычно, с `stale: true`.

`review_after = verified_at + срок по типу`:

| класс типов | срок | env |
|---|---|---|
| `settings`/`config`/`preference` | 30 дней | `ANAMNESIS_REVIEW_FAST` |
| `fact`/`decision`/`discovery`/`pattern` | 60 дней | `ANAMNESIS_REVIEW_MID` |
| `architecture`/`bugfix`/`policy`/`skill`/`chat` | 180 дней | `ANAMNESIS_REVIEW_SLOW` |
| следы хода (`reasoning`/`tool`/`trace`) | не проверяются | — |

Просроченная запись не удаляется и не прячется: `/recall` и `/recall_hook`
помечают её (`stale: true`, в хуке — `[stale]`), а `/stale` отдаёт список.
Дальше её подтверждают (`POST /verify confirm`), гасят (`outdated`) или
подтверждают по источнику (`POST /source/verify` — индексатор видит, что
файл не изменился).

Первая простановка сроков старым записям размазана: `review_after` = сейчас
+ (`id % срок_типа` + 1) дней, чтобы после миграции сроки не наступили
одновременно у всех записей. Дальше срок двигают только подтверждения.

## Схема с эмбеддером

```bash
llama-server -m /srv/models/bge-m3-q8.gguf --embeddings -c 8192 --port 8081
```

`ANAMNESIS_EMBED_URL=http://127.0.0.1:8081/v1/embeddings`, `ANAMNESIS_EMBED_DIM=1024`.
Модель принимает **не больше 512 токенов** на вход — поэтому индексаторы режут
чанки до 700 символов, а сервис на длинный или плотный текст (код, CJK, длинные
URL) делит вход рекурсивно: сначала по `ANAMNESIS_EMBED_MAX_CHARS=800`, при
повторном отказе — ещё пополам, до трёх уровней, векторы частей усредняются и
нормализуются. Успешное деление видно в `/health` как `metrics.embed_split`.
Отказы, которые не лечатся делением, считаются в `metrics.embed_fail`.

На CPU вычисление эмбеддинга занимает заметное время и может ограничивать
задержку `/recall`. Если задержка критична — кешировать эмбеддинг запроса или
держать модель на GPU.

**Модель запоминается в базе.** На первом старте `_sync_embed_meta` пишет
`embed_model`/`embed_dim` в таблицу `meta`. Если потом в env поставить другую
модель или размерность, `/health` поднимет `embed_mismatch: true`, а
инкрементальный `/reindex` начнёт отвечать `400` (векторы двух моделей
несовместимы). Пересчёт: `POST /reindex?force=true` — сотрёт векторы, обновит
метаданные и посчитает заново. Возврат к прежней модели тоже снимает флаг.
Проверка после смены: `/health` → `embed_mismatch: false` и `vec_rows` растёт.

`ANAMNESIS_EMBED_URL/MODEL/DIM` читаются при импорте и общие для всех store
процесса (default, именованные тенанты, профили и команды), а `meta` пишется
в каждый store отдельно. Глобальный `embed_mismatch` в `/health` считается
только по default-store; расхождение в другом store показывает
информационная проверка `/doctor` → `embed_scope` (на `healthy` не влияет).
Разные модели для разных store не поддерживаются: нужен второй экземпляр
Anamnesis со своими env и БД. После смены модели выполните
`POST /reindex?force=true` в каждом store (подробнее — [platform.md](platform.md)).

## Бэкап

```bash
sqlite3 /srv/anamnesis/context.db ".backup /srv/anamnesis/backups/ctx-$(date +%F).db"
find /srv/anamnesis/backups -name 'ctx-*.db' -mtime +14 -delete
```

Используйте `.backup`, а не `cp`: копирование файла живой базы с WAL может
захватить неполную транзакцию. Восстановление — остановить сервис, положить
файл, запустить.

## Обслуживание

```sql
-- инварианты
select (select count(*) from facts) facts,
       (select count(*) from facts_fts) fts,
       (select count(*) from fact_keys) keys;

-- записи, не прошедшие фильтр
select id, kind, length(text), substr(text,1,60) from facts
 where length(text) < 40 and kind not in ('fact','constraint') limit 20;
```

`VACUUM` — только после массовых удалений и **на остановленном сервисе**, иначе
возможна длительная блокировка. Перед `VACUUM` — бэкап: для копии нужно
свободное место, сопоставимое с размером базы.

## Рост

| Что растёт | Оценка |
|---|---|
| `facts` + `facts_fts` | ~2.5 КБ на запись |
| `fact_vec` | ~4 КБ на запись (1024 float32) |
| `ingest_queue` | только невыполненные задачи; завершённые удаляются сразу |

Очередь хранит только невыполненные задачи: при успехе `_queue_mark(qid,
'done')` удаляет строку, а `_queue_prune()` вычищает `error` и застрявшие
`running` старше `ANAMNESIS_QUEUE_KEEP_DAYS` (по умолчанию сутки, `0`
отключает). Очистка выполняется на старте из `_migrate()` и раз в
`ANAMNESIS_QUEUE_PRUNE_EVERY` секунд (600) из воркера. Битый payload воркер не
останавливает: `_claim` разбирает JSON **до** отметки `running` и помещает
нечитаемую строку в `error` с причиной.
После очистки удалённых строк размер файла SQLite не уменьшается автоматически:
страницы уходят в свободный список и переиспользуются. Чтобы вернуть место на
диск, нужен `VACUUM` — вручную, на остановленном сервисе, с запасом места под
копию базы.

Первый старт новой версии на большой базе может занять время: миграция чистит
сирот и очередь, а WAL растёт. Закладывайте паузу и свободное место. Второй
процесс на той же базе ломает схему, поэтому рестарт — только через сервисный
менеджер; не запускайте второй процесс uvicorn на той же базе. Подробный
чеклист — [update.md](update.md).

До сотен тысяч записей SQLite-подход остаётся применимым: FTS5 и `vec0` работают
по индексу. При 100 тыс. чанков чата ручные факты могут перестать находиться в
выдаче; понадобится либо более жёсткая тематизация, либо отдельная коллекция.

## Что делать, когда не отвечает

1. `systemctl is-active anamnesis` — `failed` или `activating`.
2. `journalctl -u anamnesis -n 40` — чаще всего `no such column` после миграции или
   `Address already in use`.
3. `ss -ltnp | grep :8090` — слушает ли порт.
4. `sqlite3 /srv/anamnesis/context.db 'select 1'` — открывается ли база вообще
   (битый WAL лечится `pragma wal_checkpoint(TRUNCATE)`).
5. Если юнит в `Start request repeated too quickly`: `systemctl reset-failed
   anamnesis` и только потом `start` — без сброса счётчика он не поднимется даже
   после исправления.

## Тенанты и понимание кода: эксплуатация

**Новые переменные.** `ANAMNESIS_TENANT_DIR` — каталог SQLite-файлов тенантов
(по умолчанию `tenants/` рядом с `ANAMNESIS_DB`); каталог должен быть доступен
на запись пользователю сервиса. Лимиты индексации кода:
`ANAMNESIS_CODE_MAX_FILE_BYTES=262144`, `ANAMNESIS_CODE_MAX_FILES=2000`,
`ANAMNESIS_CODE_MAX_TOTAL_BYTES=16777216`. Значения читаются на старте; после
изменения перезапустите сервис и проверьте `GET /code/status` (там видны
действующие лимиты).

**Тенанты.** Создание/отключение — только root-токеном через
`/platform/tenants`; токены — `/platform/tokens`. Отключение (`status=disabled`)
блокирует вход его токенов, но не удаляет данные; включение возвращает доступ.
Проверка: `GET /platform/whoami` с токеном тенанта должен показать нужные
tenant/role/scopes, а `/recall` — не видеть факты default. Не создавайте файл
`tenants/<slug>.db` вручную в обход API: реестр и хранилище разойдутся.
В PostgreSQL после создания тенанта проверьте `\dn` или
`SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'tenant_%';`.

**Бэкап с тенантами.** Для SQLite остановите запись или последовательно
сделайте `sqlite3 "$db" ".backup '$backup'"` для `ANAMNESIS_DB` и каждого
`$ANAMNESIS_TENANT_DIR/*.db` (включая личные `u_*.db` и командные `t_*.db`).
Для PostgreSQL — `pg_dump` всей базы: схемы `tenant_*`, включая store-схемы
`tenant_u_*` и `tenant_t_*`, входят в дамп; после restore сверьте реестры `public.platform_tenant`,
`public.platform_team`, `public.platform_profile`, `public.platform_member` и
наличие схем. Тестовые одноразовые схемы не должны оставаться в рабочей БД.
Проверить список: `\dn` или тот же запрос.

**Команды и профили.** Root создаёт команду (`POST /platform/teams`) и
профили (`POST /platform/profiles`), затем выпускает личные токены
`POST /platform/tokens {"profile":"alice",...}`. Команда/профиль сразу получают
store-тенанты `t_<team>`/`u_<profile>` в `platform_tenant`; не создавайте и не
переименовывайте эти файлы/схемы вручную. Участников добавляет root или
team-admin (нужны `admin`-скоуп токена и роль `admin` в команде):
`POST /platform/teams/{team}/members {"profile":"bob","role":"reader"}`.
Проверка: `GET /platform/whoami` с `X-Context-Team: <team>` должен показать
`space:"team"`, `store:"t_<team>"`, эффективные `role/scopes` и `token_role`;
без заголовка тот же токен показывает личный store `u_<profile>`. Если
`/recall` с заголовком не видит общий факт — проверьте membership, статус
команды (`platform_team.status` и `platform_tenant.status` для `t_*`) и
скоупы токена. Отключение команды (`PATCH /platform/teams/{team} {"status":"disabled"}`)
не отключает личный store людей; отключение профиля
блокирует его токены. Удаления команд/профилей через API нет — только
`disabled`, данные сохраняются.

**Границы командного режима.** Права задаются на уровне команды и токена, а не
отдельного факта: для разных аудиторий создавайте разные команды. Паролей,
SSO/OAuth, самостоятельной регистрации и UI нет — аккаунты и токены заводит
root. Root может выпустить токен любого профиля. Аудита входов и квот нет;
`last_used_at` токена обновляется не чаще раза в минуту. Модель и примеры —
[teamwork.md](teamwork.md).

**Диагностика кода.** `GET /code/status` — число репозиториев/файлов/символов/
рёбер, языки, лимиты; `GET /code/repos` — по репозиториям. Если индексация
что-то пропустила, смотрите `skipped[]` (секрет/ignore/too large) и `errors[]`
(невалидный путь) в ответе `POST /code/index`. `parse_error` у файла не
отменяет индексацию: символы могут быть частичными. Ошибки авторизации
тенанта — смотрите `platform_token.revoked_at/expires_at`, статус
`platform_tenant` и `last_used_at` (обновляется не чаще раза в минуту).

**Нагрузка.** Индексация кода — явный push, лимиты ограничивают один запрос;
большие репозитории шлите батчами/повторными вызовами. Векторные эмбеддинги
для кода не считаются. Фоновые воркеры обходят активных тенантов по очереди;
при многих тенантах интервал обслуживания/LLM делится между ними. Бэкап
теперь тяжелее на объём проиндексированного кода.

**Обновление с прошлой версии.** Миграции аддитивны: `platform_*` и `code_*`
создаются при старте (SQLite `_migrate`, PostgreSQL `_PG_TABLES`). Старый
`ANAMNESIS_TOKEN` остаётся root-токеном default; старые клиенты не меняются.
После обновления проверьте `/health`, `/platform/whoami`, `/code/status` и
сделайте бэкап ДО создания первых тенантов.

Обновление командного режима добавляет только новые control-plane
таблицы `platform_team`, `platform_profile`, `platform_member` и
store-тенанты при явном создании команд/профилей. Существующие тенанты,
токены, факты и SQLite-одиночная установка не мигрируются и не меняются.
Проверьте `GET /platform/whoami` (появляются поля `profile`, `team`, `space`,
`store`, `token_role`, `teams`), затем создайте команду/профиль и убедитесь,
что без `X-Context-Team` запросы идут в `u_<profile>`, а с ним — в
`t_<team>`.

## Обновление: профиль, таймлайн, MemFS и поиск PostgreSQL

**Новые таблицы аддитивны и создаются при старте.** SQLite — `_migrate`,
PostgreSQL — `_PG_TABLES`/`_PG_INDEXES` в `public` и в схемах тенантов при
`init_db`/`_ensure_tenant_store`: `profile_slot`, `timeline_event`,
`timeline_fact`, `memfs_doc`, `memfs_commit`, `memfs_revision`, `memfs_block`.
Старый код их не читает, откат кода безопасен; миграция данных фактов
не меняет. Перед обновлением сделайте бэкап.

**PostgreSQL: `unaccent`, границы полей и пересборка поискового документа.** `init_pg`
выполняет `CREATE EXTENSION IF NOT EXISTS unaccent`, создаёт в текущей схеме
функции `anamnesis_search_normalize` и `anamnesis_search_sync`, пересоздаёт
триггеры `facts_search_*` и проверяет `meta.pg_search_schema`; для старой схемы
(`pg_search_schema != "4"`) пересобирает `fact_search.document`/`doc_len`
(триггеры обновляют их и дальше при INSERT/UPDATE/DELETE). В схеме 4
нормализованные `text`, `topic`, `tags` разделены в документе служебным токеном
`anamnesisfieldboundary`: он не даёт фразе пересечь границу полей (как FTS5), но
не входит в `doc_len` и BM25-длину. Функции прежнего поискового контура,
оставшиеся в существующей схеме, не используются; после проверки их можно
удалить вручную. Это требует прав на создание расширения либо
заранее установленного `unaccent` в БД; при ошибке прав старт PostgreSQL-
бэкенда не поднимется — установите расширение администратором БД или дайте
владельцу БД право `CREATE` в схеме. На большой базе миграция при старте пересобирает `fact_search`; закладывайте
время на неё и не запускайте миграцию одновременно с записью.

`ANAMNESIS_PG_BM25_AVGDL` теперь по умолчанию `0` — средняя длина берётся
динамически из `fact_search.doc_len` (результат кешируется на 5 минут, ключ
включает имя БД/схемы). Положительное значение по-прежнему жёстко задаёт
avgdl (например, для воспроизведения прежнего результата). `ANAMNESIS_PG_BM25_BLEND`
(по умолчанию 0.1) — доля старого IDF-скора в лексическом режиме,
`ANAMNESIS_PG_BM25_HYBRID_BLEND` (по умолчанию 0.5) — та же смесь в гибриде с вектором. Остальные переменные
`ANAMNESIS_PG_BM25_*` не менялись.

**`RRF_K` и порог хука.** `ANAMNESIS_RRF_K` по умолчанию равен `18` (было `60`);
это общий дефолт для SQLite и PostgreSQL. Абсолютные скоры при 18 примерно
втрое выше прежних, поэтому стандартный порог `/recall_hook` пересчитан с
`0.015` на `0.0405` (тот же ~7-й ранг одного канала). Если задаёте
`ANAMNESIS_RRF_K` вручную или передаёте `min_score` в старых конфигах,
пересчитайте порог; явный `min_score` в теле запроса остаётся главнее
дефолта. Пересборка индекса для смены `RRF_K` не нужна.

**MemFS.** Таблицы входят в обычные `pg_dump`/SQLite-бэкап; отдельного
каталога/файлов на диске нет. `POST /memfs/import` и
`DELETE /profile`, `DELETE /memfs/file` меняют данные — перед массовым
импортом делайте бэкап. `GET /memfs/export` не требует записи и может быть
большим (JSON/архивы); MCP-экспорт ограничен 2 МиБ, для больших выгрузок
используйте HTTP/CLI `scripts/ctx_memfs.py export -o файл`. При удалении
факта MemFS вернёт `409 memfs_owned` — это ожидаемое поведение: менять
производный факт нужно через `/memfs/file`, rollback или import.

**Тесты на PostgreSQL.** `tests/conftest.py` теперь отказывается запускать
PG-прогон, если имя БД из `ANAMNESIS_PG_DSN`/`ANAMNESIS_TEST_PG_DSN` не содержит
`test` (либо равно `anamnesis`/`postgres`): фикстура делает `TRUNCATE`.
Одноразовую БД создавайте отдельно, например `anamnesis_test_<название>`, и
удаляйте после прогона. Рабочую БД в тестах и миграторе не используйте.
В CI GitHub Actions есть отдельный job `postgres` (Python 3.12/3.13, сервис
`pgvector/pgvector:pg16`): с `ANAMNESIS_BACKEND=postgres` он гоняет
`tests/test_postgres_backend.py`, `tests/test_profile_timeline.py`,
`tests/test_memfs.py`, `tests/test_platform.py` и `tests/test_teams.py`;
SQLite job остаётся отдельным. PostgreSQL-тесты рассчитаны на чистую
одноразовую БД: при повторном запуске на той же БД оставшиеся tenant-схемы
могут дать ложное падение — пересоздавайте БД перед прогоном.

Проверка после обновления: `GET /health` (backend/факты/векторы),
`GET /doctor`, `GET /profile`, `GET /timeline`, `GET /memfs/tree`,
`GET /memfs/export?format=json`, а для PostgreSQL —
`SELECT extname FROM pg_extension` (нужен `unaccent`),
`SELECT count(*), count(doc_len>0) FROM fact_search` и
`SELECT value FROM meta WHERE key='pg_search_schema'` (`4`).
