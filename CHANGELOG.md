# История изменений

Формат основан на [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/).
Проект следует семантическому версионированию, начиная с публичных релизов.

## [Unreleased] — Anamnesis, 2026-12-23

### Изменено

- Проект переименован в **Anamnesis**; GitHub-репозиторий —
  `formaria-project/Anamnesis`. Технические имена `contextd`/`CONTEXTD_*` сохранены для
  совместимости (см. `docs/NAMING.md`).
- Лицензия заменена на **GNU AGPL v3.0 или более позднюю версию**
  (`AGPL-3.0-or-later`). Полный текст — в `LICENSE`.
- README переписан под актуальную архитектуру: PostgreSQL + pgvector как
  production-путь и SQLite как автономный резервный режим.
- Заголовок OpenAPI/FastAPI — `Anamnesis`.

### Добавлено

- `examples/README.md` и `examples/abstract-dataset.json` — вымышленный проект
  Meridian и сценарии работы с долговременным контекстом.
- `examples/run_abstract_demo.py` — демонстрационный клиент на стандартной
  библиотеке Python; по умолчанию работает без записи, `--apply` требует
  явного запуска против тестового инстанса.
- `CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`, `docs/NAMING.md`.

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
