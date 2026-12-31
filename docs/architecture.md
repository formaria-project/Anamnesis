# Архитектура

## Задача

Агенту (MCP-клиенту, shell-хуку, скрипту или приложению) и модели с небольшим
окном нужна одна долговременная память: факты о системе, настройках, решениях и
ограничениях. Anamnesis разворачивается на собственном сервере или локальной
машине, доступен по HTTP, не требует облака и переживает перезапуски.

Три требования, из которых выросла вся конструкция:

1. **Жёсткий бюджет.** В промпт попадает 400–900 символов, не «сколько нашлось».
   Иначе память съедает окно модели и вредит больше, чем помогает.
2. **Одна точка правды.** SQLite-файл или схема PostgreSQL. Бэкап — согласованный
   снимок базы, миграции — на старте, отладка — SQL.
3. **Без внешних сервисов хранения.** Нет Qdrant, нет Redis, нет брокера
   очередей. Сервис, эмбеддер и опциональные LLM/реранкер.

## Слои

Диаграмма ниже показывает SQLite-контур. В PostgreSQL те же слои работают на
`tsvector` и `pgvector`; различия описаны в [postgres.md](postgres.md).

```
┌──────────────────────────────────────────────────────────────────────┐
│ потребители                                                          │
│  MCP-клиент   shell-хук   HTTP-клиенты и SDK   скрипты               │
└──────────────┬──────────────────────────┬────────────────────────────┘
               │ POST /recall_hook        │ GET /recall, POST /remember
               ▼                          ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Anamnesis :8090 (FastAPI + uvicorn, юнит anamnesis.service)            │
│                                                                       │
│  require_token ──► эндпоинт ──► _recall_run / _remember_one           │
│                        │             │                                │
│                        │             ├── _nkey      (нормализация)    │
│                        │             ├── _garbage   (проверка записи) │
│                        │             ├── _near_dup  (Jaccard ≥ 0.9)   │
│                        │             └── _embed ──► bge-m3            │
│                        ▼                                              │
│  FTS5 bm25 (facts_fts) + sqlite-vec (fact_vec) ──► RRF ──► priority   │
│                        │                                              │
│                        ▼                                              │
│  max_chars → per_topic → dedup(Jaccard основ) → budget                │
└──────────────────────────────────────────────────────────────────────┘
               │
               ▼
        /srv/anamnesis/context.db  (WAL, один файл)
```

## Потоки

### 1. Запись

```
POST /remember {text, topic, kind, tags, source, pinned, priority}
  ├── схлопывание пробелов
  ├── _garbage: пусто / только вызовы тулов / слишком коротко / оборванный ход
  │      → {"action":"skipped","reason":"…"}   (в базу не идёт)
  ├── _nkey: sha1 от «букв и цифр» без обёрток «U:», «>», «[ran tool: …]», lower, ё→е
  │      нашли такой ключ? → UPDATE updated_at/tags/pinned/priority
  │                          {"action":"duplicate"}
  ├── _near_dup: кандидаты через FTS по основам слов, Jaccard ≥ 0.9 в том же kind
  │      (только fact/decision/constraint/settings) → склейка
  │                          {"action":"merged"}
  ├── INSERT ... ON CONFLICT(topic,kind,text) DO UPDATE
  │                          {"action":"inserted"} или {"action":"updated"}
  └── вектор: _embed → fact_vec (rowid = fact_id), единственный бэкенд
```

Вектор пишется **после** коммита и отдельно: недоступный эмбеддер не блокирует
запись, факт остаётся доступен через FTS.

### 2. Поиск

```
GET /recall?q=…&limit=5&budget=400
  ├── FTS: OR по 12 словам запроса, bm25, top limit*3
  │        вклад: fts_w / (RRF_K + rank), RRF_K=18
  ├── вектор: bge-m3 → cosine, top limit*2
  │        вклад: vec_w / (RRF_K + rank)   (складывается с FTS-вкладом)
  ├── score = RRF × (0.5 + priority/100)   приоритет усиливает, но не переворачивает
  ├── опционально: реранк top-N (по умолчанию off)
  └── выдача: max_chars → per_topic → dedup → budget
```

У каждого факта есть `use_count` и `last_used_at`. Реальная выдача `/recall`
с явным `track_hits=true` (по умолчанию `false`) одним батчем увеличивает
`hits` и usage; `/recall_hook`, `/context`, `/memories` и `track_hits=false`
usage не пишут. Явная оценка полезности (`POST /feedback useful|wrong`)
хранится в `useful_count`/`wrong_count` и отдельным множителем `0.5…1.5`
влияет на `score` (не на `score_no_decay` и `min_score`).
Экспериментальное затухание (`ANAMNESIS_DECAY=1`, по умолчанию выключено)
после ранжирования и до `limit` умножает скор на `0.3…1.5`: свежесть
последнего обращения и логарифмическая частота, с защитой
`pinned`/`constraint`/`decision`, не отбрасывая записи. При включённом флаге
пул кандидатов каналов расширяется. Формула, границы и ограничения —
[retrieval.md](retrieval.md#затухание-по-обращениям-этап-6).

### 3. Автоподхват (хук)

```
hook_event → stdin JSON ─► клиент (4 мс) ─► POST /recall_hook
                                             ├── если q < 8 символов: пусто
                                             ├── _recall_run(limit*3, budget*3, max_chars≤500)
                                             ├── пересечение основ слов запроса и факта == 0 → выброс
                                             ├── score < min_score (0.0405) → выброс
                                             ├── порядок: score + 0.02 × overlap
                                             └── построчная нарезка: per_line = max_chars // limit
                                            ◄── {"context": "- [тема] факт…", "n": 3}
context ─► в сообщение пользователя (не в system prompt)
```

Важное решение: память вставляется **в user-сообщение**, а не в системный промпт —
иначе каждый ход инвалидирует кеш промпта.

### 4. Наполнение

```
HTTP-клиент / SDK ──► POST /remember, /remember_bulk, /source/version
документы и код   ──► коннекторы SDK ──► /ingest или /code/index
транскрипт        ──► server/session_ingest.py ──► модель или фильтр ──► факты
```

Клиентские коннекторы режут документы на чанки и передают их по HTTP; сервер не
читает диск. `POST /ingest` ставит запись в очередь и возвращает управление, а
фоновый воркер считает эмбеддинги. Для явного управления версиями документов
есть `/source/version`. Подробнее — [ingestion.md](ingestion.md).

### 5. Граф знаний и LLM-консолидация

```
POST /remember / ingest → факт, fact_entity, fact_link
                              │ (та же транзакция)
                              ▼
                      graph_node (fact/entity) ── mentions ── graph_edge
                              ▲                                   ▲
             POST /graph/edge │              fact_link ──── типизированные рёбра
                              │                                   │
                         GET /graph/*  (BFS/path/facts)      GET /recall?graph_w>0

новая запись → llm_job(new) → _llm_worker → модель (OpenAI-compatible)
                                  │
                    строгая проверка id/типа/confidence
                                  ▼
              ADD / UPDATE / DELETE / NOOP (мягкое погашение)
              relations/conflicts → fact_link + graph_edge + fact_conflict

Dream по расписанию → тема/батч → insights (≥2 evidence) ── _remember_one
                                            └── derived_from → graph/fact_link
```

Модуль `server/anamnesis.py` владеет транзакциями и проверками; отдельный
`server/llm_consolidator.py` только формирует сообщения и разбирает ответ
OpenAI-совместимого провайдера. Модель не имеет доступа к БД и не исполняет
сырой вывод. `graph_node`, `graph_edge`, `fact_conflict`, `llm_job` создаются
идемпотентно в SQLite и PostgreSQL. Графовый сигнал recall выключен по
умолчанию (`graph_w=0`), LLM выключена без `ANAMNESIS_LLM_URL` +
`ANAMNESIS_LLM_MODEL`; это аддитивные возможности. Детали модели, API и
гарантий — в [graph-llm.md](graph-llm.md).

### 6. Понимание кода

```
POST /code/index {repo, files[{path,text}]}
        │ sha256/лимиты/секрет-фильтры
        ▼
server/code_understanding.py: parse_file (Python AST, структурный сканер)
        │ symbols[] + edges[]
        ▼
code_repo → code_file → code_symbol (parent_id) + code_edge
        │                      ▲
        │ prune/force/incremental по content_hash
        ▼
/code/outline /search /definition /references /callgraph /impact /context
        ▲
SDK CodeRepoConnector / MCP code_index + code_navigate
```

Код отделён от памяти: свои таблицы в том же тенантном хранилище, свой API;
`/recall` не смешивает факты и код. Индексация — push: файлы присылает
клиент, сервер не читает диск. Python разбирается stdlib `ast`, остальные
языки — структурным сканером без tree-sitter; search нормализует camelCase/
snake_case. Рёбра-вызовы резолвятся по qualified name/имени/хвосту с
приоритетом того же файла. Детали и ограничения — [code.md](code.md).

### 7. Мультитенантность и платформа

```
HTTP: X-Context-Token + X-Context-Team → middleware → Identity(tenant, role, scopes, profile, team, store)
       └─ legacy TOKEN → root/default (пустой — только с ANAMNESIS_ALLOW_INSECURE=1)
       └─ ana_… → sha256 → platform_token (control-plane default)
                         └─ revoke/expiry/tenant disabled → 401
       └─ X-Context-Team → platform_team + platform_member
                          └─ store t_<team>, scopes ∩ роль участника
       │ contextvar
       ▼
 require_token (read/write/admin) → endpoint → _conn() текущего тенанта
                                   │
             default: ANAMNESIS_DB / public
             tenant:  TENANT_DIR/<slug>.db / schema tenant_<slug>
             profile: u_<profile>; team: t_<team> (отдельные store-тенанты)
```

`platform_tenant` и `platform_token` читаются всегда из default-хранилища.
Таблицы памяти/графа/LLM/кода у тенанта свои; переключение — `_conn()` по
`ContextVar`, без общего `WHERE tenant_id`. Фоновые воркеры очереди, LLM,
maintenance и graph backfill итерируют активные тенанты, устанавливая
контекст на шаг; на одну базу их запускает только один процесс-лидер
(advisory lock в PostgreSQL или lock-файл в SQLite), остальные процессы ждут
и подхватывают роль. PostgreSQL работает через пул `psycopg_pool`. Запросы
получают `X-Request-ID` и пишут структурированный журнал в stderr.
Управление реестром и чужими токенами — только `is_root`;
`admin` тенанта ограничен своим хранилищем. Профиль человека — личный store
`u_<profile>`, команда — общий `t_<team>`; `X-Context-Team` выбирает общий
store на запрос, а без него токен работает с личным. SDK/коннекторы живут в
`sdk/`. Модель, API и границы — [platform.md](platform.md) и
[teamwork.md](teamwork.md).

### 8. Профиль и таймлайн

```
POST /profile/slot ──► profile_slot (PK topic, sub_topic; version)
GET  /profile       ──► keyset (topic, sub_topic), фильтры topic/prefix/kind
POST /timeline      ──► timeline_event + timeline_fact
GET  /timeline      ──► overlap по occurred_at/occurred_end, q/search_text,
                        фильтры source/topic/fact_id, keyset (occurred_at,id)
```

Это отдельные от `facts` таблицы: слоты — текущее значение по ключу, события —
датированные записи с интервалом и ссылками на факты. Они не попадают в
FTS/векторы/RRF, не имеют TTL и не меняются LLM-консолидацией; чтение идёт
чистым SQL без эмбеддингов, поэтому латентность не зависит от модели.
Ссылки на факты логические (без FK), при hard-delete факта обнуляются, а
слот/событие остаются. Контракт, курсоры и гранулярности —
[profile-timeline.md](profile-timeline.md).

### 9. MemFS

```
PUT /memfs/file (base_rev, force) ──► parse/render markdown (server/memfs.py)
        └─ один memfs_commit + memfs_revision + memfs_doc(rev+1)
        └─ _mf_reconcile: memfs_block ↔ facts(source='memfs', source_path)
        └─ FTS-триггеры, fact_keys, сущности, граф; embed best-effort после commit
GET /memfs/history|diff|rollback ──► memfs_revision; rollback = новая ревизия
GET /memfs/export ──► json/tar/tar.gz/zip/git-bare-tar (stdlib, детерминировано)
```

Канонический markdown — источник истины, БД — его хранилище и журнал; `facts`
и всё, что из них строится (поиск, граф, векторы), — производный индекс.
Блок с тем же `id` при смене текста порождает новый факт и гасит старый с
переносом `hits`/`revision_count`; производные факты защищены от обычных
`/forget`/`/pin`/`/verify`/`/dedupe`/TTL. Один запрос-мутация — один коммит,
ревизия и пересчёт facts в той же транзакции. Нет файлового watcher: сервер не
читает и не пишет диск, обмен — только API/архивы. Подробно — [memfs.md](memfs.md).

### 10. Задачи, сессии и журнал процесса (этап 4)

```
GET /work/ready ──► work_task + work_dependency(blocks) + вычисляемые blocked/ready
POST /work/tasks ──► work_task + work_event(created) в одном store
POST .../claim ──► claimed_by/claim_expires_at + version+1 + work_event(claimed)
POST .../events ──► work_event(append-only) + материализованные status/progress/stage
                    └─ _propagate_dependents: auto blocked/unblocked для blocks
GET /work/events ──► лента по id с before_id-пагинацией и фильтрами
```

Трекер (`server/work.py`) — структурные данные в том же store и той же
транзакционной БД, что и память: `work_project`, `work_task`,
`work_dependency`, `work_session`, `work_task_session`, `work_event`,
`work_fact_link`. Это не факты и не провенанс: они не индексируются в
FTS/векторы/граф, не участвуют в `/recall`, `/context`, TTL и LLM-консолидации;
чтение и запись идут чистым SQL. `work_task.status` — материализованное поле,
`blocked`/`ready` — вычисляемые по графу зависимостей и активному claim,
`version` — оптимистическая блокировка, `work_event` — append-only журнал.
TTL claim ленивый (фонового снятия нет). Сессии — карточки с `episode_id`;
связи задача↔сессия и задача/событие↔факт хранят только ссылки (факты не
копируются). Права и изоляция — общие для store (токен, роль участника,
`X-Context-Team`), плюс владелец записи/`admin` для архива и статуса проекта,
`admin` для `force`; MCP и SDK — тонкие обёртки `/work/*`. HTML/JS-страницы
`/ui` появятся на этапе 5; автоматического извлечения задач из чата нет.
Контракт — [work.md](work.md).

## Почему именно так

| Решение | Причина |
|---|---|
| PostgreSQL 16 + pgvector — production-бэкенд; SQLite — режим по умолчанию и путь отката | PostgreSQL даёт общую транзакцию, HNSW/GIN и физическую изоляцию тенантов; SQLite остаётся автономным: один файл, бэкап копированием, нулевая настройка для малых баз ([postgres.md](postgres.md)) |
| FTS5 + вектор, а не только вектор | запросы с кодами вроде `PSU450` или `GPU100` ловятся лексикой, а перефраз — вектором |
| sqlite-vec, без отдельного векторного сервера | меньше демонов и сетевых хопов; векторного индекса в PostgreSQL достаточно для большинства задач |
| RRF, не сложение нормализованных скоров | bm25 и cosine несоизмеримы, ранги соизмеримы |
| Приоритет множителем 0.5–1.5 | `constraint` должен всплывать, но не отменять релевантность |
| Хук на сервере | клиент остаётся тонким: тюнинг выдачи не требует обновлять агента |
| MemFS в БД, а не в файлах | транзакция markdown + ревизия + факты + FTS/эмбеддинги; API один для агентов и тенантов, git-экспорт воспроизводим |
| Профиль/таймлайн без эмбеддингов | структурные данные читаются SQL; recall не смешивает их с фактами и не тратит бюджет на профиль |
| Трекер в том же store, отдельные таблицы | нет второго сервиса/хранилища; изоляция store и бэкап наследуются, а задачи/журнал не смешиваются с памятью и её поиском |
