<p align="center">
  <a href="README.md">English</a> · <strong>Русский</strong>
</p>

<p align="center">
  <img src="assets/anamnesis-banner.png" alt="Anamnesis — мозаичный баннер проекта" width="100%">
</p>

# Anamnesis

**Долговременная память для LLM-агентов: находит нужное прошлое и укладывает его в бюджет текущего запроса.**

[![License: AGPL-3.0-or-later](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](requirements.txt)
[![Backends](https://img.shields.io/badge/storage-PostgreSQL%20%2B%20pgvector%20%7C%20SQLite-informational.svg)](docs/postgres.md)
[![CI](https://github.com/formaria-project/Anamnesis/actions/workflows/ci.yml/badge.svg)](https://github.com/formaria-project/Anamnesis/actions/workflows/ci.yml)
[![DonationAlerts](https://img.shields.io/badge/%D0%9F%D0%BE%D0%B4%D0%B4%D0%B5%D1%80%D0%B6%D0%B0%D1%82%D1%8C-DonationAlerts-FF5F5F.svg)](https://www.donationalerts.com/r/wixxct)

> Anamnesis — самохостируемый HTTP-сервис и набор клиентов для памяти AI-агентов.
> Проект раньше назывался `contextd`; технические имена `contextd`/`CONTEXTD_*` сохранены для совместимости
> (см. [docs/NAMING.md](docs/NAMING.md)).

## Содержание

- [Зачем это нужно](#зачем-это-нужно)
- [Возможности](#возможности)
- [Абстрактный пример](#абстрактный-пример)
- [Архитектура](#архитектура)
- [Быстрый старт](#быстрый-старт)
- [Конфигурация](#конфигурация)
- [Качество поиска](#качество-поиска)
- [Безопасность и эксплуатация](#безопасность-и-эксплуатация)
- [Документация](#документация)
- [Разработка и тесты](#разработка-и-тесты)
- [Поддержать проект](#поддержать-проект)
  - [Донат в криптовалюте](#донат-в-криптовалюте)
- [Лицензия](#лицензия)

## Зачем это нужно

Контекстное окно модели конечно, а полезная история работы — нет. В неё входят
принятые решения, ограничения, проверенные факты, настройки и следы прошлых сессий.
Хранить всё в системном промпте дорого, а простое `grep` по файлам не учитывает
смысл, приоритеты и устаревание.

Anamnesis принимает короткие атомарные записи, хранит их в БД и по запросу
возвращает **готовый блок контекста** в заданном бюджете токенов. Агент вызывает
`/remember` и `/recall` (или хук перед запросом к модели), а не собирает память
заново из длинного транскрипта.

Проект работает и как **личная память**, и как **небольшая командная база**:
один сервис, без внешнего SaaS. В одиночном режиме достаточно SQLite и одного
токена; в командном у каждого человека свой профиль и **личное физически
изолированное хранилище**, а общие решения и факты живут в **общих
пространствах команд** с ролями и ограничениями.

## Возможности

- **Гибридный поиск.** Лексический FTS-канал, редкие термы, векторная близость и
  сущности объединяются через RRF с настраиваемыми весами.
- **Бюджет и гигиена выдачи.** Ограничение токенов, дедупликация почти одинаковых
  записей, лимит на тему, приоритеты и опциональная свежесть.
- **Жизненный цикл записей.** Типы `fact`, `decision`, `constraint`, `settings`,
  `skill`, `chat`, `code`; закрепление, срок жизни, ревью, погашение новой версией.
- **История и провенанс.** Версии источника, откат, состояние на дату `as_of`,
  путь/строка/эпизод происхождения записи.
- **Граф знаний.** Типизированные узлы фактов и сущностей, направленные
  типизированные рёбра с уверенностью и провенансом, BFS-обход до 4 шагов,
  кратчайший путь, ручное и LLM-обогащение связей, опциональный графовый
  сигнал в `/recall`. Карточки конфликтов (`fact_conflict`) с открытым
  статусом и решением `keep_a`/`keep_b`/`both`/`dismiss`.
- **LLM-консолидация и Dream.** Необязательный OpenAI-совместимый провайдер,
  безопасные решения `ADD`/`UPDATE`/`DELETE`/`NOOP` только по проверенным
  кандидатам, очередь с retry/backoff и аудитом, фоновый синтез выводов с
  опорой на свидетельства. По умолчанию выключено; без настройки внешних
  запросов нет.
- **Профиль и таймлайн.** Слоты профиля `(topic, sub_topic)` с уверенностью,
  источником, версией и ссылкой на факт; датированные события с
  гранулярностью, интервалами, `dedupe_key` и связями с фактами. SQL без
  эмбеддингов, keyset-курсоры, не входят в recall/TTL. См.
  [docs/profile-timeline.md](docs/profile-timeline.md).
- **MemFS: markdown как источник истины.** Канонические markdown-документы
  (`profile.md`, `profile/**`, `topics/**`, `timeline/**`) хранятся в БД с
  ревизиями, diff, rollback, optimistic locking и поиском по блокам; факты —
  производный индекс с ownership-защитой. Детерминированный экспорт
  JSON/tar/tar.gz/zip и **git-bare-tar** (stdlib), атомарный импорт
  markdown/архивов, read-only проекции. MCP `memory_fs`, SDK и CLI
  `scripts/ctx_memfs.py`. См. [docs/memfs.md](docs/memfs.md).
- **Понимание кода.** Индексация исходников, AST-разбор Python и структурный
  разбор других языков, поиск символов с camelCase/snake_case-совместимостью,
  определения, ссылки, граф вызовов, анализ влияния и компактный контекст в
  бюджете токенов. Код хранится отдельно от фактов памяти.
- **Платформа и интеграции.** Мультитенантность с физической изоляцией
  хранилищ (файл SQLite / схема PostgreSQL на тенанта), хешированные токены
  `ana_`, роли `reader`/`editor`/`admin` и сужаемые скоупы, root-only
  управление тенантами, фоновые воркеры по всем активным тенантам.
- **Командная работа.** Профиль человека — личный store `u_<profile>` (его
  факты, слоты профиля, таймлайн, MemFS и код не видны коллегам). Команда —
  общий store `t_<team>` с участниками и ролями; заголовок
  `X-Context-Team: <team>` выбирает общий store на один запрос, без него
  токен работает с личным. Права — пересечение скоупов токена и роли
  участника; team-admin управляет участниками, root — реестром. См.
  [docs/teamwork.md](docs/teamwork.md).
- **Два хранилища.** Production-путь — **PostgreSQL 16 + pgvector**; SQLite
  (FTS5 + sqlite-vec) остаётся полноценным автономным одиночным режимом и
  путём отката; команды работают и на SQLite (отдельный файл на store).
- **Интеграции.** HTTP API, MCP-сервер, хук вставки памяти в промпт, CLI,
  очередь `/ingest` с фоновым расчётом эмбеддингов, индексаторы истории и
  SDK на Python/JavaScript без зависимостей (клиенты памяти, графа, кода,
  платформы и коннекторы `CodeRepoConnector`/`MemoryDirectoryConnector`).

## Абстрактный пример

Допустим, есть вымышленный сервис `project-meridian`, и агент уже знает правило
«номера заявок не переиспользуются». Это ограничение стоит закрепить, а не
повторять в каждом чате.

```bash
# Сохранить ограничение и решение
curl -s -X POST "$ANAMNESIS_URL/remember" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project-meridian/constraints","kind":"constraint",
       "text":"Номера заявок Meridian не переиспользуются после отмены.",
       "tags":"ids lifecycle"}'

curl -s -X POST "$ANAMNESIS_URL/remember" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project-meridian/queue","kind":"decision",
       "text":"Очередь заказов Meridian работает с доставкой at-least-once; отправитель обязан быть идемпотентным.",
       "tags":"queue reliability"}'
```

Новый агент перед проектированием спрашивает словами, а не помнит ID записей:

```bash
curl -s -G "$ANAMNESIS_URL/recall" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'q=что решили про очередь заказов и номера заявок' \
  --data-urlencode 'budget=500' --data-urlencode 'limit=5' \
  --data-urlencode 'track_hits=false'
```

В поле `context` вернётся компактный текст, пригодный для вставки в промпт:
решение про очередь и ограничение на номера заявок. Дальше агент отвечает с
учётом ограничения и доставки at-least-once. Это синтетический пример;
реальные записи здесь не используются.

Больше сценариев и машиночитаемый абстрактный набор — в
[examples/README.md](examples/README.md).

## Архитектура

```text
 Агент / IDE / CLI                                  Бюджет контекста
 ┌────────────────────┐    /remember, /recall      ┌──────────────────┐
 │ LLM-агент          │ ─────────────────────────► │ Anamnesis :8090 │
 │ хук, MCP, curl     │ ◄───────────────────────── │ FastAPI          │
 └────────────────────┘  context + items + метрики └────────┬─────────┘
                                                       │
                              ┌────────────────────────┴─────────────────────┐
                              ▼                                              ▼
                 PostgreSQL 16 + pgvector                         SQLite + FTS5 + sqlite-vec
                 (production, GIN/HNSW)                           (автономный режим / откат)
                              │
                 FTS (BM25-rerank) + редкие термы
                 + вектор + сущности → RRF → приоритет → дедуп → бюджет
```

Сервис хранит факты атомарно и возвращает не «сырые документы», а отсортированные
записи с оценкой, происхождением и итоговым `context`. Встраиваемый эмбеддер
OpenAI-совместимого `/v1/embeddings` необязателен: без него работает лексический
поиск; при наличии векторов канал подключается отдельно.

| Компонент | Назначение |
|---|---|
| `server/contextd.py` | HTTP API, запись, поиск, жизненный цикл, миграции схемы |
| `server/pg_store.py` | PostgreSQL/pgvector-хранилище и SQL-поиск |
| `server/code_understanding.py` | AST/структурный парсер кода: символы, токены, рёбра |
| `server/llm_consolidator.py` | OpenAI-совместимый клиент, промпты и строгий разбор JSON (без доступа к БД) |
| `server/contextd_mcp.py` | MCP-инструменты памяти для агента |
| `clients/contextd_hook.py` | Вставка блока памяти в ход агента через `/recall_hook` |
| `clients/ctx.sh`, `scripts/ctx.py` | CLI и история/диагностика |
| `ingest/` | Индексаторы сессий, скилов и истории DSH |
| `scripts/migrate_sqlite_to_pg.py` | Перенос SQLite-базы в PostgreSQL |
| `sdk/` | Python/JS SDK без зависимостей и коннекторы кодовых репозиториев/каталогов памяти |

## Быстрый старт

### Требования

- Python 3.12+ (боевой стенд проверен на Python 3.14; в CI проверяются 3.12 и 3.13).
- Для SQLite-режима: стандартный `sqlite3` с FTS5 и пакет `sqlite-vec`.
- Для PostgreSQL-режима: PostgreSQL 16 с расширением `pgvector`.
- Эмбеддер — опционально. По умолчанию зарезервированы `bge-m3`, размерность 1024.

### Локальный запуск на SQLite (одиночный режим)

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
mkdir -p data

export CONTEXTD_BACKEND=sqlite
export CONTEXTD_DB="$PWD/data/context.db"
export CONTEXTD_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
# export CONTEXTD_EMBED_URL=http://127.0.0.1:8081/v1/embeddings  # опционально

uvicorn --app-dir server contextd:app --host 127.0.0.1 --port 8090
```

Проверка в другом терминале (токен — тот же, что выставлен выше):

```bash
curl -s http://127.0.0.1:8090/health
curl -s -X POST http://127.0.0.1:8090/remember \
  -H "X-Context-Token: $CONTEXTD_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project-meridian/queue","kind":"decision","text":"Очередь Meridian: доставка at-least-once."}'
curl -s -G http://127.0.0.1:8090/recall \
  -H "X-Context-Token: $CONTEXTD_TOKEN" --data-urlencode 'q=доставка очереди Meridian'
```

Ответ `/recall` содержит `items` и собранный `context`, а также `tokens_est`,
`budget`, `dropped` и сведения о сработавших каналах.

### PostgreSQL + pgvector (рекомендуется для командного режима)

Боевой контур использует PostgreSQL. Кратко:

```bash
export CONTEXTD_BACKEND=postgres
export CONTEXTD_PG_DSN='postgresql://contextd:***@127.0.0.1:5433/contextd'
export CONTEXTD_TOKEN='…'
# остальные переменные — как для SQLite
```

Поднять `pgvector/pgvector:pg16`, перенести существующую SQLite-базу и переключить
службу: [docs/postgres.md](docs/postgres.md) и `deploy/postgres.compose.yml`.
Мигратор сохраняет id, все таблицы и пересобирает поисковые индексы.

Для системной службы есть примеры `deploy/contextd.service` и
`deploy/contextd.env.example`; пути и переменные можно адаптировать под свой сервер.

### Одиночный и командный режимы

**Одиночный режим** — это всё, что описано в разделе SQLite: один владелец,
один `CONTEXTD_TOKEN`, данные в `CONTEXTD_DB`. PostgreSQL и какие-либо
профили не нужны. **Командный режим** включается созданием команд и профилей
через API; он доступен и на PostgreSQL, и на SQLite, но для нескольких
активных людей рекомендуется PostgreSQL.

```bash
# root создаёт команду, профиль Alice и её токен
curl -s -X POST "$ANAMNESIS_URL/platform/teams" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"acme","name":"Acme"}'
curl -s -X POST "$ANAMNESIS_URL/platform/profiles" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"alice","name":"Alice","team":"acme","role":"editor"}'
curl -s -X POST "$ANAMNESIS_URL/platform/tokens" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"profile":"alice","name":"alice-laptop","role":"editor"}'

# ALICE_TOKEN: без заголовка — личный store u_alice,
# с X-Context-Team: acme — общий store команды t_acme
curl -s "$ANAMNESIS_URL/platform/whoami" \
  -H "X-Context-Token: $ALICE_TOKEN" -H 'X-Context-Team: acme'
```

Добавление коллег, роли, ограничения, SDK/MCP и бэкап — в
[docs/teamwork.md](docs/teamwork.md). В SDK команда задаётся параметром
`team`, в MCP/hook/CLI — переменной `CONTEXTD_TEAM`.

## Конфигурация

Основные переменные окружения (полный список — в `server/contextd.py` и
[docs/ops.md](docs/ops.md)):

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `CONTEXTD_BACKEND` | `sqlite` | `sqlite` или `postgres` |
| `CONTEXTD_DB` | `/srv/contextd/context.db` | файл SQLite-базы |
| `CONTEXTD_PG_DSN` | — | DSN PostgreSQL для режима `postgres` |
| `CONTEXTD_TOKEN` | — | токен `X-Context-Token` / `Authorization: Bearer`; на внешнем адресе пустой токен запрещён |
| `CONTEXTD_TENANT_DIR` | каталог рядом с `CONTEXTD_DB` | каталог SQLite-файлов именованных тенантов (`<slug>.db`) |
| `CONTEXTD_CODE_MAX_FILE_BYTES` | `262144` | максимальный размер одного файла при индексации кода |
| `CONTEXTD_CODE_MAX_FILES` | `2000` | максимум файлов в одном `/code/index` |
| `CONTEXTD_CODE_MAX_TOTAL_BYTES` | `16777216` | суммарный лимит байт файлов в одном запросе |
| `CONTEXTD_EMBED_URL` | — | URL OpenAI-совместимого `/v1/embeddings`; пусто — только лексика |
| `CONTEXTD_EMBED_MODEL`, `CONTEXTD_EMBED_DIM` | `bge-m3`, `1024` | модель и размерность векторов |
| `CONTEXTD_BUDGET` | `800` | бюджет токенов по умолчанию |
| `CONTEXTD_RRF_K` | `18` | константа RRF для всех каналов; было `60`, пересборка индекса не нужна. Меняет шкалу score и дефолтный `min_score` хука (`0.0405` при 18) |
| `CONTEXTD_PG_BM25_RERANK` | `1` | BM25-переранжирование FTS в PostgreSQL; `0` — выключить |
| `CONTEXTD_PG_BM25_BLEND` | `0.1` | доля старого IDF-скора в лексическом режиме (`vec_w=0`) |
| `CONTEXTD_GRAPH_W` | `0` | Вес графового канала в recall; `0` — канал выключен. Можно задать `graph_w` в запросе |
| `CONTEXTD_GRAPH_HOPS` | `2` | Глубина обхода графа для сигнала ранжирования, 1…4 |
| `CONTEXTD_GRAPH_AUTO_BACKFILL` | `1` | Фоновый backfill графа для старых фактов; `0` — только вручную |
| `CONTEXTD_LLM_URL`, `CONTEXTD_LLM_MODEL` | — | OpenAI-совместимый `/v1/chat/completions` и модель; без обоих LLM выключена |
| `CONTEXTD_LLM_API_KEY` | — | Необязательный Bearer-ключ провайдера (не логируется) |
| `CONTEXTD_LLM_AUTO` | `1` | Ставить новые факты в очередь консолидации при включённой LLM |
| `CONTEXTD_LLM_DREAM_EVERY` | `86400` | Интервал фонового Dream в секундах; `0` — только вручную |

Префикс `CONTEXTD_` — исторический; он оставлен для совместимости с уже
развёрнутыми клиентами и конфигами. Секреты храните в файле с правами `600/640`,
не в репозитории. Для внешнего доступа ставьте сервис за TLS-прокси.

## Качество поиска

На внутреннем контрольном снимке **128 330 фактов в SQLite / 128 350 в PostgreSQL**,
внутренний набор `gold-200` (220 вопросов с известной целевой записью), ограничение
выдачи 5 записей. Значения — `hits@5 / MRR`; это замер конкретной конфигурации,
а не универсальная гарантия.

| Режим | SQLite, `RRF_K=60` | SQLite, `RRF_K=18` | PostgreSQL, `RRF_K=60` до границ полей | PostgreSQL, схема 3, `RRF_K=18` |
|---|---:|---:|---:|---:|
| только FTS, budget 400 | 77/220, .198 | 77/220, .198 | 117/220, .412 | **117/220, .408** |
| полный гибрид, budget 800 | 116/220, .442 | **122/220, .440** | 114/220, .402 | **115/220, .409** |

Волна 12 добавила две вещи. `RRF_K` по умолчанию стал 18 (`CONTEXTD_RRF_K`,
было 60): на одном снимке это подняло hits@5 SQLite 116→122, а PostgreSQL —
112→115 (после исправления границ полей). В PostgreSQL поля `text/topic/tags`
теперь разделены в `fact_search.document` служебным sentinel-токеном
(`pg_search_schema=3`), поэтому фраза не может склеить конец одного поля с
началом другого — как и в SQLite FTS5. Само исправление стоит 2 гибридных
кейсов против прежнего замера (114→112 при `RRF_K=60`); `RRF_K=18` возвращает
3 (итого 115).

В PostgreSQL FTS-ранжировщик считает BM25 (k1=1.2, b=0.75) по позициям
`tsvector`, с фразовым tf и IDF по prefix-DF, детерминированным tie-break.
Единая SQL-нормализация запроса и документа (`lower` + `unaccent` + пунктуация),
`doc_len`/триггеры и динамический avgdl появились в волне 11. FTS+rare/entity
по волне 11 — 120/220, .434; после sentinel отдельно не перемерялся.
Остаточный разрыв честный: `unaccent` в PostgreSQL — надмножество SQLite
`unicode61`, а HNSW/top-60 и веса каналов не входят в строгий паритет.
Подробности, методика и границы —
[docs/postgres.md](docs/postgres.md), [docs/retrieval.md](docs/retrieval.md).

Наборы с реальными запросами намеренно не публикуются: в них могут быть данные
пользователей. Для своих замеров используйте собственный контрольный набор и
`track_hits=false`.

## Безопасность и эксплуатация

- Все эндпоинты, кроме `/health`, `/docs`/`/openapi.json`, требуют токен или
  платформенный `ana_`-токен. Без токена сервис не стартует на внешнем
  интерфейсе. Управление тенантами и чужими токенами — только для root.
- Мультитенантность — физическая изоляция хранилищ: отдельный SQLite-файл или
  схема PostgreSQL на тенанта; авторизация всегда идёт по control-plane
  таблицам default-хранилища. Legacy `CONTEXTD_TOKEN` остаётся root-токеном
  default. Подробности и границы — [docs/platform.md](docs/platform.md).
- Команды и профили добавляют физически отдельные store'ы `t_<team>` и
  `u_<profile>`; членство и роли — в control-plane. Личный store человека не
  виден коллегам, общий store команды доступен только её участникам согласно
  роли и скоупам токена. Паролей/SSO/UI и ACL на отдельный факт нет. См.
  [docs/teamwork.md](docs/teamwork.md).
- `/health` и `/doctor` помогают мониторингу и диагностике; `/stats` — счётчики.
- LLM-консолидация выключена без `CONTEXTD_LLM_URL` и `CONTEXTD_LLM_MODEL`.
  Ключ передаётся только провайдеру; `GET /llm/status` его не раскрывает.
  Модель не может физически удалить факт: `DELETE`/`UPDATE` — мягкое
  погашение только проверенных кандидатов, Dream не переписывает старые
  факты и требует минимум двух свидетельств на вывод.
- Резервные копии: `pg_dump` для PostgreSQL или согласованный снимок SQLite.
- Регулярные операции и обновления: [docs/ops.md](docs/ops.md),
  [docs/update.md](docs/update.md).
- Сообщения об уязвимостях и правила гигиены — [SECURITY.md](SECURITY.md).

## Документация

- [examples/README.md](examples/README.md) — абстрактные сценарии работы с контекстом.
- [docs/architecture.md](docs/architecture.md) — устройство и потоки данных.
- [docs/api.md](docs/api.md) — HTTP API и параметры (включая слои и историю).
- [docs/retrieval.md](docs/retrieval.md) — каналы поиска, RRF и веса.
- [docs/storage.md](docs/storage.md) — модель данных, TTL, ревью, версии.
- [docs/writing.md](docs/writing.md) — что писать, дедупликация, приоритеты и секреты.
- [docs/graph-llm.md](docs/graph-llm.md) — граф знаний, обход, конфликты,
  LLM-консолидация, Dream, safety-гарантии и новые API.
- [docs/code.md](docs/code.md) — понимание кода: парсеры, индексация, навигация,
  MCP-инструменты и ограничения.
- [docs/platform.md](docs/platform.md) — тенанты, токены, роли/скоупы и
  физическая изоляция SQLite/PostgreSQL.
- [docs/teamwork.md](docs/teamwork.md) — командный режим: профили людей,
  личные и общие store'ы, роли участников, `X-Context-Team`, SDK/MCP и границы.
- [docs/profile-timeline.md](docs/profile-timeline.md) — профиль (слоты) и
  таймлайн: контракт, гранулярности, курсоры, границы.
- [docs/memfs.md](docs/memfs.md) — MemFS: markdown-формат, ревизии, факты-индекс,
  импорт/экспорт, git-bare-tar, ownership и ограничения.
- [sdk/README.md](sdk/README.md) — Python/JavaScript SDK и коннекторы.
- [docs/ingestion.md](docs/ingestion.md) — очередь и индексаторы.
- [docs/postgres.md](docs/postgres.md) — PostgreSQL, pgvector, миграция и FTS-замеры.
- [docs/ops.md](docs/ops.md) — эксплуатация, бэкапы, диагностика.
- [docs/update.md](docs/update.md) — безопасное обновление PostgreSQL и SQLite.
- [docs/NAMING.md](docs/NAMING.md) — Anamnesis и совместимость имён `contextd`.
- [CONTRIBUTING.md](CONTRIBUTING.md) — правила участия и чек-лист проверок.
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) — правила общения.
- [CHANGELOG.md](CHANGELOG.md) — изменения и релизы.
- [README.md](README.md) — English version of this document.

## Разработка и тесты

```bash
pip install -r requirements.txt -r ingest/requirements.txt
pytest -q
node sdk/javascript/test.mjs
```

PostgreSQL-тесты делают `TRUNCATE`, поэтому фикстура отказывается запускаться,
если имя БД не содержит `test` (и особенно для `contextd`/`postgres`).

Интеграционные тесты PostgreSQL запускаются только при явной отдельной тестовой БД:

```bash
CONTEXTD_BACKEND=postgres \
CONTEXTD_TEST_PG_DSN='postgresql://contextd:***@127.0.0.1:5433/contextd_test' \
pytest -q tests/test_postgres_backend.py
```

Не запускайте мигратор и тесты на боевой базе. Правила участия — [CONTRIBUTING.md](CONTRIBUTING.md).
Наборы с реальными запросами не коммитятся в публичный репозиторий — используйте
синтетические данные или собственный контрольный набор.

## Поддержать проект

Anamnesis развивается как открытый самохостируемый проект. Если он вам полезен,
поддержать разработку можно через **DonationAlerts** (для России):

[![Поддержать проект — DonationAlerts](https://img.shields.io/badge/%D0%9F%D0%BE%D0%B4%D0%B4%D0%B5%D1%80%D0%B6%D0%B0%D1%82%D1%8C%20%D0%BF%D1%80%D0%BE%D0%B5%D0%BA%D1%82-DonationAlerts-FF5F5F?style=for-the-badge)](https://www.donationalerts.com/r/wixxct)

В репозитории также есть [`.github/FUNDING.yml`](.github/FUNDING.yml) — он включает
кнопку Sponsor на GitHub с той же ссылкой.

### Донат в криптовалюте

Также поддержать проект можно в криптовалюте:

| Сеть | Активы | Адрес |
|---|---|---|
| Bitcoin mainnet | BTC | `bc1qu56n5uy5zkp7vehn7jhfvx75krq8857352w6dz` |
| Ethereum mainnet | ETH, ERC-20 | `0x29db02501FbED2FBc424E4145aD7935b98DEEd02` |
| Tron mainnet | TRX, TRC-20 | `TCygtA2c4v1fVbGaesFPX3LrAtYmyzLPBh` |

Отправляйте только указанный актив в соответствующей сети: переводы в другой
сети или несовместимые токены могут быть потеряны. Перед отправкой проверьте
адрес. Спасибо за поддержку.

## Лицензия

Anamnesis — свободное программное обеспечение, распространяемое по
**GNU Affero General Public License v3.0 или любой более поздней версии
(AGPL-3.0-or-later)**. Текст лицензии — в [LICENSE](LICENSE).

Вы можете использовать, изучать, изменять и распространять проект на условиях
AGPL. Если вы предоставляете пользователям доступ к изменённой версии по сети,
AGPL требует предоставить им исходный код этой версии под той же лицензией.
Лицензия не даёт разрешения использовать название проекта или имена авторов
для продвижения производных без согласия правообладателей.

Copyright © 2026 EaSeInc и участники Anamnesis. Проект ранее публиковался как
`contextd`. Сторонние зависимости, шрифты и вендорные файлы сохраняют собственные
лицензии; они перечислены рядом с соответствующими файлами.
