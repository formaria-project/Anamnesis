# Хранилище

Один файл: `/srv/anamnesis/context.db` в режиме WAL. Бэкап — копия файла (вместе с
`-wal`, либо через `sqlite3 .backup`). Основной объём обычно создают `facts` и
`fact_vec`; если не ограничивать срок жизни следовых классов (`reasoning`,
`code`, `tool`), они могут доминировать в хранилище.

## Схема

```sql
CREATE TABLE facts(
  id INTEGER PRIMARY KEY,
  topic TEXT NOT NULL DEFAULT 'general',
  kind  TEXT NOT NULL DEFAULT 'fact',
  text  TEXT NOT NULL,
  tags  TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'manual',
  pinned INTEGER NOT NULL DEFAULT 0,
  priority INTEGER NOT NULL DEFAULT 50,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  occurred_at TEXT,                       -- когда произошло событие (UTC ISO); NULL = неизвестно
  agent_id TEXT,                          -- логическая область агента (slug); NULL = не задана
  metadata TEXT CHECK (metadata IS NULL OR  -- плоский JSON-объект; для старых баз объектность
    (CASE WHEN json_valid(metadata) THEN    -- стерегут триггеры facts_meta_obj_ai/au
       json_type(metadata) = 'object' ELSE 0 END)),
  hits INTEGER NOT NULL DEFAULT 0,
  use_count INTEGER NOT NULL DEFAULT 0 CHECK(use_count >= 0), -- этап 6: реальные выдачи
  last_used_at TEXT NOT NULL DEFAULT '',  -- время последней реальной выдачи ('' = не было)
  useful_count INTEGER NOT NULL DEFAULT 0 CHECK(useful_count >= 0),
  wrong_count INTEGER NOT NULL DEFAULT 0 CHECK(wrong_count >= 0),
                                          -- P1 поиска: /feedback useful|wrong
  valid_from TEXT NOT NULL DEFAULT '',   -- когда запись стала верной
  invalid_at TEXT,                        -- когда погашена (NULL = живая)
  superseded_by INTEGER,                  -- id записи, которая её заменила
  expires_at TEXT,                        -- когда перестаёт выдаваться (NULL = бессрочно)
  review_after TEXT,                      -- когда показать на ревью
  duplicate_count INTEGER NOT NULL DEFAULT 0,  -- сколько раз приезжала повторно
  revision_count INTEGER NOT NULL DEFAULT 0,   -- какая это версия утверждения
  ent_at TEXT,                -- когда посчитаны сущности (NULL = ещё нет)
  source_path TEXT,           -- файл-источник чанка (часть идентичности)
  source_line INTEGER,        -- строка начала чанка, 1-based
  episode_id TEXT,            -- сессия или документ целиком
  source_hash TEXT,           -- хеш версии файла-источника
  category TEXT NOT NULL DEFAULT '',  -- этап 7: категория ('' = не задана)
  policy_version INTEGER NOT NULL DEFAULT 0 CHECK(policy_version >= 0),
                              -- этап 7: версия политики (0 = без политики)
  policy_ref TEXT NOT NULL DEFAULT '', -- этап 7: tenant|team|profile:<slug>
  archived_at TEXT NOT NULL DEFAULT ''  -- когда запись убрана в архив ('' = активна)
);
CREATE UNIQUE INDEX ux_facts ON facts(topic, kind, text, source_path)
  WHERE archived_at = '';
CREATE INDEX ix_facts_topic ON facts(topic);
CREATE INDEX ix_facts_occurred ON facts(occurred_at);
CREATE INDEX ix_facts_agent ON facts(agent_id) WHERE agent_id IS NOT NULL;
CREATE INDEX ix_facts_episode_scope ON facts(episode_id);
CREATE INDEX ix_facts_created ON facts(created_at);
CREATE INDEX ix_facts_priority ON facts(priority DESC);
CREATE INDEX ix_facts_archived ON facts(archived_at);
CREATE INDEX ix_facts_category ON facts(category) WHERE category <> '';

-- Нормализованный metadata: одна строка на (факт, ключ). Значение — (тип,
-- канонический текст): s — строка, n — число, b — boolean, z — null.
CREATE TABLE fact_meta(
  fact_id INTEGER NOT NULL,
  key TEXT NOT NULL,
  value_type TEXT NOT NULL,
  value_text TEXT NOT NULL,
  PRIMARY KEY (fact_id, key)
) WITHOUT ROWID;
CREATE INDEX ix_fact_meta_lookup
  ON fact_meta(key, value_type, value_text, fact_id);
```

**`source_path` — часть идентичности.** Один и тот же чанк из двух файлов
(например, скрипт, скопированный в два каталога) — две записи, а не одна.
Иначе второй файл получал id первого, `/source` по нему отвечал `not_indexed`,
а путь оставался один — на первый пришедший. Запись без пути
(ручной `/remember`, чат) дедуплицируется по тексту.

**`occurred_at` — время события, не записи.** `created_at` отвечает, когда
строка появилась в памяти; `occurred_at` — когда произошло само событие
(старый чат, транскрипт встречи). Поле nullable, в SQLite — канонический
UTC-текст ISO с `+00:00`, в PostgreSQL — `TIMESTAMPTZ`. Пусто/`NULL` значит
«неизвестно»: при старте миграция только добавляет колонку и индекс
`ix_facts_occurred`, но не заполняет её из `created_at`/`valid_from`. Дубли и
повторная запись дозаполняют пустую дату и не затирают известную.

**`agent_id`, `metadata` и `fact_meta` — логическая область и разметка.**
`agent_id` — необязательный slug `^[a-z0-9][a-z0-9_.-]{0,63}$`; `NULL`, если
область не задана. `metadata` — необязательный плоский JSON-объект со
скалярными значениями (`str`/`int`/`float`/`bool`/`null`): не больше 32 ключей
`^[a-z][a-z0-9_-]{0,63}$`, строка до 1024 символов, канонический JSON до 4096
байт; NUL и строки, похожие на секреты, отклоняются. Вход проверяет приложение
и отвечает `422`; `CHECK` и триггеры в SQLite дополнительно не дают записать
не-объект в `metadata`.

Для каждого ключа metadata при записи поддерживается строка `fact_meta`:
`value_type` — `s` (строка), `n` (конечное число), `b` (boolean) или `z`
(`null`), `value_text` — канонический текст значения (`5` и `5.0` дают одно
`"5"`, boolean — `"true"`/`"false"`, `null` — `"null"`). `fact_meta` —
`WITHOUT ROWID` с первичным ключом `(fact_id, key)`; индекс
`ix_fact_meta_lookup(key, value_type, value_text, fact_id)` обслуживает
фильтр `metadata.<key>=<value>` обычным индексным `EXISTS`, а не JSON-полным
сканом `facts`. Те же имена индексов и таблица есть в PostgreSQL (см.
[postgres.md](postgres.md)).

`fact_meta` пересобирается при каждой записи/подтверждении факта, где
участвует metadata. При удалении факта он чистится вместе с ним: в SQLite
явно (`/forget`, `/source/forget`, `/dedupe` и `_purge_facts`), в PostgreSQL —
каскадом `ON DELETE CASCADE`. Старые записи получают `agent_id = NULL`,
`metadata = NULL` без backfill; в нефильтрованных запросах они видны, а
фильтр по `agent_id` или `metadata.<key>` их не находит. Область не меняет
дедупликацию: повтор того же текста в том же `topic`/`kind` остаётся
дубликатом, а `agent_id`/`metadata` только дозаполняют пустые поля и не
перезаписывают уже известные.

**`use_count` и `last_used_at` — обращения (этап 6).** `use_count` — сколько раз
запись реально выдавалась `/recall` с явным `track_hits=true` (по умолчанию
`false`); `last_used_at` —
время последней такой выдачи (UTC ISO-текст, пустая строка — не было). Оба
поля обновляются одним батчем после выдачи, `CHECK(use_count >= 0)` не даёт
отрицательный счётчик. Старые записи получают `0` и `''` — историю обращений
не выдумываем, backfill из `hits` не делается. `hits` остаётся совместимым
счётчиком; `/recall_hook`, `/context`, `/memories` и `/recall` без
`track_hits=true` usage не пишут. При точном слиянии дублей счётчики
суммируются, а `last_used_at`
берётся более поздний. История версий и провенанс отдают эти поля как
остальные счётчики, а не как содержимое версии.

**`useful_count` и `wrong_count` — явная полезность (P1 поиска).**
`POST /feedback` с `verdict=useful|wrong` увеличивает соответствующий счётчик
конкретной записи (версии); `CHECK(... >= 0)` и `INTEGER NOT NULL DEFAULT 0`
есть и в SQLite, и в PostgreSQL. Оценки не трогают `hits`/`use_count`/
`last_used_at`, не пишутся в историю версий и при точном слиянии дублей
суммируются вместе с usage. Множитель `0.5…1.5` (`1 + 0.5 * (useful - wrong) /
(useful + wrong + 1)`) применяется при ранжировании `/recall` и не участвует
в `score_no_decay`/`min_score`. Старые записи получают `0`/`0` без backfill;
в SQLite `_migrate()` добавляет обе колонки через `ALTER TABLE` после
проверки `PRAGMA table_info`, в PostgreSQL — миграция v8.

**`category`, `policy_version`, `policy_ref` — разметка и провенанс политики
(этап 7).** `category` — отдельная от `topic`/`kind` ось категории; пустая
строка означает «не задана». Формат `^[a-z0-9][a-z0-9_.-]{0,31}$` проверяется
API (невалидное значение — `422`), но категория не входит в ключ
дедупликации и не обязана быть объявлена в текущей политике: ручной
`POST /remember`, `/ingest` и старые записи политику не применяют.
`policy_version` (целое ≥ 0) и `policy_ref` (`tenant:<slug>`,
`team:<slug>`, `profile:<slug>`) фиксируют, под какой **версией** политики
появилась запись; `0` и `''` — без политики. Неполная пара (версия без
валидной ссылки или ссылка без версии) при записи обнуляется. Старые записи
получают `''`/`0`/`''` без backfill.
Дубли, конфликты и слияния дозаполняют только пустые поля и не затирают уже
заполненные; в истории версий поля наследуются от предыдущей версии, если
новая их не задала. Смена политики не переписывает прошлые записи; см.
[policies.md](policies.md).

Индекс `ix_facts_category` — частичный (`WHERE category <> ''`) в обоих
бэкендах; его использует фильтр `category=` в `/recall` и `/memories`.

**`topic` — тоже часть идентичности.** Exact-, `sha`- и near-dup проверки
идут только внутри текущего store, `topic` и `kind`. Одинаковый или похожий
текст в другой теме или с другим `kind` — новая запись, а не дубль. При near-dup в той же теме
более длинная формулировка создаёт новую версию (`invalid_at`,
`superseded_by` у старой), а не перезаписывает её текст: история остаётся
доступной через `as_of`/`include_superseded`. Фоновый `_merge_duplicate_pair`
склеивает только точные одинаковые тексты в одной теме и одном `kind`; разные
формулировки не трогает. Ручной `POST /dedupe` группирует по нормализованному
ключу тоже только в пределах темы и `kind`.

**Порог near-dup при записи.** Near-dup ищет кандидатов через FTS по основам
слов в том же store, `topic` и `kind` и только для `fact`, `decision`,
`constraint` и `settings`. Сравнение идёт, если в тексте не меньше 5 основ;
цифровые основы в Jaccard не входят (числа сверяются отдельно). Слияние или
новая версия происходят при Jaccard основ ≥ 0.9. Это не ограничитель выдачи
`dedup`: он отбрасывает почти одинаковые записи в одном ответе при Jaccard
основ ≥ 0.72 независимо от темы и `kind` и не меняет хранимые факты. Поэтому
короткое «упоминание внутри» длинной записи, не набравшее 5 основ или не
достигшее 0.9, остаётся отдельным фактом, даже если в одной выдаче его
скроет `dedup`.

**Секреты в тексте.** До вставки в `facts` (и до записи в `ingest_queue`)
высокоуверенные секреты — приватные ключи, известные форматы токенов,
учётные данные в URL и присваивания `password=...`/`token=...` —
заменяются на `[REDACTED]`. Если текст изменился, `sha256`, `sha`-дедуп и
сравнения используют уже очищенную строку, поэтому исходный секрет не
попадает ни в `facts`, ни в историю версий, ни в результаты поиска. Фильтр
не является DLP, применяется только к тексту фактов/очереди и не переписывает
уже сохранённые записи.

Индекс `ux_facts` пересобирается миграцией на старте, если в нём нет
`source_path` или `archived_at`: `CREATE UNIQUE INDEX IF NOT EXISTS` старый
индекс не тронет, нужен явный `DROP`. Уникальность частичная — только среди
активных строк (`WHERE archived_at = ''`): архивная запись не блокирует новую
активную с тем же ключом `(topic, kind, text, source_path)`. По той же причине
в PostgreSQL `ux_facts` построен по выражению `md5(text)` и предикату
`WHERE archived_at = ''`.

```sql
-- нормализованный ключ «того же самого факта»
CREATE TABLE fact_keys(
  fact_id INTEGER PRIMARY KEY,
  nkey TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ix_fact_keys ON fact_keys(nkey);

-- сущности факта: коды моделей, адреса, пути, порты, цитаты
CREATE TABLE fact_entity(
  fact_id INTEGER NOT NULL,
  entity  TEXT NOT NULL,          -- нормализованный ключ, см. _enorm
  etype   TEXT NOT NULL DEFAULT '',
  weight  REAL NOT NULL DEFAULT 1.0,
  PRIMARY KEY (fact_id, entity)
) WITHOUT ROWID;
CREATE INDEX ix_fact_entity ON fact_entity(entity);

-- лексический поиск; content= значит «индексируй существующую таблицу»
CREATE VIRTUAL TABLE facts_fts USING fts5(
  text, topic, tags,
  content='facts', content_rowid='id',
  tokenize="unicode61 remove_diacritics 2"
);

-- векторы: rowid = facts.id, косинус считается в SQLite
CREATE VIRTUAL TABLE fact_vec USING vec0(
  fact_id INTEGER PRIMARY KEY, embedding float[1024]
);
```

Синхронизация FTS с основной таблицей — триггеры `facts_ai` / `facts_au` / `facts_ad`.
Ошибка в них означает тихую рассинхронизацию: `count(*)` у `facts` и `facts_fts`
обязан совпадать, иначе поиск врёт.

## Сущности

`fact_entity` — не «ещё один индекс текста», а третий канал поиска рядом с FTS и
вектором. Причина простая: FTS5 с `unicode61` делит `PSU-450` по дефису на два
токена, поэтому запрос `PSU450` его не находит никогда, а `_stems` режет основу до
четырёх символов и на кодах не спасает. Вектор на «PSU450» против «PSU-450» тоже
не помогает: эмбеддер считает это разными словами.

Что извлекается (`_entities`, регулярки, без моделей):

| тип | пример | вес |
|---|---|---|
| `code` | `PRN1`, `PSU-450`, `bge_m3`, `GPU-100` | 1.0 |
| `ip` | `192.0.2.10` (ровно 4 октета 0–255) | 1.0 |
| `path` | `C:\Users\alice\work`, `/srv/anamnesis/context.db` | 1.0 |
| `hex` | `0x1f3a`, `67383ea31c21a16d` | 1.0 |
| `quoted` | «это дорого обходится» (2+ слова в кавычках) | 1.0 |
| `port` | только по слову «порт/port» или из `ip:port` | 0.5 |
| `name` | `Windows`, `Linux` | 0.0 — только пишется |

Голые числа и единицы (`0.72`, `24 В`, `9212`) **не** извлекаются никогда: в
памяти десятки тысяч «60» и «24», а идентификаторов из них — единицы. Это главный
фильтр шума, и он важнее полноты.

Нормализация ключа: NFKC (полноширинные `ＰＲＮ１` = `PRN1`) → `casefold` →
схлопывание пробелов. Для `code` дополнительно снимаются `-`, `_`, `.`:
`PSU-450`, `PSU450` и `psu_450` — один и тот же ключ. Для путей такое склеивание
запрещено: `/remember_bulk` и `/remember-bulk` — разные адреса.

`facts.ent_at` — отметка «сущности посчитаны», а не `NOT EXISTS` по таблице: у
факта может быть ноль сущностей, и тогда проверка на существование оставляла бы
его в очереди бэкфилла навсегда, заново сканируя всю базу каждый запуск.
Бэкфилл — `POST /entity_backfill`, батчами, идемпотентно.

Сущность, встречающаяся чаще 1 % базы (`ENT_MAX_DF`, по умолчанию 92), в канал
не идёт: «sqlite» или «anamnesis» есть везде и ничего не различает. Порог — жёсткое
число в SQL, а не вычисляемый вживую max-df: один запрос дешевле подзапроса.

## Граф, конфликты и LLM-аудит

Следующие таблицы добавлены аддитивно (одинаково в SQLite и PostgreSQL; в
PostgreSQL — в `pg_store.py`, в SQLite — в `SCHEMA`):

| Таблица | Назначение | Ключевые поля/инварианты |
|---|---|---|
| `graph_node` | Типизированные узлы фактов и сущностей | `key UNIQUE` (`fact:<id>` / `entity:<нормализованное имя>`), `kind`, `fact_id` (UNIQUE partial для узлов фактов) |
| `graph_edge` | Направленные рёбра с провенансом | `UNIQUE(src_id,dst_id,kind,fact_id)`, `confidence`, `evidence`, `invalid_at` |
| `fact_conflict` | Карточка конфликта пары фактов | `pair_key UNIQUE`, `fact_a`, `fact_b`, `status`, `source`, `confidence`, `resolution`, `resolved_at` |
| `llm_job` | Очередь и аудит LLM-заданий | `kind`, `fact_id`, `state`, `tries`, `next_try_at`, `err`, `result` (JSON) |

Инварианты графа:

- у каждого живого/исторического факта, проиндексированного графом, есть узел
  `fact:<id>`; `pending_facts` в `GET /graph/stats` — сколько ещё не
  проиндексировано;
- `mentions` — производные от `fact_entity`; `fact_link` между фактами
  зеркалится в `graph_edge` с `fact_id=0`; ручные/LLM-рёбра между фактами идут
  через тот же `_link_upsert`;
- `/forget`, `/source/forget`, `/dedupe` и `_purge_facts` удаляют узлы/рёбра
  исчезнувших фактов и связанные карточки конфликтов;
- `_graph_backfill()` идемпотентно достраивает узлы/mentions и после обхода
  зеркалит активные `fact_link`; его можно безопасно запускать повторно.

`fact_conflict` не заменяет `fact_link`: связь `contradicts` — исторический
факт обнаружения, карточка — объект со статусом/решением. Старые
`contradicts`-связи получают карточки при старте через `_conflicts_backfill()`;
повторный детектор не переоткрывает `resolved`/`dismissed`.

`llm_job.result` хранит только валидированное решение (операция, причина,
id кандидатов, применённые связи), а не сырой ответ провайдера; ключ API и
URL с query в таблицу не попадают. `meta` также хранит `llm_dream_topic_cursor`
и offset-ы ротации Dream. Подробности — [graph-llm.md](graph-llm.md).

## Почему так

- **`priority` в `facts`, не отдельной таблицей.** Приоритет нужен на каждом
  ранжировании; джойн ради одного числа — лишний.
- **`fact_keys` вместо индекса по выражению.** Ключ считается в Python (регулярки
  на `[ran tool: …]` в SQLite не сделать), поэтому лежит рядом и индексируется
  обычным индексом. Заодно даёт быстрый ответ «этот факт уже есть».
- **`fact_meta` отдельной таблицей, а не JSON-операторы в фильтре.** Один и тот
  же индексный `EXISTS` работает в SQLite и PostgreSQL, тип значения не
  смешивается (`"true"` ≠ `true`), а удаление факта чистит проекцию. Цена —
  несколько строк на факт с metadata; ключей не больше 32.
- **`vec0` отдельной виртуальной таблицей.** Векторы не мешают `VACUUM` и не
  раздувают основную таблицу; потерялись — `/reindex` досчитает.
- **`savepoints` нет, коммит на каждую запись.** Запись в основном ручная и
  нечастая; для пачек есть отдельные bulk-эндпоинты.

## Срок жизни и ревью

Три колонки отвечают на разные вопросы, и путать их нельзя:

| Колонка | Вопрос | Что происходит |
|---|---|---|
| `invalid_at` | «это перестало быть правдой» | запись погашена новой версией, видна через `include_superseded` |
| `expires_at` | «это устарело само по себе» | не выдаётся, но лежит в базе; `include_expired` покажет |
| `archived_at` | «это убрали из рабочей памяти вручную» | не выдаётся и не участвует в дедупликации/уборке; `include_archived` покажет, `POST /restore` вернёт; строка не удаляется |
| `review_after` | «это пора перепроверить» | выдаётся как обычно, но с `stale: true` |

TTL ставится по `kind` (переопределяется `ttl_days` или явным `expires_at` в
`/remember`). Значения — переменные окружения, не константы в коде:

| kind | TTL | ревью |
|---|---|---|
| `config`, `preference` | 90 дней | 30 дней |
| `discovery`, `pattern`, `decision` | 180 дней | 60 дней |
| `architecture`, `bugfix`, `policy` | 365 дней | 180 дней |
| `reasoning`, `tool`, `code` | 7 дней | — |
| `fact`, `constraint` | бессрочно | — |

`fact` и `constraint` не имеют TTL: «сопло 0.6» и «в PG не писать пароли»
не устаревают оттого, что прошёл год. TTL применяется к состояниям мира
(конфиг, версии, решения), а не к знанию.

`reasoning`, `tool` и `code` — следовые классы: «прогнал тест, упало», «вызвал
тул», фрагмент кода из хода. Это не знание, а шум; из обычной выдачи они уже
исключены. Неделя — срок, за который по свежим следам ещё разбирают, что было;
дальше они только занимают место.

Старые записи при миграции TTL **не получают**: `expires_at` остаётся NULL.
Массовая простановка дат задним числом погасила бы разом часть памяти, которую
никто не просил трогать. Для следовых классов это делается явно —
`POST /expire`, по умолчанию `dry_run`. Записи при этом не удаляются: у них
появляется срок, и дальше их не видно в выдаче, но `include_expired`,
`/source` и `sqlite3` их вернут. `pinned` переживает срок.

В историческом срезе `/recall?as_of=T` TTL проверяется на дату среза, а не на
сегодня: запись видна, если `valid_from <= T`, `invalid_at` пуст или больше `T`
и `expires_at` пуст или больше `T`. `include_expired=true` снимает только
проверку `expires_at`; без `as_of` срок сравнивается с текущим временем.

## Архив: `archived_at`

`archived_at` — отдельный от валидности и TTL признак: пустая строка у активной
записи, ISO-8601 момент архивации у убранной (тот же формат, что у `_now()`).
Архив **не удаляет** строку и не меняет её текст, `invalid_at`, `expires_at`,
`verified_at`, `review_after`, `pinned`, `priority`, провенанс, `fact_keys`,
`fact_hash`, `fact_entity`, `fact_link` и графовые узлы. Поэтому:

- запись можно вернуть `POST /restore`; если она была погашена/протухла до
  архива, после возврата она снова будет невалидной/протухшей — признаки
  независимы;
- `DELETE /forget` и `POST /source/forget` по-прежнему стирают физически, в том
  числе архивные строки; это единственный способ удалить секрет по-настоящему;
- архивные строки остаются в `facts`, `facts_fts` и `fact_keys`, поэтому
  инварианты «`facts` = `facts_fts` = `fact_keys`» и проверки сирот считают их
  вместе с активными.

Что архив исключает:

- все каналы `/recall` (FTS, вектор, сущности, редкие термы, граф), пустой
  запрос, `/recall_hook`, `/context`, `/source` (по умолчанию), `/episode`,
  `/stale`, `/expire` и `_expire_overdue`, `/verify`/`/pin` (409 `archived`);
- дедупликацию: `sha`-, `nkey`- и near-dup-поиск, `ON CONFLICT`, семантическую
  консолидацию, `_vec_neighbors`, `_link_auto`, LLM-кандидатов и Dream;
- уборку: `/dedupe` (группы и garbage), maintenance (пары, истёкшие, сироты
  кандидатов), backfill сущностей, очередь review-бэкфилла;
- выдачи связей и графа: `/links`, `/related`, `/conflicts?status=open`,
  графовые обходы и `pending_facts`, `/graph/facts` без `include_archived`;
- MemFS read-only проекции (`inbox/`, `sources/`, `streams/`) для нативных
  фактов; MemFS-факты архивировать нельзя (`409 memfs_owned`);
- `/reindex`: векторы архивных записей не создаются и не пересчитываются;
  `force=true` удаляет все векторы и считает заново только активные.

**Уникальность.** `ux_facts` (SQLite) и `ux_facts` (PostgreSQL, по `md5(text)`)
— частичные: `WHERE archived_at = ''`. Архивная и активная строки с одним
ключом `(topic, kind, text, source_path)` существуют одновременно; две
активные — нет. Это позволяет новому `/remember` создать активную запись с тем
же текстом, что у архивной, не подтверждая архивную.

**sha и дедуп.** `fact_hash` — одна строка на `sha`; при вставке/подтверждении
активной записи `_bind_hash` переводит `sha` на неё, если прежняя привязка
указывала на отсутствующий или архивный факт; живая активная привязка не
перезаписывается. Поэтому повторная запись после архива работает как новая
активная запись и при последующем повторе подтверждает уже её.

**Восстановление и конфликт.** `POST /restore` снимает `archived_at` только если
для ключа `(topic, kind, text, source_path)` нет активной строки. Если есть
(или она уже восстановлена в этом же запросе), архивная запись остаётся в
архиве, а пара возвращается в `conflicts: [{id, active_id}]`. Автоматически
разрешать конфликт нельзя: выберите, какую строку оставить, через `/forget`
или правку. Восстановленная запись не получает вектор автоматически —
запустите инкрементальный `POST /reindex`.

**Миграция.** SQLite `_migrate()` добавляет `archived_at TEXT NOT NULL DEFAULT ''`
до review-бэкфилла (он уже фильтрует архив), создаёт `ix_facts_archived` и
пересобирает старый полный `ux_facts` в частичный. PostgreSQL
`_pg_migrate_facts_archive()` делает `ALTER TABLE facts ADD COLUMN IF NOT EXISTS
archived_at ...`, сносит старый `ux_facts` без `archived_at` в `indexdef` (если
он есть) и создаёт частичный индекс из `_PG_INDEXES`. У старых строк
`archived_at=''` — архив задним числом не включается.

## Миграции

`init_db()` на старте: `executescript(SCHEMA)` и затем `_migrate()`. Правило,
которое стоит соблюдать, если добавляешь колонку:

1. `SCHEMA` дополняется **только** тем, что безопасно выполнить повторно на старой
   базе: `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`.
2. Новая колонка — `ALTER TABLE` внутри `_migrate()`, и **индекс по ней создаётся
   после** `ALTER TABLE`. Если положить `CREATE INDEX` в `SCHEMA`, он выполнится
   до миграции и упадёт с `no such column`, а сервис уйдёт в
   `Start request repeated too quickly`.
3. После миграции — проверка инвариантов: ключ для каждого факта есть, осиротевших
   ключей нет, `pinned` не ниже 100.

`archived_at` добавляется в самом начале `_migrate()`, до review-бэкфилла: тот
уже исключает архивные строки и без колонки падал бы на старой базе с
`no such column: archived_at`. PostgreSQL проходит тот же путь:
`_pg_migrate_facts_archive()` вызывается после `CREATE TABLE IF NOT EXISTS` и до
`_PG_INDEXES`; старый `ux_facts` пересобирается, потому что
`CREATE UNIQUE INDEX IF NOT EXISTS` его не изменит. `ix_facts_archived` —
обычный индекс по `archived_at` (для счётчиков и фильтра архива).

Этап 2 областей памяти в SQLite добавляется аддитивно и идемпотентно, на
каждом старте: `_migrate()` делает `ALTER TABLE facts ADD COLUMN agent_id TEXT`
и `ADD COLUMN metadata TEXT`, если колонок нет, затем создаёт
`ix_facts_agent` (частичный, `WHERE agent_id IS NOT NULL`),
`ix_facts_episode_scope` (непартиальный индекс по `episode_id` — в дополнение
к старому частичному `ix_facts_episode`), `ix_facts_created`, таблицу `fact_meta` и
`ix_fact_meta_lookup`. CHECK к уже существующей таблице SQLite не добавляет,
поэтому объектность `metadata` стерегут триггеры `facts_meta_obj_ai` и
`facts_meta_obj_au` (оба `CREATE TRIGGER IF NOT EXISTS`); `CHECK` в `SCHEMA`
работает только для свежей базы. Старые строки остаются с `NULL`, backfill
`agent_id`/`metadata` и перестройка `fact_meta` для них не выполняются.

`_migrate()` SQLite идемпотентна и гоняется на каждом старте — отдельной
таблицы версий там нет. PostgreSQL, начиная с P1-схемы, ведёт
`meta.pg_schema_version`: `init_pg` применяет нумерованные миграции из
`_PG_MIGRATIONS` к каждой схеме (`public` — при старте, `tenant_*` — при
инициализации store/первом обращении) и записывает версию
после успешного применения. Миграция 1 переводит даты в `TIMESTAMPTZ`, кроме
полей `facts` с пустой строкой как старым sentinel-значением, и добавляет
CHECK/FK вокруг `facts`; миграция 2 добавляет nullable-колонку `facts.occurred_at`
типа `TIMESTAMPTZ` и индекс `ix_facts_occurred` без backfill; миграция 3
(`_pg_migrate_schema_v3`, этап 2) добавляет
`facts.agent_id TEXT` с CHECK длины 1…64 или `NULL`, `facts.metadata JSONB` с
CHECK `jsonb_typeof(metadata) = 'object'` или `NULL`, таблицу `fact_meta` с FK
`ON DELETE CASCADE` и индексы `ix_facts_agent`, `ix_facts_created`,
`ix_fact_meta_lookup`. На PostgreSQL `episode_id` покрыт существующим
частичным `ix_facts_episode` (`WHERE episode_id <> ''`); отдельный дубль
`ix_facts_episode_scope` там не создаётся. Миграция v3 идемпотентна:
`ADD COLUMN IF NOT EXISTS`, `CREATE TABLE/INDEX IF NOT EXISTS`, а CHECK
добавляются `NOT VALID` и затем `VALIDATE`. Старые записи на обеих СУБД
получают `NULL`; backfill не выполняется. Миграция 4
(`_pg_migrate_schema_v4`, этап 3) добавляет
`platform_member.source` (`ADD COLUMN IF NOT EXISTS ... NOT NULL DEFAULT
'manual'`), шесть таблиц входа/аудита из `_PG_AUTH_TABLES` и 11 индексов из
`_PG_AUTH_INDEXES`; она тоже идемпотентна и не переписывает данные — старые
членства получают `'manual'`. Миграция 5 (`_pg_migrate_schema_v5`, этап 4)
создаёт `work_*` из `_PG_WORK_TABLES` и
`_PG_WORK_INDEXES`; она аддитивна, данные не меняет, а таблицы/индексы
создаются через `IF NOT EXISTS`. Миграция 6 (`_pg_migrate_schema_v6`, этап 6)
добавляет `facts.use_count INTEGER NOT NULL
DEFAULT 0`, `facts.last_used_at TEXT NOT NULL DEFAULT ''` и CHECK
`facts_use_count_chk (use_count >= 0)` через `NOT VALID` + `VALIDATE`; старые
записи получают `0`/`''` без backfill, шаг идемпотентен. Миграция 7
(`_pg_migrate_schema_v7`, этап 7) добавляет
`facts.category TEXT NOT NULL DEFAULT ''`, `facts.policy_version INTEGER NOT
NULL DEFAULT 0` с CHECK `facts_policy_version_chk (policy_version >= 0)` и
`facts.policy_ref TEXT NOT NULL DEFAULT ''`, частичный индекс
`ix_facts_category`, таблицу `platform_policy` и индекс
`ix_platform_policy_scope`; старые записи не переписываются, шаг идемпотентен.
Миграция 8 (`_pg_migrate_schema_v8`, текущая `PG_SCHEMA_VERSION = 8`, P1
поиска) добавляет `facts.useful_count INTEGER NOT NULL DEFAULT 0`,
`facts.wrong_count INTEGER NOT NULL DEFAULT 0` и CHECK
`facts_useful_count_chk`/`facts_wrong_count_chk` (`>= 0`) через `NOT VALID` +
`VALIDATE`; старые записи получают `0`/`0` без backfill, шаг идемпотентен.
Подробности — в [postgres.md](postgres.md), [policies.md](policies.md) и
[ops.md](ops.md). SQLite добавляет
`occurred_at`, `agent_id`, `metadata`, `use_count`, `last_used_at`,
`useful_count` и `wrong_count` в
`_migrate()` (`ALTER TABLE` +
`CREATE INDEX IF NOT EXISTS`); этап 3 добавляет туда же
`platform_member.source` (только если колонки ещё нет); таблицы `work_*`
этапа 4 попадают в SQLite из `SCHEMA` при `init_db()`, без шагов в
`_migrate()`. Этап 7 добавляет в `_migrate()` колонки `category`,
`policy_version`, `policy_ref` и индекс `ix_facts_category` после проверки
наличия колонок (таблица `platform_policy` приходит из `SCHEMA`). Все миграции обязаны оставаться
идемпотентными: SQLite
проверяет колонки и индексы, PostgreSQL — фактический тип, наличие
ограничений и запись версии.

## Инварианты

```sql
select (select count(*) from facts) as facts,
       (select count(*) from facts_fts) as fts,
       (select count(*) from fact_keys) as keys;
-- три числа равны

select count(*) from fact_keys where fact_id not in (select id from facts);
-- 0

select count(*) from fact_hash where fact_id not in (select id from facts);
-- 0

select count(*) from facts where priority not between 1 and 100;
-- 0

select count(*) from facts where archived_at is null;
-- 0 (колонка NOT NULL DEFAULT '')

select count(*) from fact_meta
 where fact_id not in (select id from facts);
-- 0 (сироты fact_meta)

select count(*) from facts
 where metadata is not null
   and (case when json_valid(metadata)
             then json_type(metadata) <> 'object'
             else 1 end);
-- 0 (объектность metadata; CHECK для свежей базы и триггеры для мигрированной)

select count(*) from facts
 where agent_id is not null and length(agent_id) not between 1 and 64;
-- 0 (приложение проверяет slug на входе)
```

`ux_facts` — частичный уникальный индекс по активным строкам: среди
`archived_at=''` ключ `(topic, kind, text, source_path)` встречается не более
раза; архивные строки в уникальность не входят.

`fact_hash` — таблица sha-дедупа; строка в ней существует столько же, сколько её
факт: `/forget`, `/source/forget`, `/dedupe` и `_purge_facts` удаляют её вместе с
`fact_keys`, а `_migrate()` удаляет сирот на старте. Без этого `INSERT OR IGNORE`
не мог занять место в `fact_hash` для повторно добавленного текста — sha-дедуп
для этого текста ломался навсегда, а таблица накапливала лишние строки
(`tests/test_fact_hash.py`).

`fact_meta` — нормализованная проекция `facts.metadata`: по строке на каждый
ключ с типом `s`/`n`/`b`/`z` и каноническим текстом. Она переписывается при
записи/подтверждении факта с metadata и удаляется вместе с фактом (SQLite —
явно в `/forget`, `/source/forget`, `/dedupe` и `_purge_facts`; PostgreSQL —
каскадом FK). У записи без metadata строк в `fact_meta` нет. Прямое изменение
`facts.metadata` в обход API не обновит `fact_meta`; штатные пути записи
держат проекцию согласованной.

`meta` — служебные key/value: `embed_model` и `embed_dim` (какой моделью считаны
векторы; расхождение с env поднимает `embed_mismatch` и блокирует инкрементальный
`/reindex`, см. `docs/ops.md`), плюс будущие версии схемы.

Про `fact_vec` — отдельный разговор.

## Векторы удалённых фактов

Векторный индекс `vec0` должен удаляться вместе с фактом. Если при обновлении,
ручном вмешательстве или ошибке остались «сироты» — векторы без строки в
`facts`, — поиск может тратить часть `limit*2` на мёртвые записи, а файл базы
растёт. Поэтому удаление фактов, `/dedupe` и стартовая миграция очищают
`fact_vec` по id факта; согласованность проверяют `/doctor` и поле
`vec_orphans` в `/health`.

Архивные факты в векторный индекс не входят: обычный `/reindex` их
пропускает, а `force=true` удаляет все векторы (включая архивные) и считает
заново только активные. Вектор восстановленной записи не появляется сам —
после `POST /restore` нужен инкрементальный `POST /reindex`; до этого работают
лексический, сущностный и графовый каналы `/recall`.

Если счётчик не ноль, сначала сделайте бэкап, затем пересоберите векторы:
`POST /reindex?force=true` (полный пересчёт, метаданные модели обновятся).
Вручную удалять строки из `fact_vec` без понимания `rowid` не стоит.

## Размеры и рост

Ориентиры: текст и FTS занимают единицы килобайт на запись, а вектор
`float32` — примерно `4 × размерность` байт (для 1024 измерений это около
4 КБ на запись). Векторы — самая тяжёлая часть; при массовом импорте или
индексации кода считайте место и следите за числом сирот.
`metadata` хранится ещё раз как JSON в `facts` и нормализованными строками в
`fact_meta` (до 32 пар на факт) с индексом `ix_fact_meta_lookup`; это
дополнительный, но предсказуемый расход на фактах с разметкой.

## Бэкап и восстановление

```bash
# горячий бэкап без остановки сервиса
sqlite3 /srv/anamnesis/context.db ".backup /srv/anamnesis/backups/ctx-$(date +%F).db"
# восстановление
systemctl stop anamnesis
cp /srv/anamnesis/backups/ctx-YYYY-MM-DD.db /srv/anamnesis/context.db
systemctl start anamnesis
```

Копирование файла на живой базе без `.backup` тоже обычно работает (WAL), но
`.backup` не даёт поймать половину транзакции. Перед `/dedupe?apply=true`,
`/reindex` и любым `UPDATE` пачкой — бэкап обязателен.

**Ошибочное удаление.** `POST /archive` обратим: запись остаётся в базе и
возвращается `POST /restore` (с учётом конфликтов активных дублей, см.
[api.md](api.md#post-restore)). `DELETE /forget` и `POST /source/forget`
физически стирают строки и следы, включая архивные; вернуть их может только
резервная копия. Резервная копия нужна и до `POST /reindex?force=true`:
архивные векторы при этом удаляются.

## Код: `code_*`

Понимание кода не добавляет колонок в `facts` и не смешивается с памятью.
Четыре таблицы:

- `code_repo(id, name UNIQUE, description, created_at, updated_at)`;
- `code_file(id, repo_id, path, language, content, content_hash, size_bytes,
  line_count, parse_error, parser, indexed_at, UNIQUE(repo_id,path))` — здесь
  лежит полный текст файла для snippet-выдачи, поэтому бэкап теперь содержит
  и код;
- `code_symbol(id, repo_id, file_id, parent_id, name, qualified_name, kind,
  start_line, end_line, signature, docstring, tokens, is_exported, ...)`;
- `code_edge(id, repo_id, src_file_id, src_symbol_id, dst_name, dst_symbol_id,
  kind, line, confidence, UNIQUE(...))` — `imports`, `calls`, `inherits`,
  `implements`, `references`; `dst_symbol_id=0` означает неразрешённый вызов.

Удаление репозитория (`DELETE /code/repo?name=`) удаляет его файлы, символы и
рёбра в одной транзакции; `prune=true` удаляет отсутствующие в новом
пейлоаде файлы. В PostgreSQL те же таблицы создаются в схеме каждого тенанта
и в `public` для default. Подробности — [code.md](code.md).

## Платформенные таблицы и тенанты

Control-plane (только default):

- `platform_tenant(id, slug UNIQUE, name, status, created_at, updated_at)` —
  `default` создаётся при инициализации; остальные через API;
- `platform_token(id, tenant_slug, name, token_hash UNIQUE, token_prefix,
  role, scopes, created_at, last_used_at, expires_at, revoked_at)` — sha256
  сырого `ana_`-токена; сам токен не хранится. `scopes` — CSV-подмножество
  роли, пусто = скоупы роли. `revoked_at` — мягкий отзыв.
- `platform_policy(id, scope_kind, scope_id, version, policy, created_at,
  updated_by)` — неизменяемые версии политик извлечения (этап 7):
  `scope_kind` ∈ `tenant|team|profile`, `version > 0`,
  `UNIQUE(scope_kind, scope_id, version)`, `policy` — канонический JSON
  документа, `updated_by` — кто опубликовал. Версии только добавляются;
  индекс `ix_platform_policy_scope(scope_kind, scope_id, version DESC)`.
  Как и другие `platform_*`, таблица создаётся в тенантных SQLite-файлах и
  схемах PostgreSQL пустой копией, но читается только из default/`public`.

В именованном тенанте все таблицы памяти/графа/LLM/кода — свои. SQLite:
`TENANT_DIR/<slug>.db` (по умолчанию `tenants/` рядом с `ANAMNESIS_DB`);
PostgreSQL: схема `tenant_<slug>` с поисковым `search_path = tenant_<slug>,
public`. Таблицы `platform_*` в тенантном хранилище — пустые копии для
единого `SCHEMA`, авторизация их не читает. Тенант нельзя удалить, только
`disabled`; данные при этом сохраняются.

**Бэкап.** Для PostgreSQL `pg_dump` включает все схемы `tenant_*`; проверьте
их наличие в дампе. Для SQLite копируйте/делайте `.backup` не только
`ANAMNESIS_DB`, но и все файлы `ANAMNESIS_TENANT_DIR/*.db` (целостный набор —
на остановленном сервисе или согласованно через `sqlite3 .backup` для
каждого файла). Восстановление — вернуть файлы/схемы на место; реестр
`platform_tenant` должен соответствовать каталогу. Тенанты создаются пустыми:
перенос старых данных — отдельная ручная операция.

## Аккаунты, сессии и аудит (этап 3)

Таблицы входа — часть control plane: авторизация читает их только из
default-хранилища (как `platform_tenant`/`platform_token`). В SQLite они
создаются в `SCHEMA` через `CREATE TABLE IF NOT EXISTS`; в PostgreSQL входят в
`_PG_AUTH_TABLES`/`_PG_AUTH_INDEXES` и в схему v4 каждого инициализируемого
хранилища. В тенантном SQLite-файле/схеме PostgreSQL это пустые копии для
единого `SCHEMA`, авторизация их не читает.

| Таблица | Назначение | Ключевые поля и инварианты |
|---|---|---|
| `platform_account` | учётная запись человека | `username UNIQUE`, `email` (`NULL` или адрес), `display_name`, `password_hash` (PHC Argon2id или `''`), `status` (`active`/`disabled`), `is_root`, `root_source` (`local`/`oidc`/`''`), `profile_slug UNIQUE`, `created_at`, `updated_at`, `last_login_at` |
| `platform_identity` | внешняя identity OIDC | `account_id`, `provider`, `subject`, `UNIQUE(provider, subject)`, `email`, `email_verified` (`0`/`1`), `created_at`, `last_login_at` |
| `platform_session` | серверные сессии входа | `token_hash UNIQUE`, `account_id`, `created_at`, `expires_at`, `last_seen_at`, `revoked_at`, `csrf_hash`, `user_agent`, `ip_hash` |
| `platform_auth_event` | аудит безопасности | `created_at`, `kind`, `account_id`, `actor_account_id`, `actor_name`, `provider`, `subject`, `detail`, `rate_key`, `ip_hash`, `user_agent` |
| `platform_auth_flow` | одноразовые OIDC-потоки (state/PKCE) | `state_hash UNIQUE`, `provider`, `code_verifier`, `redirect_uri`, `next_path` (по умолчанию `/ui/`), `created_at`, `expires_at`, `used_at` |
| `platform_group_map` | правила группа IdP → команда/роль/root | `provider`, `group_name`, `team_slug` (`''` для правила только с `grant_root`), `role` (`reader`/`editor`/`admin`), `grant_root`, `enabled`, `created_at`, `updated_at`, `UNIQUE(provider, group_name, team_slug)` |

Новые индексы входа (SQLite — те же имена, что в PostgreSQL):
`ux_platform_account_email` (частичный уникальный, `ON platform_account(email)
WHERE email IS NOT NULL`), `ix_platform_account_status`,
`ix_platform_identity_account`, `ix_platform_session_account`,
`ix_platform_session_expires`, `ix_platform_auth_event_created`,
`ix_platform_auth_event_account`, `ix_platform_auth_event_rate`,
`ix_platform_auth_event_kind`, `ix_platform_auth_flow_expires`,
`ix_platform_group_map_provider` — всего 11 новых. Пустой email хранится как `NULL`,
поэтому частичный индекс не мешает нескольким аккаунтам без email; `username`
и `profile_slug` уникальны обычными `UNIQUE`. В `platform_member` колонка
`source TEXT NOT NULL DEFAULT 'manual'` отличает ручное назначение (`manual`)
от синхронизированного с группой (`oidc`); ручные членства синхронизация не
перезаписывает.

**Что хранится и что нет.**

- пароли — только в виде PHC-строки Argon2id (`argon2-cffi`, тип `ID`,
  `hash_len=32`, `salt_len=16`; параметры по умолчанию `time_cost=3`,
  `memory_cost=65536` KiB, `parallelism=2`, переопределяются `ANAMNESIS_AUTH_ARGON2_*`;
  при входе с изменившимися параметрами хеш пересчитывается). `password_hash=''`
  означает аккаунт только для OIDC; открытый пароль в БД и аудит не пишется;
- токены сессии и CSRF — случайные 256 бит; в БД только их SHA-256
  (`platform_session.token_hash`, `csrf_hash`). Сырой токен живёт в cookie
  браузера и в ответе на вход; в таблицах его нет;
- OIDC `state` — в `platform_auth_flow` только SHA-256 (`state_hash`), сырой
  state лежит в `__Host-anamnesis_oidc`/`anamnesis_oidc`. PKCE
  `code_verifier` хранится в `platform_auth_flow` открыто, потому что нужен для
  обмена кода на токен; поток помечается `used_at` ровно один раз, а
  `purge_flows()` при старте удаляет потоки старше суток. `client_secret`,
  `access_token` и authorization code в БД не записываются;
- IP-адрес — только `ip_hash = SHA-256("anamnesis-ip:" + адрес)` (в сессиях и
  аудите); сырой IP не сохраняется. `rate_key` для ограничения локальных
  входов — `SHA-256(username.strip().lower()[:128] + "|" + ip_hash)`; в
  `platform_auth_event` пишутся только коды/краткие причины (`detail` до 500
  символов), `user_agent` до 255, без паролей, токенов и кодов OIDC;
- `platform_identity.email` заполняется только для подтверждённого адреса
  (`email_verified=1`), иначе остаётся пустым.

**Миграция SQLite.** Новые таблицы создаются из `SCHEMA` (там только
`CREATE TABLE/INDEX IF NOT EXISTS`) на каждом старте `init_db()`/инициализации
store. В `_migrate()` колонка `platform_member.source` проверяется через
`PRAGMA table_info(platform_member)`; если её нет, выполняется
`ALTER TABLE platform_member ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'`,
затем коммит и запись в журнал. Старые назначения получают `'manual'`, новые
строки без явного `source` — тоже `'manual'`. Повторный старт ничего не меняет;
данные аккаунтов, identity и сессий не бэкфиллятся.

## Задачи, сессии и журнал процесса (этап 4)

В отличие от `platform_*`, таблицы трекера живут **в каждом store** (личном
профиле, команде, именованном тенанте и `default`): у каждого SQLite-файла или
PG-схемы свои `work_*` и независимые id. В SQLite они создаются из `SCHEMA`
через `CREATE TABLE/INDEX IF NOT EXISTS` при `init_db()`/инициализации store;
в PostgreSQL входят в `_PG_WORK_TABLES`/`_PG_WORK_INDEXES` и в миграцию v5.
Контракт — [work.md](work.md).

| Таблица | Назначение | Ключевые поля и инварианты |
|---|---|---|
| `work_project` | проект/доска store | `key UNIQUE` (slug), `name`, `description`, `status` (`active`/`archived`), `created_by`, `created_at`, `updated_at` |
| `work_task` | задача/цель/идея | `project_id`, `parent_id`, `kind`, `title`, `description`, `acceptance`, `status` (`pending`/`active`/`blocked`/`paused`/`done`/`cancelled`), `priority` 0…100, `stage`, `owner_profile_slug`, `assignee_agent`, `claimed_by`, `claim_expires_at`, `progress_current`/`progress_total`, `version` ≥ 1, `archived_at`; CHECK прогресса (либо `0/0`, либо `total>0` и `current<=total`) |
| `work_dependency` | рёбра между задачами | `task_id`, `depends_on_id`, `relation` (`blocks`/`relates`/`duplicates`/`supersedes`), `PRIMARY KEY(task_id, depends_on_id, relation)`, `CHECK(task_id <> depends_on_id)` |
| `work_session` | карточка сессии | `episode_id UNIQUE`, `agent_id`, `title`, `status` (`active`/`paused`/`ended`), `started_at`, `last_seen_at`, `ended_at`, `created_by` |
| `work_task_session` | связь задача↔сессия | `task_id`, `episode_id`, `role` (`primary`/`supporting`), `PRIMARY KEY(task_id, episode_id)`; частичный уникальный индекс не даёт двух `primary` у задачи |
| `work_event` | append-only журнал | `project_id`, `task_id` (nullable), `episode_id`, `kind`, `body`, `data` (JSON-объект; SQLite `CHECK(json_valid(data))`, PostgreSQL `JSONB`), `actor_kind`, `actor_id`, `actor_name`, `created_at`; API не меняет и не удаляет строки |
| `work_fact_link` | связь задачи или события с фактом | `task_id` **или** `event_id` (ровно одно; CHECK), `fact_id`, `created_by`, `created_at`; частичные уникальные индексы по `(task_id, fact_id)` и `(event_id, fact_id)` |

Всего 20 индексов `ix_work_*`/`ux_work_*`: `ix_work_project_status`,
`ix_work_task_project`, `ix_work_task_parent` (partial по `parent_id`),
`ix_work_task_assignee` (partial `assignee_agent <> ''`),
`ix_work_task_claimed` (partial `claimed_by <> ''`),
`ix_work_task_claim` (partial `claim_expires_at IS NOT NULL`),
`ix_work_task_archived`, `ix_work_dependency_depends`,
`ix_work_session_agent`, `ix_work_session_status`,
`ux_work_task_session_primary` (partial unique `WHERE role='primary'`),
`ix_work_task_session_episode`, `ix_work_event_task`, `ix_work_event_project`,
`ix_work_event_episode` (partial `episode_id <> ''`), `ix_work_event_kind`,
`ix_work_event_created`, `ux_work_fact_link_task`,
`ux_work_fact_link_event`, `ix_work_fact_link_fact`.

**Связи и различия СУБД.** В SQLite внешние ключи у `work_*` не объявлены:
ссылочная целостность поддерживается логикой API. В PostgreSQL v5 заданы FK:
`work_task.project_id → work_project(id) ON DELETE RESTRICT`,
`work_task.parent_id → work_task(id) ON DELETE SET NULL`,
`work_dependency.task_id/depends_on_id → work_task(id) ON DELETE CASCADE`,
`work_task_session.task_id → work_task(id)` и `episode_id →
work_session(episode_id)` (оба `ON DELETE CASCADE`),
`work_event.project_id → work_project(id) ON DELETE SET NULL`,
`work_event.task_id → work_task(id) ON DELETE SET NULL`,
`work_fact_link.task_id → work_task(id)`, `event_id → work_event(id)` и
`fact_id → facts(id)` (все `ON DELETE CASCADE`). Поэтому физическое удаление
факта через `/forget`, `/source/forget` или `/dedupe` в PostgreSQL уносит и
его `work_fact_link`. В SQLite внешние ключи у `work_*` не объявлены: связи
задач и событий с фактом удаляет триггер `facts_work_link_ad` (`AFTER DELETE
ON facts`), а остальные ссылки целостны, пока API не удаляет задачи, сессии и
события физически. Выдача связей по задаче/событию в обоих случаях делает
JOIN с `facts` и показывает только живые строки фактов.

**Бэкап и миграция.** Отдельных таблиц/схем для трекера нет: он попадает в тот
же файл SQLite или `pg_dump` всех схем, что и остальные данные store. Для
SQLite старые базы получают `work_*` из `SCHEMA` при следующем старте, без
изменения существующих таблиц; для PostgreSQL миграция v5 аддитивна и
идемпотентна (см. [postgres.md](postgres.md)). События не переписываются;
`work_task.version` — оптимистическая блокировка задачи.

## MemFS: markdown-документы в БД

MemFS хранит канонический markdown и его историю в четырёх таблицах (создаются
в SQLite `SCHEMA` и в PostgreSQL `_PG_TABLES`/`_PG_INDEXES` для `public` и
каждой схемы тенанта):

- `memfs_doc(id, path UNIQUE, kind, title, content, content_hash, rev, status,
  created_at, updated_at)` — живое состояние документа; `status='live'` или
  `'deleted'` (tombstone с `content=''`); `rev` — номер последней ревизии;
  индекс `ix_memfs_doc_status`.
- `memfs_commit(id, parent_id, created_at, source, message, tree_hash, changes)` —
  линейная история коммитов (один на мутацию), `changes` — JSON-список
  `{path, action, rev, content_hash, blocks}`; `parent_id` — предыдущий id.
- `memfs_revision(id, doc_id, path, rev, content, content_hash, commit_id,
  created_at, source, note, UNIQUE(doc_id, rev))` — полная копия содержимого
  каждой ревизии, включая tombstone. Индексы по `path`, `commit_id`.
- `memfs_block(doc_id, block_id, fact_id, position, retired_at,
  PRIMARY KEY(doc_id, block_id))` — соответствие блоков markdown живым/
  погашенным фактам. `fact_id` — обычный id `facts` (0, если факт ещё не
  назначен); partial unique `ux_memfs_block_fact(fact_id) WHERE fact_id>0`,
  индексы по `doc_id,position` и `fact_id`.

Производные факты живут в `facts` (`source='memfs'`, `source_path=
'memfs://<path>#<block_id>'`), поэтому обычные FTS-триггеры, `fact_keys`,
`fact_entity`, граф и `fact_vec` работают без отдельных таблиц поиска. В
SQLite `memfs_block` объявлена `WITHOUT ROWID`; в PostgreSQL — с
`BIGINT GENERATED BY DEFAULT AS IDENTITY` для `id` документов/ревизий/коммитов
и partial unique index. `memfs_doc` — живая проекция; историю даёт
`memfs_revision`.

`memfs_commit.tree_hash` — sha256 по отсортированным живым редактируемым
документам (`path\0 sha256(content)\n`); он не включает генерируемые README/
index/manifest и read-only проекции, которые пересчитываются при экспорте.
Экспорт и формат — [memfs.md](memfs.md).

## Профиль и таймлайн

- `profile_slot(topic, sub_topic, kind, value, confidence, source,
  source_fact_id, version, created_at, updated_at, PRIMARY KEY(topic, sub_topic))`
  (`WITHOUT ROWID` в SQLite) — текущие значения слотов. Индексы по
  `updated_at`, `kind`, `source_fact_id`. `confidence` — `REAL`/`DOUBLE
  PRECISION`; `source_fact_id` ссылается на `facts.id` логически (не FK, чтобы
  hard-delete факта не ломал профиль); очистка выполняется в `_purge_facts`,
  `/forget`, `/dedupe` и `_cleanup_profile_timeline`.
- `timeline_event(id, occurred_at, occurred_end, granularity, title, detail,
  source, topic, dedupe_key, search_text, version, created_at, updated_at)` —
  события; `occurred_end` — исключающий конец интервала; `search_text` —
  casefold(`title + "\n" + detail`). Partial unique
  `ux_timeline_dedupe(dedupe_key) WHERE dedupe_key<>''`; индексы по
  `occurred_at`, `occurred_end`, `source`, `topic`.
- `timeline_fact(event_id, fact_id, PRIMARY KEY(event_id, fact_id))` —
  связи событий с фактами; индекс `ix_timeline_fact_fact`. При удалении факта
  ссылки чистятся, событие остаётся.

В PostgreSQL `timeline_event.id` — `BIGINT GENERATED BY DEFAULT AS IDENTITY`;
остальные типы колонок зеркалят SQLite (`REAL` → `DOUBLE PRECISION`).
Профиль и таймлайн не входят в FTS/векторы/граф и не имеют TTL. Таблицы
включены в `TABLES` тестовой фикстуры PostgreSQL, поэтому `TRUNCATE` в тестах
очищает и их; в рабочей БД они создаются идемпотентно в `init_db`/`_migrate`.
Контракт — [profile-timeline.md](profile-timeline.md).
