# История изменений

Формат основан на [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/).
Проект следует семантическому версионированию, начиная с публичных релизов.

## [Unreleased] — Anamnesis, 2026-12-25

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
  архитектура, хранилище, поиск, эксплуатация, PostgreSQL, roadmap/backlog.
- Тесты: `tests/test_graph.py`, `tests/test_llm_consolidation.py`,
  `tests/test_llm_client.py` и два PostgreSQL-интеграционных теста; всего
  252 SQLite-теста прошли (1 skipped), плюс 8 PostgreSQL-тестов на одноразовой
  базе.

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
