# История изменений

Формат основан на [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/).
Проект следует семантическому версионированию, начиная с публичных релизов.

## [Unreleased] — Anamnesis, 2026-12-25

### Публичный репозиторий, двуязычная документация и донаты

- **README на двух языках.** `README.md` — английская версия по умолчанию,
  `README.ru.md` — русская; вверху обеих есть переключатель языка. Содержание
  синхронизировано: возможности, быстрый старт, командный режим, конфигурация,
  качество, эксплуатация, документация, разработка, поддержка и лицензия.
- **Поддержка проекта.** Добавлены кнопки DonationAlerts и ссылка
  <https://www.donationalerts.com/r/wixxct> (для России), а также
  `.github/FUNDING.yml` для кнопки Sponsor на GitHub.
- **Крипто-донаты.** В разделах поддержки README (RU/EN) добавлены адреса
  Bitcoin (BTC), Ethereum (ETH, ERC-20) и Tron (TRX, TRC-20).
- **Чистка публичного дерева.** Внутренние планы, исследования, диаграммы,
  приватные benchmark-наборы, отчёты и локальные артефакты вынесены из
  публичной ветки. Пользовательская и эксплуатационная документация осталась;
  ссылки на удалённые материалы убраны из README, docs и комментариев.
- **Процедура обновления.** `docs/update.md` переписана под актуальный
  PostgreSQL-контур: дамп, проверка TOC, копирование всех `server/*.py`,
  рестарт через `kill MainPID`, проверки `/health`/`/platform/whoami` и откат.
- **Выкат.** 25.12.2026 актуальный `main` установлен на боевой
  PostgreSQL-контур (128 350 фактов); старый код и дамп сохранены для отката.

### Волна 13 — командный режим: профили и общие пространства

- **Профили людей и команды.** Control-plane таблицы `platform_profile`,
  `platform_team`, `platform_member` (SQLite `SCHEMA` и PostgreSQL
  `_PG_TABLES`/`_PG_INDEXES`, миграции аддитивны). Профиль `alice` получает
  личный физически изолированный store-тенант `u_alice`, команда `acme` —
  общий `t_acme`. Личные факты, профиль/таймлайн, MemFS и код не видны
  коллегам; общая база доступна участникам команды.
- **Выбор пространства.** Заголовок `X-Context-Team: <team>` (алиас
  `X-Anamnesis-Team`) переключает data-запрос на общий store команды; без
  заголовка токен профиля работает с личным store. Автослияния выдачи нет.
  `GET /platform/whoami` дополнен `profile`, `team`, `space`, `store`,
  `token_role`, `teams`; прежние поля и поведение сохранены.
- **Роли и ограничения.** Роль участника `reader`/`editor`/`admin`
  пересекается со скоупами личного токена; root legacy может открыть любую
  активную команду, обычный admin-токен — только будучи участником-админом.
  API: `POST/GET/PATCH /platform/teams`, `GET/POST /platform/profiles` +
  `PATCH /platform/profiles/{slug}`, `GET/POST/PATCH/DELETE
  /platform/teams/{team}/members...`; `POST /platform/tokens` принимает
  `profile`. Team-admin управляет участниками своей команды, реестр — только
  root.
- **Клиенты.** Python/JavaScript SDK получили параметр `team` и методы
  команд/профилей/участников; MCP, hook и CLI (`scripts/ctx.py`,
  `scripts/ctx_memfs.py`) читают `CONTEXTD_TEAM`. SDK и JS-тесты обновлены.
- **Одиночный режим сохранён.** SQLite остаётся полноценным автономным
  режимом без PostgreSQL/команд; старые тенанты и токены работают без
  миграции данных. Команды поддерживаются и на SQLite, но для нескольких
  активных людей рекомендуется PostgreSQL.
- **Тесты и документация.** `tests/test_teams.py` (изоляция store'ов,
  membership, пересечение прав, отключение, root-only управление) включён в
  SQLite- и PostgreSQL-job CI; новые тесты SDK. Добавлены
  [docs/teamwork.md](docs/teamwork.md), обновлены README, platform/api/ops и
  sdk/README. Границы: нет паролей/SSO/OAuth/UI, аудита входов, квот и ACL на
  отдельный факт внутри команды.

### Волна 12 — PostgreSQL: границы полей, RRF_K=18, CI

- **Поиск PostgreSQL: границы полей.** В `fact_search.document`
  нормализованные `text`, `topic`, `tags` разделены служебным токеном
  `contextdfieldboundary`: фраза больше не склеивает конец одного поля с
  началом другого (как и в SQLite FTS5). Sentinel не входит в `doc_len` и
  BM25-длину; `pg_search_schema=3`, старая схема пересобирается при старте.
- **`RRF_K` по умолчанию 18 вместо 60** (`CONTEXTD_RRF_K`). На gold-200 одно
  и то же изменение подняло hits@5 SQLite 116→122 и PostgreSQL 112→115
  (PostgreSQL уже с границами полей; чистый FTS — 117/220, .408).
  Абсолютные RRF-скоры выросли примерно втрое, поэтому стандартный
  `min_score` хука пересчитан с 0.015 на 0.0405 (тот же ~7-й ранг одного
  канала). Явный `min_score` в запросе главнее; старые клиентские конфиги
  стоит обновить.
- **CI:** добавлен отдельный job `postgres` (Python 3.12/3.13, сервис
  `pgvector/pgvector:pg16`) с тестами PostgreSQL-бэкенда, профиля/таймлайна
  и MemFS; SQLite-тесты остаются отдельными. Тесты границ полей и
  `doc_len` — в `tests/test_postgres_backend.py`.

### Изменено

- Проект переименован в **Anamnesis**; GitHub-репозиторий —
  `formaria-project/Anamnesis`. Технические имена `contextd`/`CONTEXTD_*` сохранены для
  совместимости (см. `docs/NAMING.md`).
- Лицензия заменена на **GNU AGPL v3.0 или более позднюю версию**
  (`AGPL-3.0-or-later`). Полный текст — в `LICENSE`.
- README переписан под актуальную архитектуру: PostgreSQL + pgvector как
  production-путь и SQLite как автономный резервный режим.
- Заголовок OpenAPI/FastAPI — `Anamnesis`.
- `/recall` дополнен полями `channels.graph` и `items[].graph_hops` (при
  выключенном канале — 0); `/conflicts` теперь отдаёт карточки `fact_conflict`
  с прежними `a`/`b`/`link_id` и новыми `id/status/source/resolution`.

### Добавлено

- `examples/README.md` и `examples/abstract-dataset.json` — вымышленный проект
  Meridian и сценарии работы с долговременным контекстом.
- `examples/run_abstract_demo.py` — демонстрационный клиент на стандартной
  библиотеке Python; по умолчанию работает без записи, `--apply` требует
  явного запуска против тестового инстанса.
- `CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`, `docs/NAMING.md`.
- **Граф знаний:** таблицы `graph_node`/`graph_edge` в SQLite и PostgreSQL,
  типизированные узлы фактов и сущностей, направленные рёбра с провенансом,
  автоматическое построение при записи, зеркалирование `fact_link`, ручной API
  (`/graph/node`, `/graph/edge`, `/graph/search`, `/graph/node/{id}`,
  `/graph/neighbors`, `/graph/path`, `/graph/facts`, `/graph/stats`,
  `/graph/backfill`), фоновый backfill старых фактов и связей.
- **Графовый сигнал recall:** необязательные `graph_w`/`graph_hops` и
  `channels.graph`/`items[].graph_hops`; по умолчанию `graph_w=0`, старая
  выдача не меняется.
- **Конфликты как объект:** `fact_conflict` со статусом/источником/решением,
  `GET /conflicts?status=…`, `POST /conflicts/{id}/resolve`
  (`keep_a`/`keep_b`/`both`/`dismiss`), мягкое погашение проигравшего и аудит;
  старые `contradicts` получают карточки при старте.
- **LLM-консолидация:** OpenAI-совместимый клиент `server/llm_consolidator.py`,
  строгий JSON-контракт, `ADD`/`UPDATE`/`DELETE`/`NOOP` только по проверенным
  кандидатам и порогу confidence, очередь `llm_job` с retry/backoff и аудитом,
  `/llm/status`, `/llm/jobs`, `/llm/consolidate`, `/llm/dream`. Без
  `CONTEXTD_LLM_URL` + `CONTEXTD_LLM_MODEL` выключено.
- **Dream:** фоновый проход по темам с ротацией, синтез выводов только при ≥2
  свидетельствах, `source='llm-dream'`, связи `derived_from`, предложения
  связей/открытых конфликтов; исходные факты не переписываются.
- MCP-инструмент `memory_graph` (поиск узлов, соседи, путь, факты, конфликты,
  статистика) и документация `docs/graph-llm.md`; обновлены README, API,
  архитектура, хранилище, поиск, эксплуатация, PostgreSQL.
- Тесты: `tests/test_graph.py`, `tests/test_llm_consolidation.py`,
  `tests/test_llm_client.py` и PostgreSQL-интеграционные тесты; на момент волн
  5–6 прошли 252 SQLite-теста (1 skipped), плюс 8 PostgreSQL-тестов.
- **Понимание кода:** `server/code_understanding.py` (Python AST + структурный
  zero-dependency разбор JS/TS, Go, Rust, Java, C/C++, C#, Kotlin, Ruby, PHP,
  Swift, SQL, shell, JSON/YAML/Markdown), таблицы `code_repo`/`code_file`/
  `code_symbol`/`code_edge` в SQLite и PostgreSQL, API `/code/index`,
  `/code/repos`, `/code/status`, `/code/outline`, `/code/search`,
  `/code/definition`, `/code/symbol`, `/code/references`, `/code/callgraph`,
  `/code/impact`, `/code/context`, `DELETE /code/repo`. Инкремент по sha256,
  `force`, `prune`, лимиты и фильтры секретных/игнорируемых путей; MCP
  `code_index`/`code_navigate`. Документация — `docs/code.md`.
- **Платформа:** мультитенантность с физической изоляцией (`TENANT_DIR/<slug>.db`
  в SQLite, схема `tenant_<slug>` в PostgreSQL), control-plane
  `platform_tenant`/`platform_token`, хешированные `ana_`-токены, роли
  `reader`/`editor`/`admin`, сужаемые скоупы, срок, отзыв, `last_used_at`;
  API `/platform/whoami`, `/platform/tenants`, `/platform/tokens`; root-only
  управление тенантами/чужими токенами; фоновые воркеры (queue, LLM,
  maintenance, graph backfill) по всем активным тенантам. Legacy
  `CONTEXTD_TOKEN` — root default, старые API совместимы. Документация —
  `docs/platform.md`.
- **SDK и коннекторы:** независимые от внешних библиотек Python/JavaScript
  клиенты `sdk/python/anamnesis.py` и `sdk/javascript/anamnesis.mjs` (память,
  граф, код, платформа), коннекторы `CodeRepoConnector` и
  `MemoryDirectoryConnector`, `sdk/README.md`, тесты Python и `node:test`.
  Новые env: `CONTEXTD_TENANT_DIR`, `CONTEXTD_CODE_MAX_FILE_BYTES`,
  `CONTEXTD_CODE_MAX_FILES`, `CONTEXTD_CODE_MAX_TOTAL_BYTES`. Обновлены
  README, `docs/api.md`, архитектура, хранилище, ops, PostgreSQL, SECURITY,
  CONTRIBUTING.
- **Тесты волн 7–8:** `tests/test_code_parser.py` (21), `tests/test_code_api.py`
  (4), `tests/test_platform.py` (6), `tests/test_sdk.py` и
  `tests/test_sdk_connectors.py` (95 passed, 1 skipped),
  `sdk/javascript/test.mjs` (44). Итоговый SQLite-прогон: **379 passed,
  2 skipped**; PostgreSQL-прогон на одноразовой БД (backend + platform API +
  code API): **20 passed**, включая проверку физической изоляции схемы
  тенанта. CI дополнен компиляцией новых модулей и JS-тестами.
- **Профиль и таймлайн (волна 9):** слоты `profile_slot(topic, sub_topic)`
  с `value/kind/confidence/source/source_fact_id/version`, события
  `timeline_event` с `occurred_at/occurred_end/granularity/title/detail`,
  связями `timeline_fact`, `dedupe_key`, casefold-поиском и keyset-курсорами;
  `/profile/*`, `/timeline/*`, MCP `memory_profile`/`memory_timeline`, SDK
  Python/JS. SQL без эмбеддингов, не входит в recall/TTL/консолидацию;
  ссылки на факты чистятся при `/forget`. Документация —
  `docs/profile-timeline.md`; тесты `tests/test_profile_timeline.py` (7).
- **MemFS полностью (волна 10):** `server/memfs.py` — строгий разбор/рендер
  markdown, percent-пути, лимиты, детерминированные tar/tar.gz/zip и
  `git-bare-tar` на stdlib; таблицы `memfs_doc/memfs_revision/memfs_block/
  memfs_commit` в SQLite и PostgreSQL; `/memfs/tree|file|history|diff|
  rollback|search|export|import`, optimistic locking (`base_rev`/`base_commit`),
  tombstone/rollback, импорт JSON/zip/tar с `dry_run`/`merge`/`replace`.
  Факты с `source='memfs'` — производный индекс: `memfs://path#block`,
  перенос `hits`/`revision_count`, сущности/граф/векторы; ownership-защита от
  `/forget`, `/pin`, `/verify`, `/expire`, `/dedupe`, `/source/*`. Read-only
  проекции `README/index/timeline/.anamnesis/inbox/sources/streams`. MCP
  `memory_fs`, SDK Python/JS, CLI `scripts/ctx_memfs.py`. Документация —
  `docs/memfs.md`; тесты `tests/test_memfs_format.py` (173),
  `tests/test_memfs.py` (6, SQLite и PostgreSQL).
- **Паритет поиска PostgreSQL (волна 11):** SQL-функция
  `contextd_search_normalize` (lower + `unaccent` + пунктуация), `fact_search.
  doc_len`, триггеры INSERT/UPDATE/DELETE, нормализация запроса через
  `pg_query_tokens`/`pg_tsquery` (фразы `<->`, `:*` только на последнем
  токене), динамический `avg(doc_len)` в BM25 rerank и blend старого
  IDF-скора. Тесты нормализации/пунктуации/диакритики и триггеров в
  `tests/test_postgres_backend.py`. На копии боевого дампа (128 350 фактов,
  38 886 векторов) миграция старой схемы прошла при старте; замер
  `gold-200`: чистый FTS 117/220, MRR .412 (было 72/.194), FTS+rare/entity
  120/220, .434 (было 98/.349), полный гибрид — 113/220, .391 (было
  111–112/.417: hits@5 выше, MRR ниже; SQLite 115/.442; остаточный разрыв
  гибрида и подбор `PG_BM25_HYBRID_BLEND` описаны в `docs/postgres.md`).
  Документация — `docs/postgres.md`, `docs/retrieval.md`, `docs/ops.md`.
- **MCP/SDK/CLI/CI:** `memory_profile`, `memory_timeline`, `memory_fs` в MCP;
  методы профиля/таймлайна/MemFS и бинарный export в Python/JS SDK; новые
  тесты `tests/test_mcp_new_tools.py` (3) и `tests/test_sdk.py`; JS-тесты
  `46/46`; CI и `scripts/check.cmd` компилируют `server/memfs.py` и
  `scripts/ctx_memfs.py`.
- **Тесты волн 9–11:** локальный полный SQLite-прогон — **570 passed,
  2 skipped** (из 572 собранных); PostgreSQL-прогон на одноразовой
  `contextd_test_wave9` (backend + profile/timeline + MemFS) — **23 passed**.
  Фикстура
  PostgreSQL отказывается работать с именем БД без `test`. Документы —
  `docs/profile-timeline.md`, `docs/memfs.md`; обновлены README, API,
  архитектура, хранилище, ops, platform, SECURITY.

### Исправлено

- **PostgreSQL FTS:** BM25-переранжирование лексических кандидатов с фразовым
  tf, prefix-IDF и детерминированным tie-break; смешивание с IDF-скором в
  режиме без вектора. На gold-200 (128 330 фактов) hits@5/MRR выросли:
  - чистый FTS, budget 400: 54/220, .148 → **72/220, .194**;
  - FTS + rare/entity, budget 800: 93/220, .311 → **98/220, .349**;
  - полный гибрид, budget 800: 108/220, .387 → **111–112/220, .417**.
  Подробности и методика — `docs/postgres.md`.

## Предыдущие изменения

История до переименования доступна в git-журнале проекта (`contextd`,
ветки `main`, `feat/integrity`, `feat/postgres-pgvector`). Ключевые вехи:
PostgreSQL + pgvector backend и мигратор SQLite → PostgreSQL, интеграционные
тесты, жизненный цикл записей, версии источников, история/откат и
консолидация памяти.
