# Архитектура

## Задача

Агент (Hermes, OpenCode, любой скрипт) и локальная модель с малым окном должны иметь
одну долговременную память: факты о железе, настройках, решениях и ограничениях.
Память живёт на домашнем сервере, доступна по HTTP из LAN, не требует облака и
переживает перезапуски.

Три требования, из которых выросла вся конструкция:

1. **Жёсткий бюджет.** В промпт попадает 400–900 символов, не «сколько нашлось».
   Иначе память съедает окно модели и вредит больше, чем помогает.
2. **Одна точка правды.** Файл SQLite. Бэкап — копия файла, миграция — скрипт на
   старте, отладка — `select`.
3. **Без демонов сверху.** Нет Qdrant, нет Redis, нет очередей. Сервис + эмбеддер.

## Слои

```
┌──────────────────────────────────────────────────────────────────────┐
│ потребители                                                          │
│  Hermes (shell-хук pre_llm_call)   OpenCode   скрипты   ctxagent MCP  │
└──────────────┬──────────────────────────┬────────────────────────────┘
               │ POST /recall_hook        │ GET /recall, POST /remember
               ▼                          ▼
┌──────────────────────────────────────────────────────────────────────┐
│ contextd :8090 (FastAPI + uvicorn, юнит contextd.service)             │
│                                                                       │
│  require_token ──► эндпоинт ──► _recall_run / _remember_one           │
│                        │             │                                │
│                        │             ├── _nkey      (нормализация)    │
│                        │             ├── _garbage   (мусор?)          │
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
        /srv/contextd/context.db  (WAL, один файл)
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
скилы (89 каталогов) ──► skills_index.py ──► чанки 700 симв. ──► topic skill/<имя>, kind skill
история чатов        ──► sessions_index.py ──► окна диалога   ──► topic chat/<YYYY-MM>, kind chat
Nextcloud / inbox    ──► ctxagent :8091   ──► чанки ~1100 симв. ──► topic nc/<путь>, inbox/<файл>
транскрипт ──────────► session_ingest.py  ──► модель-экстрактор ──► 1–10 фактов
```

Индексаторы инкрементальны: хеш файла/сессии в `*.state.json`, при изменении старые
чанки удаляются через `DELETE /forget?id=` и заливаются новые.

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

Модуль `server/contextd.py` владеет транзакциями и проверками; отдельный
`server/llm_consolidator.py` только формирует сообщения и разбирает ответ
OpenAI-совместимого провайдера. Модель не имеет доступа к БД и не исполняет
сырой вывод. `graph_node`, `graph_edge`, `fact_conflict`, `llm_job` создаются
идемпотентно в SQLite и PostgreSQL. Графовый сигнал recall выключен по
умолчанию (`graph_w=0`), LLM выключена без `CONTEXTD_LLM_URL` +
`CONTEXTD_LLM_MODEL`; это аддитивные возможности. Детали модели, API и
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
       └─ legacy TOKEN → root/default
       └─ ana_… → sha256 → platform_token (control-plane default)
                         └─ revoke/expiry/tenant disabled → 401
       └─ X-Context-Team → platform_team + platform_member
                          └─ store t_<team>, scopes ∩ роль участника
       │ contextvar
       ▼
 require_token (read/write/admin) → endpoint → _conn() текущего тенанта
                                   │
             default: CONTEXTD_DB / public
             tenant:  TENANT_DIR/<slug>.db / schema tenant_<slug>
             profile: u_<profile>; team: t_<team> (отдельные store-тенанты)
```

`platform_tenant` и `platform_token` читаются всегда из default-хранилища.
Таблицы памяти/графа/LLM/кода у тенанта свои; переключение — `_conn()` по
`ContextVar`, без общего `WHERE tenant_id`. Фоновые воркеры очереди, LLM,
maintenance и graph backfill итерируют активные тенанты, устанавливая
контекст на шаг. Управление реестром и чужими токенами — только `is_root`;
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

## Сервисы вокруг (на этом сервере)

| Порт | Сервис | Роль в памяти |
|---|---|---|
| 8090 | contextd | сама память: запись, поиск, хук |
| 8091 | ctxagent | MCP-обёртка, синк источников, `/ask` с реранком |
| 8081 | llama-embed | `bge-m3-q8.gguf`, эмбеддинги 1024d |
| 8083 | llama-rerank | `bge-reranker-v2-m3`, включается по флагу |
| 8088 | ctxproxy | OpenAI-шлюз, вставляет память в чат-запрос (вне репо) |

## Почему именно так

| Решение | Причина |
|---|---|
| SQLite как автономный режим | один файл, бэкап копированием, нулевая настройка для малых баз и путь отката; на больших данных — PostgreSQL ниже |
| PostgreSQL + pgvector — рабочее хранилище, SQLite — fallback | на 128k фактов и 38k векторов нужен один сервер с HNSW/GIN и общей транзакцией; SQLite остаётся самодостаточным режимом и путём отката ([postgres.md](postgres.md)) |
| FTS5 + вектор, а не только вектор | запросы с кодами железа (`PF450`, `p104`) ловятся лексикой, а перефраз — вектором |
| sqlite-vec, не Qdrant | +1 демон и +1 сетевой хоп ради 9 тыс. векторов — плохая сделка |
| RRF, не сложение нормализованных скоров | bm25 и cosine несоизмеримы, ранги соизмеримы |
| Приоритет множителем 0.5–1.5 | `constraint` должен всплывать, но не отменять релевантность |
| Хук на сервере | клиент остаётся тонким: тюнинг выдачи не требует обновлять агента |
| MemFS в БД, а не в файлах | транзакция markdown + ревизия + факты + FTS/эмбеддинги; API один для агентов и тенантов, git-экспорт воспроизводим |
| Профиль/таймлайн без эмбеддингов | структурные данные читаются SQL; recall не смешивает их с фактами и не тратит бюджет на профиль |
