# Эксплуатация

## Установка

```bash
sudo install -d /opt/anamnesis /srv/anamnesis /etc/anamnesis
python3 -m venv /opt/anamnesis/.venv
/opt/anamnesis/.venv/bin/pip install fastapi uvicorn httpx pydantic sqlite-vec
# для PostgreSQL также: pip install 'psycopg[binary]>=3.2' 'psycopg-pool>=3.2'
# для локального веб-входа этапа 3: argon2-cffi>=25.1.0
# (или зафиксированные версии: pip install -r requirements-auth.txt)
sudo install -m 644 server/*.py /opt/anamnesis/
sudo chmod 755 /opt/anamnesis/session_ingest.py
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
# Журнал в stderr: DEBUG/INFO/WARNING/ERROR/CRITICAL
ANAMNESIS_LOG_LEVEL=INFO
# Лимиты API фактов
ANAMNESIS_MAX_TEXT_CHARS=20000
ANAMNESIS_MAX_BATCH_ITEMS=1000
# Ограничитель частоты: запросов на токен за окно, секунд; 0 — выключить
ANAMNESIS_RATE_LIMIT=300
ANAMNESIS_RATE_WINDOW=60
# TTL аренды задачи (claim) в трекере, секунд: 30..604800
ANAMNESIS_WORK_CLAIM_TTL=3600
# Затухание по обращениям (этап 6). По умолчанию выключено; включать после
# замера на своей базе. TAU_DAYS 1..3650, FREQ_CAP 1..1000, POOL_MIN >= 1.
# ANAMNESIS_DECAY=0
# ANAMNESIS_DECAY_TAU_DAYS=30
# ANAMNESIS_DECAY_FREQ_CAP=10
# ANAMNESIS_DECAY_POOL_MIN=50
# ANAMNESIS_RERANK_URL=http://127.0.0.1:8083/rerank
```

Веса `1.0 / 0.5` — значения по умолчанию. Меняйте их только после собственных
замеров: состав выдачи меняется заметно.

Токен генерируется один раз:

```bash
python3 -c 'import secrets;print(secrets.token_urlsafe(32))'
```

Пустой `ANAMNESIS_TOKEN` больше не открывает доступ сам по себе: без явного
`ANAMNESIS_ALLOW_INSECURE=1` `_check_exposure()` в `lifespan` завершает старт с
ошибкой на любом `--host`, включая loopback, а запросы без токена получают
`401`. Флаг `ANAMNESIS_ALLOW_INSECURE=1` отключает проверку токена, пишет
предупреждение в журнал и предназначен только для тестов и локальной отладки.
Пропущенная строка в env-файле больше не открывает память для сети.

Юнит `deploy/anamnesis.service`: `Restart=always`, `StartLimitBurst=5`,
`EnvironmentFile=/etc/anamnesis/anamnesis.env`, uvicorn с `--no-access-log`;
access-лог uvicorn не ведётся, но приложение само пишет итоговую строку
`http METHOD PATH -> STATUS` в собственный журнал.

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

`/health` также сообщает `ui_enabled` и объект `auth`:
`{"ui_enabled": bool, "local": bool, "oidc": bool, "oidc_provider": str,
"break_glass": bool}`
(плюс `oidc_error: "invalid_configuration"`, если OIDC-переменные заданы
некорректно). `local` — есть аккаунт с паролем и доступен `argon2-cffi`,
`oidc` — OIDC настроен, `break_glass` — задан `ANAMNESIS_TOKEN`. Имён аккаунтов,
паролей и секретов в `/health` нет.

Журнал `recall_hook` пишет `n`, длину запроса и темы, без текста — этого хватает,
чтобы понять, сработал хук или нет.

## Журнал, лимиты и защита

**Журнал.** Приложение пишет в stderr строки вида
`2026-12-30T06:50:48Z INFO anamnesis [req-42] ...`. Уровень задаёт
`ANAMNESIS_LOG_LEVEL` (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` или
число 10–50), по умолчанию `INFO`. В каждом HTTP-запросе есть id: безопасный
`X-Request-ID` клиента (латиница, цифры, `.`, `_`, `-`, 1–64 символа)
принимается как есть, иначе генерируется 16 hex-символов. Тот же id
возвращается в заголовке ответа и попадает во все записи журнала запроса.
У фоновых задач в квадратных скобках стоит `-`. Необработанное исключение
возвращает `500` с JSON `{"detail": "internal server error", "request_id":
"..."}` и пишется в журнал с traceback. Для `/health` итоговая строка пишется
на уровне `DEBUG`, чтобы не шуметь при мониторинге. Молчаливых
`except/pass` в серверном коде нет: необязательные шаги пишут `DEBUG`, сбои
фоновых операций — предупреждение или ошибку.

**Лимиты входа.** `ANAMNESIS_MAX_TEXT_CHARS` (20000) ограничивает `text` в
`/remember`, `/remember_bulk`, `/source/version` и `/ingest`;
`ANAMNESIS_MAX_BATCH_ITEMS` (1000) — число элементов в bulk/version/ingest.
Нарушение на HTTP-входе даёт `422` от валидации Pydantic. Текст из уже
принятой очереди или внутреннего вызова, превысивший лимит после
нормализации пробелов, отклоняется с `413` (в очереди — с ошибкой задачи).
Значения читаются на старте; после изменения перезапустите сервис.

**Частота запросов.** Непубличные пути ограничены token bucket в памяти
процесса: `ANAMNESIS_RATE_LIMIT` запросов за `ANAMNESIS_RATE_WINDOW` секунд
(по умолчанию 300 за 60 с), отдельно на каждый токен; без токена (режим
`ALLOW_INSECURE`) ключ — адрес клиента. Ключ корзины — SHA-256 токена, сам
токен не хранится. При превышении возвращается `429`
`{"detail": "rate limit exceeded"}` и заголовок `Retry-After` в секундах;
публичные `/health`, `/docs`, `/redoc`, `/openapi.json` не ограничиваются.
`ANAMNESIS_RATE_LIMIT=0` выключает ограничитель. Счётчики живут в памяти
процесса и сбрасываются при рестарте; при нескольких HTTP-процессах у каждого
своя корзина, поэтому для общего лимита на всю установку нужен внешний
прокси.

**Секреты.** Перед записью факта и постановкой элемента `/ingest` в очередь
сервер маскирует высокоуверенные секреты (`[REDACTED]`): приватные ключи,
распространённые форматы токенов (GitHub, GitLab, OpenAI-совместимые,
Stripe, Slack, AWS, Google, Telegram, npm/PyPI, JWT, webhook-URL),
учётные данные в URL/DSN и присваивания вида `password=...`,
`Authorization: Bearer ...`. Если текст изменился, `sha256` и дедупликация
считаются по уже замаскированному тексту; клиентский `sha` для такого
элемента пересчитывается. Блоки MemFS маскируются при сверке. Это не DLP:
фильтр может не распознать секрет в необычном формате, не переписывает уже
сохранённые записи и не маскирует произвольные поля (например, `topic` или
`tags`). Не отправляйте секреты в память намеренно.

**Пул PostgreSQL.** Для `ANAMNESIS_BACKEND=postgres` нужен пакет
`psycopg-pool>=3.2` (он есть в `requirements.txt`). Пул создаётся лениво на
каждый DSN, по умолчанию от 1 до 10 соединений, таймаут получения 10 с
(`ANAMNESIS_PG_POOL_MIN`, `ANAMNESIS_PG_POOL_MAX`,
`ANAMNESIS_PG_POOL_TIMEOUT`). Каждый `_conn()` получает соединение из пула и
возвращает его при `close()`, откатывая незавершённую транзакцию. Для
default-хранилища перед выдачей выполняется `RESET search_path`; тенант
заново выставляет свою схему. На штатном завершении пулы закрываются. Если
модуля нет, сервер сообщает об этом понятной ошибкой при создании пула.

**Лидер фоновых воркеров.** Очередь, maintenance, LLM и graph backfill
запускает только один процесс на базу. В PostgreSQL это session-level
advisory lock с ключом, зависящим от имени текущей БД (базы на одном сервере
друг другу не мешают), в SQLite — отдельный файл-блокировка
`.anamnesis-worker.lock` рядом с БД. Остальные процессы остаются в режиме
ожидания, обслуживают HTTP и автоматически подхватывают роль после ухода
лидера. Ведущий проверяет соединение-блокировку каждые
`ANAMNESIS_WORKER_LEADER_HEARTBEAT` секунд (5), опрос лидерства —
`ANAMNESIS_WORKER_LEADER_POLL` секунд (5). Если воркер неожиданно завершился,
лидер останавливает остальных, освобождает блокировку и пробует снова; при
потере соединения блокировка снимается сервером автоматически.

## PostgreSQL: схема, ограничения и HNSW

**Миграция схемы.** При старте `init_pg` применяет нумерованные миграции из
`_PG_MIGRATIONS` к текущей схеме (`public` или `tenant_*`) и пишет версию в
`meta.pg_schema_version`. Версия 1 переводит даты `facts.created_at`,
`updated_at`, `invalid_at`, `ent_at` и даты остальных таблиц (таймлайн, граф,
LLM-очередь, платформа, код, MemFS) из TEXT в `TIMESTAMPTZ`. Поля
`facts.valid_from`, `verified_at`, `archived_at`, `expires_at`, `review_after`
остаются TEXT: пустая строка в них — старый признак отсутствия даты. Старые
nullable-даты с `''` становятся `NULL`; для NOT NULL-колонок пустая дата —
ошибка миграции. Та же миграция добавляет CHECK-ограничения на `facts`
(`priority`, `pinned`, счётчики, непустые `topic`/`kind`/`text`) и внешние
ключи `facts.superseded_by → facts(id)` и пяти таблиц (`fact_keys`, `fact_hash`,
`fact_entity`, `fact_search`, `fact_vec`) → `facts(id)`. Перед FK удаляются
сироты этих таблиц и обнуляется битый `superseded_by`; на чистой базе ничего не
меняется. Миграция идемпотентна: повторный старт не меняет схему.

Версия 2 (`_pg_migrate_schema_v2`) добавляет nullable-колонку `facts.occurred_at`
типа `TIMESTAMPTZ` и индекс `ix_facts_occurred`; старые записи остаются с `NULL`,
дата события не выводится из `created_at`/`valid_from`. Это additive-шаг без
переписывания таблицы, но общий порядок обновления (бэкап, окно) и итоговая
проверка `meta.pg_schema_version = '3'` сохраняются. SQLite получает ту же
колонку и индекс в `_migrate()` без backfill.

Версия 3 (`_pg_migrate_schema_v3`) — области памяти. Она добавляет
nullable-колонки `facts.agent_id TEXT` и `facts.metadata JSONB`, таблицу
`fact_meta` (PK `(fact_id, key)`, FK на `facts(id)` с `ON DELETE CASCADE`),
индексы `ix_facts_agent` (частичный, `WHERE agent_id IS NOT NULL`),
`ix_facts_created`, `ix_fact_meta_lookup` и CHECK-ограничения
`facts_agent_chk` (длина `agent_id` 1–64) и `facts_metadata_obj_chk`
(`jsonb_typeof(metadata) = 'object'`). Если ограничения ещё нет, оно
добавляется как `NOT VALID` и затем валидируется; на существующих строках
новые колонки `NULL`, поэтому старые данные не мешают. Старые записи не
бэкфиллятся: `agent_id` и `metadata` остаются `NULL`. `facts.episode_id` уже
покрыт частичным `ix_facts_episode (WHERE episode_id <> '')`, отдельного
`ix_facts_episode_scope` на PostgreSQL нет. Шаг идемпотентен (`IF NOT
EXISTS`), повторный старт и свежая база ничего не переписывают.

**Что это значит для обновления.** ALTER COLUMN TYPE переписывает таблицы и
их индексы; на большой базе это занимает время и требует блокировок. Сделайте
`pg_dump`, остановите запись (или обновитесь в окно обслуживания), запустите
новый код и дождитесь окончания старта. Не откатывайте код на старую версию
после перевода типов без восстановления дампа: старый код ожидает строки, а
`timestamptz` вернёт `datetime`. Миграция проверена на восстановленной копии
рабочей базы; счётчики `facts`, `fact_search`, `fact_vec` сохраняются.

**HNSW.** Дефолт остаётся L2 (`vector_l2_ops`), чтобы не менять ранжирование
recall. Переменные `ANAMNESIS_PG_VEC_METRIC=l2|cosine`,
`ANAMNESIS_PG_HNSW_M` (16), `ANAMNESIS_PG_HNSW_EF_CONSTRUCTION` (64),
`ANAMNESIS_PG_HNSW_EF_SEARCH` (40) задают метрику, параметры построения и
ширину поиска. При смене метрики/`m`/`ef_construction` индекс
`ix_fact_vec_embedding` пересобирается при старте — на большой базе это долго,
поэтому меняйте параметры в окно обслуживания после бэкапа. `cosine`
включайте только после сравнения hits/MRR на своём наборе. `halfvec` пока не
используется: он требует отдельного замера памяти и качества; текущий
`vector`-индекс просто остаётся как есть.

## Тюнинг выдачи

Порядок, который избавляет от гадания:

1. Снять baseline на своём контрольном наборе (попал/не попал), с `track_hits=false` (он же дефолт `/recall`).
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
сирот и очередь, а WAL растёт. Закладывайте паузу и свободное место. Теперь
фоновые воркеры запускает только один лидер на базу, поэтому несколько
HTTP-процессов на PostgreSQL не дублируют очередь и maintenance. Для SQLite
по-прежнему надёжнее один процесс (миграции и запись в один файл), особенно
на время обновления. Подробный чеклист — [update.md](update.md).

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
6. Сервис не стартует с `ANAMNESIS_UI=1`: в журнале сообщение
   `ANAMNESIS_UI=1: ...` от `validate_ui_config` — нет ни одного способа входа
   (создайте локального администратора, настройте OIDC или задайте
   `ANAMNESIS_TOKEN` как break-glass), неполная/небезопасная настройка OIDC или
   не установлен `argon2-cffi` при наличии парольных аккаунтов.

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
отдельного факта: для разных аудиторий создавайте разные команды.
Самостоятельной регистрации нет; команды, профили и платформенные токены
по-прежнему заводит root, и root может выпустить токен любого профиля. С этапа 3
есть локальные аккаунты и OIDC/SSO (Authentik) для входа в веб-консоль, но пока
только через API `/ui/auth/*` и при `ANAMNESIS_UI=1`; страницы `/ui` — этап 5.
Аудит входа и операций с аккаунтами — `platform_auth_event` (см. ниже и
[auth.md](auth.md)); отдельного аудита входов по платформенным токенам
прежнего API нет, `last_used_at` токена обновляется не чаще раза в минуту.
Квот нет. Модель и примеры — [teamwork.md](teamwork.md).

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

**Области памяти (этап 2).** `agent_id`, `metadata`, нормализованная
`fact_meta` и новые индексы добавляются аддитивно и идемпотентно:
SQLite — в `_migrate()` (`ALTER TABLE ADD COLUMN`, `CREATE TABLE/INDEX IF NOT
EXISTS`, триггеры объектности `metadata`), PostgreSQL — миграцией
`_pg_migrate_schema_v3` (`ADD COLUMN IF NOT EXISTS`, `fact_meta` с FK
`ON DELETE CASCADE`, индексы, CHECK `NOT VALID` + `VALIDATE`). При старте
новые индексы строятся по существующей таблице, а старые записи не
бэкфиллятся — `agent_id` и `metadata` у них остаются `NULL`, поэтому
фильтр по области/metadata их не возвращает. Для существующей базы
возьмите `pg_dump`/`.backup` и окно обслуживания: на большом объёме
построение `ix_facts_created`/`ix_fact_meta_lookup` и валидация CHECK
занимают время. Повторный старт безопасен, свежая база создаётся сразу в
актуальном виде.

Эксплуатационные заметки:

* `agent_id`, `episode_id` и `metadata` — логическая разметка и фильтры
  внутри store, выбранного токеном/профилем/командой; это не ACL и не
  физическая изоляция. Все, у кого есть доступ к store, без фильтра видят
  все его записи, включая записи других агентов. Для разных аудиторий
  заводите разные команды/профили.
* `metadata` — не секрет-хранилище: строки, похожие на секреты, отклоняются
  `422` при записи, но маскирования/редакции значений нет. Не кладите туда
  пароли и токены.
* Роли: `GET /memories` требует `read` (роли `reader` достаточно),
  `DELETE /forget` и `POST /expire` требуют `write` (для `reader` — `403`).
  `agent_id`/`episode_id` в `/forget` и `/expire` только сужают выборку и не
  обходят изоляцию store.
* На PostgreSQL `fact_meta` чистится каскадом FK. На SQLite её чистят
  `/forget`, `/source/forget`, `/dedupe` и `_purge_facts`. Если вы откатили
  код на версию без этапа 2, старый SQLite-код о новых таблицах не знает и
  не удаляет `fact_meta`; после возврата на новый код проверьте сироты
  запросом из [storage.md](storage.md#инварианты).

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
Для этапа 2: `SELECT count(*) FROM fact_meta`, проверка столбцов
`SELECT column_name FROM information_schema.columns WHERE table_schema =
'public' AND table_name = 'facts' AND column_name IN ('agent_id',
'metadata')` (две строки) и отсутствие сирот `fact_meta` (SQL — в
[postgres.md](postgres.md#бэкапы-и-восстановление)).
Для этапа 3: `SELECT value FROM meta WHERE key='pg_schema_version'` (`4`; на
актуальной базе после P1 поиска — `8`) и шесть таблиц входа в `public` (список —
в [postgres.md](postgres.md#бэкапы-и-восстановление)). Для этапа 4:
`pg_schema_version` = `5` (историческое значение шага v5) и семь таблиц `work_*`
в каждой схеме store (список — в [postgres.md](postgres.md) и [work.md](work.md)).
Для этапа 6: `facts.use_count`, `facts.last_used_at` и валидированный CHECK
`facts_use_count_chk`. Для этапа 7: `pg_schema_version` = `7` (историческое
значение шага v7) в каждой
используемой схеме, колонки `facts.category`, `facts.policy_version`,
`facts.policy_ref`, CHECK `facts_policy_version_chk`, таблица `platform_policy`
и индексы `ix_facts_category`, `ix_platform_policy_scope` (SQL — в разделе
«Политики извлечения (этап 7)» ниже и в [postgres.md](postgres.md)).
Для P1 поиска: `pg_schema_version` = `8` (текущая `PG_SCHEMA_VERSION`),
колонки `facts.useful_count`, `facts.wrong_count` и валидированные CHECK
`facts_useful_count_chk`, `facts_wrong_count_chk`; `pg_search_schema` остаётся
`4` — индекс FTS не пересобирается. Подробности — в разделе «Поиск P1» ниже.

## Аутентификация, аккаунты и OIDC (этап 3)

**Что включается.** По умолчанию `ANAMNESIS_UI=0`: маршруты `/ui/...` отвечают
`404`, веб-входа нет. `ANAMNESIS_UI=1` включает API входа и сессии
(`/ui/auth/methods`, `/ui/auth/local`, `/ui/auth/oidc/start|callback`,
`/ui/auth/logout`, `/ui/auth/session`, `/ui/auth/sessions`, `/ui/auth/password` и
др.). Сами HTML-страницы `/ui` в этом этапе не поставляются — они запланированы
на этап 5; доступен только API входа, который будет использовать будущий
интерфейс. Публичный API (`/remember`, `/recall` и т. д.) по-прежнему принимает
только токены: браузерная сессия к нему не допускается. Админ-эндпоинты
аккаунтов и входа (`/platform/accounts*`, `/platform/auth/events`,
`/platform/group-map*`) требуют root-токен, а не сессию; остальные `/platform/*`
работают по своим токенам и ролям, как раньше. Контракт маршрутов, cookie и
кодов ответов — в [auth.md](auth.md), [api.md](api.md) и
[platform.md](platform.md).

**Установка `argon2-cffi`.** Локальный вход хеширует пароли через Argon2id из
пакета `argon2-cffi`; он уже входит в `requirements.txt`
(`argon2-cffi>=25.1.0`). `requirements-auth.txt` фиксирует проверенные версии
`argon2-cffi` и транзитивных пакетов. Ставьте пакет в тот же интерпретатор, что
и сервис:

```bash
/opt/anamnesis/.venv/bin/pip install -r requirements-auth.txt
/opt/anamnesis/.venv/bin/python -c "import argon2; print(argon2.__version__)"
```

Можно установить из готового wheel с PyPI (`pip install -r requirements.txt` или
`pip install 'argon2-cffi>=25.1.0'`) либо системным пакетом дистрибутива для
того же Python; при сборке `argon2-cffi-bindings` из исходников может
понадобиться компилятор C и заголовки libffi. Если ставите в отдельный каталог
через `--target`, добавьте его в `PYTHONPATH` в окружении сервиса и CLI;
`ANAMNESIS_ENV_FILE` переносит только переменные с префиксом `ANAMNESIS_`,
поэтому `PYTHONPATH` через него не задаётся.

**Проверка при старте.** При `ANAMNESIS_UI=1` `init_db()` затем
`_validate_ui_startup()` → `validate_ui_config()` отказывается стартовать, если:

* есть локальные аккаунты с паролем (`password_hash<>''`), но `argon2-cffi` не
  установлен;
* OIDC настроен частично или неверно (задана хотя бы одна из
  `ANAMNESIS_OIDC_ISSUER/CLIENT_ID/CLIENT_SECRET/REDIRECT_URI`, но не все
  четыре, либо issuer/redirect_uri не проходят проверку HTTPS);
* нет ни одного способа входа: нет аккаунта с `password_hash<>''`, OIDC не
  настроен и `ANAMNESIS_TOKEN` пуст.

Способы входа: локальный аккаунт, OIDC или `ANAMNESIS_TOKEN` как break-glass
(root-токен для админ-API). `ANAMNESIS_ALLOW_INSECURE=1` способом входа не
считается. При `ANAMNESIS_UI=1` пустой `ANAMNESIS_TOKEN` допустим, если локальный
или OIDC-вход настроен (`_check_exposure` не требует токен для UI), но тогда
публичный API без токена недоступен — задавайте токен, если им пользуются
API-клиенты.

**Команды CLI.** `scripts/auth_admin.py` работает напрямую с default-хранилищем
(SQLite или PostgreSQL), сам вызывает `init_db()`, а при создании аккаунта
создаёт и личный store профиля; сервис для него не нужен. Задайте те же
`ANAMNESIS_*`, что у сервиса
(backend, `ANAMNESIS_PG_DSN` или `ANAMNESIS_DB`), либо укажите файл окружения
`ANAMNESIS_ENV_FILE=/etc/anamnesis/anamnesis.env`: скрипт читает его до импорта
`anamnesis`, понимает `KEY=VALUE`, `export ` и кавычки, но только ключи
`ANAMNESIS_*`; уже заданные переменные окружения имеют приоритет. Пример
bootstrap:

```bash
cd ~/anamnesis
export ANAMNESIS_ENV_FILE=/etc/anamnesis/anamnesis.env
/opt/anamnesis/.venv/bin/python scripts/auth_admin.py bootstrap --username admin
```

Пароль нельзя передавать в командной строке без необходимости: `--password`
виден в списке процессов. Используйте интерактивный ввод (два раза, если
запущено в терминале) или `--password-stdin`; сгенерированный пароль печатается
один раз. Если пароль не задан в неинтерактивном запуске, `bootstrap` и
`account passwd` генерируют случайный пароль, а `account create` без
`--generate`/`--password`/`--password-stdin` создаёт аккаунт без локального
пароля (вход только через OIDC).

Подкоманды и флаги:

* `bootstrap --username U [--email E] [--display-name D] [--password P |
  --password-stdin] [--force]` — создать первый локальный root-аккаунт, личный
  профиль и его store. Если root-аккаунт уже существует, отказывается работать
  без `--force` (с `--force` создаёт ещё один root). Пишет аудит
  `account_create` и `root_grant`;
* `account create --username U [--email E] [--display-name D] [--password P |
  --password-stdin | --generate | --no-password] [--root]` — создать локальный
  аккаунт (с `--root` — сразу root). `--no-password` явно отключает локальный
  пароль (аккаунт только для OIDC); `--generate` печатает случайный пароль один
  раз;
* `account list [--json]`, `account passwd --username U [--password P |
  --password-stdin | --generate]` — список аккаунтов и смена/сброс пароля;
  `passwd` отзывает все сессии аккаунта;
* `account disable --username U [--force]`, `account enable --username U
  [--force]` — блокировка/разблокировка; `disable` отзывает активные сессии;
* `root grant --username U [--force]`, `root revoke --username U [--force]` —
  выдать/снять глобальный root; `grant` выставляет `root_source='local'`,
  `revoke` снимает root и очищает `root_source`;
* `identity link --username U --provider P --subject S [--email E]
  [--email-verified]`, `identity unlink --username U --provider P --subject S` —
  привязать/отвязать OIDC identity (`unique(provider, subject)`);
* `sessions list --username U [--json]` — активные сессии аккаунта;
  `sessions revoke --username U [--session-id N]` — отозвать одну или все
  активные сессии (без `--session-id` — все).

Все действия CLI пишутся в аудит с `actor_name='cli'`. Коды выхода: `0` — успех,
`2` — ошибка команды/валидации (сообщение `ошибка: ...` в stderr), `130` —
прерывание с клавиатуры.

**Защита последнего root.** Перед `account disable` и `root revoke`, если цель —
активный root-аккаунт с активным профилем и операция лишает его root/активности,
скрипт считает активные root-аккаунты (аккаунт и профиль `active`). Если он
остался один, команда завершается ошибкой «это последний активный root-аккаунт»
и не меняет данные. Сначала создайте/включите другой root либо осознанно
укажите `--force`. Аналогичное правило действует в админ-API платформы; там
оно может вернуть `409`.

**Переменные входа.**

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `ANAMNESIS_UI` | `0` | `1` включает API входа `/ui/auth/*`; при `0` `/ui` отвечает `404` |
| `ANAMNESIS_AUTH_COOKIE_SECURE` | `1` | `Secure`-cookie; при `1` имена `__Host-anamnesis_session`, `__Host-anamnesis_csrf`, `__Host-anamnesis_oidc`, при `0` — `anamnesis_session`, `anamnesis_csrf`, `anamnesis_oidc`. `0` — только локальный `http` без TLS |
| `ANAMNESIS_AUTH_SESSION_TTL` | `43200` | абсолютный срок сессии, секунды |
| `ANAMNESIS_AUTH_SESSION_IDLE` | `7200` | idle-таймаут сессии, секунды |
| `ANAMNESIS_AUTH_MAX_FAILS` | `10` | число неудачных локальных входов, после которого включается блокировка |
| `ANAMNESIS_AUTH_FAIL_WINDOW` | `900` | окно подсчёта неудач, секунды |
| `ANAMNESIS_AUTH_ARGON2_TIME` | `3` | `time_cost` Argon2id (не ниже 1) |
| `ANAMNESIS_AUTH_ARGON2_MEMORY` | `65536` | `memory_cost` Argon2id в KiB (не ниже 8192) |
| `ANAMNESIS_AUTH_ARGON2_PARALLELISM` | `2` | `parallelism` Argon2id (не ниже 1) |
| `ANAMNESIS_AUTH_PASSWORD_MIN`, `ANAMNESIS_AUTH_PASSWORD_MAX` | `12`, `256` | политика длины пароля: 12–256 символов; значения ниже нижних границ 8 и 64 поднимаются до них; пробельный пароль отклоняется |
| `ANAMNESIS_TRUSTED_PROXY` | `0` | `1` — брать IP из левого `X-Forwarded-For` для `ip_hash` в сессиях/аудите; иначе `request.client.host` |

`ANAMNESIS_TRUSTED_PROXY=1` включайте только за доверенным reverse proxy,
который сам перезаписывает `X-Forwarded-For`: иначе клиент может подставить
чужой адрес, и IP-хэш перестанет быть надёжным. Сессионная cookie —
`HttpOnly`, `SameSite=Lax`, `Path=/`; CSRF-cookie доступна JavaScript, а её
значение передаётся в заголовке `X-CSRF-Token` или `X-Anamnesis-CSRF` и
сверяется с хэшем в сессии. Мутации `/ui/auth/*` проверяют `Origin`/`Referer`
против `Host` запроса; reverse proxy должен сохранять `Host`.

После `ANAMNESIS_AUTH_MAX_FAILS` неудачных `POST /ui/auth/local` за
`ANAMNESIS_AUTH_FAIL_WINDOW` секунд для той же пары «username + IP-хэш» вход
отвечает `429` с `Retry-After`, пока окно не истечёт; каждая такая попытка
пишется в аудит как `login_locked`. Это дополняет общий token-bucket
ограничитель HTTP, а не заменяет его. `account passwd` и `account disable`
отзывают все сессии аккаунта; `/ui/auth/password` отзывает остальные сессии и
ротирует текущую. Выход (`/ui/auth/logout`) отзывает текущую сессию,
`/ui/auth/logout-all` — все.

**OIDC/Authentik.** Вход — Authorization Code + PKCE `S256` с discovery, сверкой
`issuer` и обменом кода; подпись ID-token не проверяется, данные пользователя
берутся из userinfo endpoint. `ISSUER` и `REDIRECT_URI` должны быть `https`;
`http` допускается только для loopback (`localhost`, `127.0.0.1`, `::1`).
`ISSUER` не должен содержать query/fragment; завершающий `/` отбрасывается.
`REDIRECT_URI` должен в точности совпадать с зарегистрированным в IdP, путь
колбэка — `/ui/auth/oidc/callback`.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `ANAMNESIS_OIDC_ISSUER` | — | issuer URL; discovery — `<issuer>/.well-known/openid-configuration`, `issuer` из discovery должен совпасть |
| `ANAMNESIS_OIDC_CLIENT_ID` | — | client id в IdP |
| `ANAMNESIS_OIDC_CLIENT_SECRET` | — | секрет клиента; только env, в БД и логи не пишется |
| `ANAMNESIS_OIDC_REDIRECT_URI` | — | `https://<host>/ui/auth/oidc/callback` (или loopback `http` для локальной разработки) |
| `ANAMNESIS_OIDC_PROVIDER` | `authentik` | имя провайдера в `platform_identity`/`platform_group_map`; строчная латиница/цифры/`_.-`, до 32 символов |
| `ANAMNESIS_OIDC_SCOPES` | `openid profile email` | scopes через пробел; обязательно содержит `openid` |
| `ANAMNESIS_OIDC_TIMEOUT` | `10` | таймаут HTTP-запросов к IdP, секунды (положительное число) |
| `ANAMNESIS_OIDC_AUTO_CREATE` | `0` | `1` — автосоздавать аккаунт при первом входе; требует `ALLOWED_DOMAINS` и/или `ALLOWED_GROUPS` |
| `ANAMNESIS_OIDC_ALLOWED_DOMAINS` | пусто | домены через запятую; проверяются только по подтверждённому email |
| `ANAMNESIS_OIDC_ALLOWED_GROUPS` | пусто | группы IdP через запятую (claim `groups`) |
| `ANAMNESIS_OIDC_LINK_EMAIL` | `0` | `1` — при входе привязать identity к существующему аккаунту с тем же подтверждённым email |
| `ANAMNESIS_OIDC_FLOW_TTL` | `600` | срок жизни OIDC-потока (state) в секундах |

Первые четыре переменные задаются все вместе или ни одной; частичная настройка —
ошибка старта при `ANAMNESIS_UI=1`. Если `AUTO_CREATE=1` и заданы одновременно
`ALLOWED_DOMAINS` и `ALLOWED_GROUPS`, действует строгое условие «и домен, и
группа». Без auto-create пользователь должен заранее иметь аккаунт с
привязанной identity (`identity link` или `LINK_EMAIL=1` с подтверждённым
email), иначе вход отклоняется. Правила «группа IdP → команда/роль/root»
задаются root-токеном через `/platform/group-map*`; при входе синхронизируются
только членства `source='oidc'` и root с `root_source='oidc'`, ручные
назначения и локальный root не перезаписываются. При уходе из группы
OIDC-выданный root снимается. Группы и автосоздание описаны в
[auth.md](auth.md) и [teamwork.md](teamwork.md).

**Reverse proxy и TLS.** Терминацию TLS обычно выполняет reverse proxy перед
uvicorn. Для OIDC используйте публичный HTTPS `REDIRECT_URI`; для Secure-cookie
браузер должен открывать сайт по HTTPS. Прокси должен сохранять `Host` (сверка
`Origin`/`Referer`) и, если включён `ANAMNESIS_TRUSTED_PROXY=1`,
перезаписывать `X-Forwarded-For` адресом клиента. `ANAMNESIS_AUTH_COOKIE_SECURE=0`
с именами без `__Host-` допустим только для локального `http` на loopback и
тестов; не публикуйте такой вход в сеть.

**Миграция PostgreSQL v4.** Перед обновлением сделайте `pg_dump` (см.
[update.md](update.md#1-зафиксировать-версию-и-сделать-бэкап-postgresql)).
Новый код при старте применяет `_pg_migrate_schema_v4` к `public` (схемы
`tenant_*` — при первом обращении к store): добавляет `platform_member.source`,
создаёт 6 таблиц и 11 индексов, сохраняет данные и старые членства как
`'manual'`. Миграция идемпотентна; `meta.pg_schema_version` становится `'4'`.
Проверка:

```sql
SELECT value FROM meta WHERE key = 'pg_schema_version';   -- 4
SELECT count(*) FROM information_schema.tables
 WHERE table_schema = 'public'
   AND table_name IN ('platform_account','platform_identity','platform_session',
                      'platform_auth_event','platform_auth_flow',
                      'platform_group_map');              -- 6
```

Типы, индексы и миграцию v3→v4 проверяет
`tests/test_postgres_backend.py::test_pg_schema_v4_auth_tables_indexes_and_migration`
на отдельной одноразовой БД (`ANAMNESIS_BACKEND=postgres`,
`ANAMNESIS_TEST_PG_DSN`). SQLite дополнительных действий не требует: таблицы
создаются из `SCHEMA` при старте, `_migrate()` добавляет
`platform_member.source`, если её нет. Откат кода безопасен благодаря
аддитивности v4, но `/ui` и API входа в старом коде отсутствуют; полный откат
схемы — восстановление дампа. Подробности — [update.md](update.md) и
[postgres.md](postgres.md).

## Задачи, сессии и журнал процесса (этап 4)

**Что включается.** Маршруты `/work/*` и MCP-инструменты `work_*` доступны
сразу после обновления кода; отдельного флага включения, сервиса, воркера или
новых Python-зависимостей нет. Данные живут в каждом store (личном профиле,
команде, именованном тенанте, `default`) и изолированы так же, как факты;
полный контракт — [work.md](work.md). HTML-страниц `/ui` для трекера в этапе 4
нет (они на этапе 5).

**TTL claim (`ANAMNESIS_WORK_CLAIM_TTL`).** Переменная читается процессом в
момент `POST /work/tasks/{id}/claim`, если клиент не передал `ttl_seconds`;
по умолчанию `3600` секунд (1 час), допустимый диапазон — 30…604800 (7 суток).
Значение не кешируется при старте, но окружение процесса задаётся при запуске:
правка env-файла без перезапуска на работающий процесс не влияет. Каждый
HTTP-процесс читает окружение сам, поэтому при нескольких процессах задайте
переменную в общем `EnvironmentFile`. Значение вне диапазона даёт `400` на
claim; нечисловая строка трактуется как `3600` с фактическим значением по
умолчанию. Явный `ttl_seconds` в теле запроса (30…604800) важнее переменной;
значение вне диапазона отклоняется схемой (`422`).

Истечение аренды **ленивое**: фонового задания, которое снимает claim или
меняет статус задачи, нет. По истечении срока задача перестаёт считаться
занятой (`claim_expired=true`, снова `ready`), а `claimed_by` остаётся в
строке до release, нового claim или перехвата. Это не утечка и не очередь:
освобождать истёкшие claim вручную не требуется. `force=true` в claim/release
при активном чужом claim доступен только эффективному `admin`; без `force`
чужой активный claim даёт `409`, истёкший можно перехватить.

**Миграция PostgreSQL v5.** Перед обновлением сделайте `pg_dump` (см.
[update.md](update.md#1-зафиксировать-версию-и-сделать-бэкап-postgresql)).
Новый код при старте применяет `_pg_migrate_schema_v5` к `public` (схемы
`tenant_*` — при первом обращении к store): создаёт 7 таблиц `work_*` и 20
индексов, не меняя существующие данные; миграция идемпотентна, повторный запуск
ничего не делает. После успешного применения `meta.pg_schema_version`
становится `'5'` (в текущем коде после миграций v6 и v7 — `'7'`, см. следующие
разделы). Проверка:

```sql
SELECT value FROM meta WHERE key = 'pg_schema_version';   -- 5
SELECT count(*) FROM information_schema.tables
 WHERE table_schema = 'public'
   AND table_name IN ('work_project','work_task','work_dependency',
                      'work_session','work_task_session','work_event',
                      'work_fact_link');                   -- 7
SELECT count(*) FROM information_schema.tables
 WHERE table_schema = 'public'
   AND table_name LIKE 'work\_%' AND table_type = 'BASE TABLE'; -- 7
```

Типы (`BIGINT IDENTITY`, `TIMESTAMPTZ`, `JSONB`), FK/CHECK, индексы и миграцию
v4→v5 проверяет
`tests/test_postgres_backend.py::test_pg_schema_v5_work_tables_indexes_and_migration`
на отдельной одноразовой БД (`ANAMNESIS_BACKEND=postgres`,
`ANAMNESIS_TEST_PG_DSN`). SQLite дополнительных действий не требует: таблицы
`work_*` создаются из `SCHEMA` при старте/инициализации store; `_migrate()` их
не добавляет (старые базы получают их через `CREATE TABLE IF NOT EXISTS` в
`SCHEMA`). После старта проверьте `/health` и, например, `GET /work/stats`.

**Бэкап, откат, эксплуатация.** Отдельного бэкапа трекера нет: данные входят в
общий снимок SQLite (`*.db` в `ANAMNESIS_TENANT_DIR` + `ANAMNESIS_DB`) или в
`pg_dump` всех схем. При откате кода старые версии просто не знают `/work/*`;
таблицы остаются в базе (v5 аддитивна), поэтому откат кода безопасен, полный
откат схемы — восстановление дампа. Физического удаления задач, проектов и
сессий через API нет: `DELETE` проекта/задачи — архивация, журнал append-only;
роста «мусора» от этого не больше, чем от обычных фактов, но при необходимости
учитывайте объём событий и связей в `work/stats`. Для проверки на SQLite без
PostgreSQL:

```bash
.venv/bin/python -m pytest -q tests/test_work.py tests/test_mcp_new_tools.py tests/test_sdk.py
node sdk/javascript/test.mjs
```

AI-автоизвлечения задач из диалога и автоматических summary-фактов по
завершении нет; всё создаётся явными `/work/*`-запросами (MCP/SDK/HTTP).

## Затухание по обращениям (этап 6)

**Что включается.** `ANAMNESIS_DECAY=1` включает множитель `0.3…1.5` к скору
`/recall` по `use_count`/`last_used_at` и расширение пула кандидатов. По
умолчанию флаг **выключен**: `score`, порядок и пулы прежние, история
обращений при этом уже собирается. Включать в эксплуатации только после
замера на собственной базе (см. [retrieval.md](retrieval.md#затухание-по-обращениям-этап-6)
и отчёт этапа 6): проверьте hit@5/MRR, p95 задержки и долю старых записей в
топе, а также что сильные совпадения не вытесняются. Это эксперимент, а не
рекомендация по умолчанию.

**Переменные.**

| Переменная | По умолчанию | Допуск | Смысл |
|---|---:|---|---|
| `ANAMNESIS_DECAY` | `0` | `1/true/yes/on` включает | глобальный флаг процесса; читается при импорте, правка env без перезапуска не действует |
| `ANAMNESIS_DECAY_TAU_DAYS` | `30` | 1…3650 (clamp) | масштаб спада свежести последнего обращения |
| `ANAMNESIS_DECAY_FREQ_CAP` | `10` | 1…1000 (clamp) | число обращений, на котором насыщается логарифмическая частота |
| `ANAMNESIS_DECAY_POOL_MIN` | `50` | ≥1 | минимальный пул кандидата при decay; фактический пул — `max(2×базовый, top_k×3, это значение)` |

Множитель и защита `pinned`/`constraint`/`decision` — в
[retrieval.md](retrieval.md#затухание-по-обращениям-этап-6). Значения вне
диапазона не роняют сервис: `TAU_DAYS` и `FREQ_CAP` ограничиваются в коде,
`POOL_MIN` — не меньше 1. Нечисловое значение любой из трёх числовых
переменных даёт ошибку импорта, поэтому задавайте целое в допуске.

**Что видно в API.** `/health` содержит `decay_enabled` (фактический флаг);
ответ `/recall` — блок `decay` (`enabled`, `applied`, `affected_items`,
`tau_days`, `freq_cap`, `pool_min`, `protected_kinds`, `protected_pinned`), а у
каждого элемента — `score_no_decay`, `decay_multiplier`, `use_count`,
`last_used_at`. `score` остаётся итоговым. `/recall_hook` usage не пишет и
проверяет `min_score` по `score_no_decay`; `/context` и `/memories` usage не
пишут.

**История и место в БД.** SQLite: `facts.use_count`, `facts.last_used_at`;
миграция `_migrate()` добавляет их при старте. PostgreSQL: схема v6,
`_pg_migrate_schema_v6`; после успешного старта шага v6
`meta.pg_schema_version = '6'` (в актуальном коде после v8 — `'8'`, см.
раздел «Поиск P1» ниже).
Обе миграции аддитивны, старые записи получают `0`/`''` без backfill. Проверка
после обновления:

```sql
-- PostgreSQL: схема и колонки
SELECT value FROM meta WHERE key = 'pg_schema_version';           -- 6
SELECT column_name, data_type, is_nullable, column_default
  FROM information_schema.columns
 WHERE table_schema = 'public' AND table_name = 'facts'
   AND column_name IN ('use_count', 'last_used_at');
SELECT conname, convalidated FROM pg_constraint c
  JOIN pg_class r ON r.oid = c.conrelid
 WHERE r.relname = 'facts' AND c.conname = 'facts_use_count_chk';
```

```sql
-- SQLite: колонки и распределение usage
PRAGMA table_info(facts);
SELECT count(*) FILTER (WHERE use_count > 0) AS used,
       count(*) FILTER (WHERE use_count = 0 AND last_used_at = '') AS unused
  FROM facts;
```

**Откат.** Снять `ANAMNESIS_DECAY` (или поставить `0`) и перезапустить
процесс. История `hits/use_count/last_used_at` остаётся в базе и продолжает
собираться, удаление колонок не требуется; выдача возвращается к прежней.
Полный откат кода безопасен: старый код не знает колонок, но они аддитивны;
полный откат схемы — восстановление дампа. Фонового старения и отдельных
воркеров нет: множитель считается на лету при выдаче.

**Нагрузка.** При включённом флаге пул FTS/редких/векторных кандидатов растёт
(по умолчанию 60 → 120 при `top_k=5`), поэтому p95 может вырасти. Замеряйте на
своей базе; при необходимости уменьшайте `ANAMNESIS_POOL_MIN` (базовый) и
`ANAMNESIS_DECAY_POOL_MIN`, но помните, что пул не может быть меньше
`top_k×3` и удвоенного базового при включённом decay.

**Ограничения v1.** Хранится только последнее обращение и счётчик, не список
последних 20 касаний. Флаг глобальный, не на тенант/профиль. `/context` не
увеличивает usage; `/recall_hook` тоже. Петля «популярное = правильное»
возможна по построению (обращения поднимают множитель), поэтому не включайте
флаг без контроля качества и не используйте его как единственный сигнал
истины; защищённые kind и `pinned` не наказываются, а множитель ограничен
`0.3…1.5`.

## Поиск P1: `POST /feedback`, `min_score`, диагностика вектора и морфология

**Что изменилось.** Обычный `GET /recall` по умолчанию больше не пишет usage
(`track_hits=false`); для накопления `hits`/`use_count`/`last_used_at` нужен
явный `track_hits=true`. Появился необязательный порог `min_score` (0…1) и
явная оценка полезности `POST /feedback` с `verdict=useful|wrong`. В ответе
`/recall` добавлены `min_score`, `dropped.score`, `vector_reason`,
`vector_error`, `vector_used`, `feedback_multiplier`, `useful_count`,
`wrong_count` и блок `feedback`. Морфологию запроса теперь даёт
Python-стеммер поверх прежних индексов: `ANAMNESIS_FTS_PREFIX=0` возвращает
точные словоформы, а `pg_search_schema`/пересборка индекса не меняются.
Формулы и семантика — в [retrieval.md](retrieval.md), контракт API — в
[api.md](api.md#get-recall).

**Влияние на прод.** Без `min_score` и без оценок выдача и порядок не
меняются: `feedback_multiplier == 1.0`. После обновления кода `track_hits`
перестаёт быть `true` по умолчанию, поэтому сессии, которым нужна статистика
использования, должны явно передавать `track_hits=true`. Морфология
(`ANAMNESIS_FTS_PREFIX` по умолчанию включён) расширяет совпадения по формам
слов — проверьте свой контрольный набор и при необходимости выключите
префикс. Новых обязательных env нет.

**История и место в БД.** SQLite: `_migrate()` добавляет `facts.useful_count`
и `facts.wrong_count` (`INTEGER NOT NULL DEFAULT 0`, CHECK `>= 0`) после
проверки `PRAGMA table_info`; старые записи получают `0`/`0` без backfill.
PostgreSQL: схема v8, `_pg_migrate_schema_v8`; после успешного старта шага v8
`meta.pg_schema_version = '8'` во всех используемых схемах (`public` и
`tenant_*`). Обе миграции аддитивны и идемпотентны; FTS-индекс
(`pg_search_schema = 4`) не пересобирается.

Проверка после обновления:

```sql
-- PostgreSQL: схема и колонки
SELECT value FROM meta WHERE key = 'pg_schema_version';            -- 8
SELECT column_name, data_type, is_nullable, column_default
  FROM information_schema.columns
 WHERE table_schema = 'public' AND table_name = 'facts'
   AND column_name IN ('useful_count', 'wrong_count');            -- 2 строки
SELECT conname, convalidated FROM pg_constraint c
  JOIN pg_class r ON r.oid = c.conrelid
 WHERE r.relname = 'facts'
   AND c.conname IN ('facts_useful_count_chk', 'facts_wrong_count_chk'); -- обе t
```

```sql
-- SQLite: колонки и распределение оценок
PRAGMA table_info(facts);
SELECT count(*) FILTER (WHERE useful_count > 0) AS useful,
       count(*) FILTER (WHERE wrong_count > 0) AS wrong
  FROM facts;
```

```bash
# Живая проверка API (id должен существовать)
curl -s -X POST "$ANAMNESIS_URL/feedback" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H "Content-Type: application/json" \
  -d '{"id": 1, "verdict": "useful"}'
# В /recall должны появиться vector_reason, feedback и счётчики у элементов
curl -sG "$ANAMNESIS_URL/recall" -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'q=проверка' --data 'min_score=0.01'
```

**Откат.** Колонки аддитивны: старый код их не читает и продолжает работать;
удалять их или откатывать дамп не требуется. Чтобы выключить морфологию без
отката кода, задайте `ANAMNESIS_FTS_PREFIX=0` и перезапустите сервис. Чтобы
вернуть прежнюю статистику обращений, передавайте `track_hits=true` там, где
она нужна. Оценки полезности и счётчики при откате кода сохраняются в БД.

**Тесты.** SQLite: `tests/test_search_p1.py`, `tests/test_lifecycle.py`,
`tests/test_mcp_new_tools.py`; PostgreSQL на одноразовой БД:
`tests/test_postgres_backend.py::test_pg_schema_v8_feedback_columns_and_migration`
и остальной `test_postgres_backend.py`; SDK: `tests/test_sdk.py`,
`sdk/javascript/test.mjs`.

## Политики извлечения (этап 7)

Политики задают `include`/`exclude`, лимиты, язык, предпочтительные
`kind`/`topic`, категории и дополнительный контекст для извлечения фактов.
Документ хранится в control plane (`platform_policy`, версии неизменяемы);
формат, области, наследование и права — в [policies.md](policies.md).
`/policy/extraction` отдаёт эффективную политику текущего store: в контексте
команды профильная политика участника важнее командной; отключённая политика
(`enabled:false`) не откатывается к родительской, а даёт
`applied:false, reason:"disabled"`. Без документа `applied:false,
reason:"no_policy"`.

**По умолчанию поведение прежнее.** Пока политика не опубликована, сервер,
LLM intake/Dream и `session_ingest` работают по старым правилам. Сервер
применяет политику к LLM intake и Dream автоматически, как только у store
появилась действующая политика. `session_ingest` не запрашивает её без
`INGEST_POLICY=1` (также принимаются `true/yes/on/auto`) или флага `--policy`.
`INGEST_TEAM` задаёт команду для `X-Context-Team`; `--decisions-out PATH` пишет
JSON решений. Если политика включена, но запрос `/policy/extraction` завершился
ошибкой, CLI возвращает код 1 и оставляет транскрипт необработанным (в inbox);
если политики нет или она отключена, используется прежний промпт с
предупреждением в stderr. Ручные `/remember` и `/ingest` политику не
применяют: это разметка и провенанс, а не ACL.

**Включение и проверка.** Нужен admin-токен своей области (root может управлять
любой). Пример для тенанта `default`:

```bash
# 1. Посмотреть текущую собственную политику (exists:false, если её нет)
curl -s -G "$ANAMNESIS_URL/platform/policy" \
  -H "X-Context-Token: $ADMIN_TOKEN" \
  --data-urlencode 'scope=tenant' --data-urlencode 'id=default'

# 2. Опубликовать версию 1; expected_version защищает от параллельной правки
curl -s -X PUT "$ANAMNESIS_URL/platform/policy" \
  -H "X-Context-Token: $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"scope":"tenant","id":"default","expected_version":0,"policy":{
       "enabled":true,"include":["deploy","rollback"],"exclude":["secret"],
       "max_facts_per_message":3,"max_facts_per_session":20,
       "preferred_kind":"decision","preferred_topic":"ops/release",
       "categories":[{"name":"runbook","description":"Как запускать и откатывать"}]}}'

# 3. История версий и эффективная политика глазами read-токена
curl -s -G "$ANAMNESIS_URL/platform/policy/versions" \
  -H "X-Context-Token: $ADMIN_TOKEN" \
  --data-urlencode 'scope=tenant' --data-urlencode 'id=default'
curl -s -H "X-Context-Token: $READ_TOKEN" "$ANAMNESIS_URL/policy/extraction"

# 4. Пробный ingest с политикой, без записи
INGEST_POLICY=1 python server/session_ingest.py \
  --file transcript.md --dry-run --decisions-out /tmp/decisions.json
```

Ожидания: `PUT` возвращает новую `version` и `created_at`; `GET` показывает
последнюю версию и документ; `GET /platform/policy/versions` — список новых
версий сначала; `GET /policy/extraction` — `applied:true`, `scope`, `id`,
`store`, `ref`, `version` и `policy`. Неверный документ даёт `400`, чужая
область — `403`/`404`, неподходящий `expected_version` — `409`. У `reader`
нет доступа к `/platform/policy*`, а `/policy/extraction` доступен с read-скоупом.
Подробные правила наследования и примеры политик — в [policies.md](policies.md).

**Проверка БД после обновления.**

```sql
-- PostgreSQL (public; для tenant_* — то же имя схемы)
SELECT value FROM meta WHERE key = 'pg_schema_version';            -- 7 на шаге v7; после v8 — 8
SELECT column_name, data_type, column_default
  FROM information_schema.columns
 WHERE table_schema = 'public' AND table_name = 'facts'
   AND column_name IN ('category', 'policy_version', 'policy_ref'); -- 3 строки
SELECT conname, convalidated FROM pg_constraint c
  JOIN pg_class r ON r.oid = c.conrelid
 WHERE r.relname = 'facts' AND c.conname = 'facts_policy_version_chk'; -- t
SELECT table_name FROM information_schema.tables
 WHERE table_schema = 'public' AND table_name = 'platform_policy';   -- 1
SELECT indexname FROM pg_indexes
 WHERE schemaname = 'public'
   AND indexname IN ('ix_facts_category', 'ix_platform_policy_scope'); -- 2
```

```sql
-- SQLite (файл default и, при необходимости, u_*.db/t_*.db)
PRAGMA table_info(facts);  -- есть category, policy_version, policy_ref
SELECT name FROM sqlite_master
 WHERE name IN ('platform_policy', 'ix_facts_category',
                'ix_platform_policy_scope');                        -- 3 строки
```

Проверка кода и миграций: `tests/test_extraction_policy.py`,
`tests/test_policy_apply.py`, `tests/test_postgres_backend.py::test_pg_schema_v7_policy_columns_and_migration`
на одноразовой БД, SDK-тесты `tests/test_sdk.py` и `sdk/javascript/test.mjs`.

**Откат.** Чтобы выключить поведение без отката кода, опубликуйте новую версию
той же области с `"enabled":false` (`PUT` с актуальным `expected_version`):
`/policy/extraction` вернёт `applied:false` и `reason:"disabled"`, LLM
intake/Dream и `session_ingest` перейдут на прежние правила. Уже записанные
категории и провенанс сохраняются; удалять политики и колонки не нужно.
Откат кода безопасен: старый код не читает `platform_policy` и новые колонки
`facts`, а миграция v7 аддитивна. Новый `session_ingest.py` требует
`extraction_policy.py` рядом; при откате кода откатите и его. Полный откат
схемы — восстановление дампа, снятого до обновления; отдельного шага «убрать
v7» нет.
