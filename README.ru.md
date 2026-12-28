<p align="center">
  <a href="README.md">English</a> · <a href="README.ru.md"><strong>Русский</strong></a>
</p>

<p align="center">
  <img src="assets/anamnesis-banner.png" alt="Anamnesis" width="100%">
</p>

# Anamnesis

[![License: AGPL-3.0-or-later](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](requirements.txt)
[![CI](https://github.com/formaria-project/Anamnesis/actions/workflows/ci.yml/badge.svg)](https://github.com/formaria-project/Anamnesis/actions/workflows/ci.yml)

Anamnesis — самохостируемый сервис долговременной памяти для LLM-агентов. Он
хранит факты, решения, ограничения, профили, таймлайн и историю сессий, а затем
возвращает компактный блок контекста, который помещается в бюджет текущего
запроса. Сервис работает и как личная память, и как общая база небольшой
команды.

## Возможности

- **Гибридный поиск и контекст в бюджете.** Полнотекстовый поиск, векторное
  сходство, сущности и опциональный графовый сигнал объединяются через
  Reciprocal Rank Fusion. `/recall` ограничивает выдачу по темам, убирает
  почти-дубли и ранжирует оставшееся под текущий запрос, чтобы контекст
  поместился в бюджет.
- **Память, которая не устаревает молча.** У фактов, решений и ограничений есть
  типы, закрепление, TTL, сроки проверки, происхождение, версии, откат и замена
  новыми версиями. Типизированный граф знаний добавляет карточки конфликтов;
  профили и датированный таймлайн хранят людей и события.
- **MemFS и понимание кода.** Markdown-документы лежат в базе вместе с
  версиями, диффами, поиском, импортом/экспортом и производными фактами.
  Индекс кода даёт символы, ссылки, граф вызовов, анализ влияния и контекст
  кода в бюджете токенов.
- **Команды и хранилище.** Личные профили и общие пространства команд работают
  на одной модели памяти с ролями и областями действия; у каждого хранилища свой
  SQLite-файл или PostgreSQL-схема. PostgreSQL 16 + pgvector — production-бэкенд
  с отдельным тестовым контуром и job'ом `postgres` CI. Автономный SQLite
  остаётся режимом по умолчанию и путём отката.
- **Наполнение и клиенты.** Факты можно писать синхронно, отправлять пачками
  через очередь `/ingest` или загружать документы и код через коннекторы. HTTP
  API, stdio MCP-сервер, Python- и JavaScript-SDK, CLI и примеры закрывают
  интеграцию с агентами и приложениями; хук `pre_llm_call` подтягивает память в
  промпт.

## Быстрый старт

Нужен Python 3.12+.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
mkdir -p data

export CONTEXTD_BACKEND=sqlite
export CONTEXTD_DB="$PWD/data/context.db"
export CONTEXTD_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

uvicorn --app-dir server contextd:app --host 127.0.0.1 --port 8090
```

В другом терминале:

```bash
curl -s http://127.0.0.1:8090/health

curl -s -X POST http://127.0.0.1:8090/remember \
  -H "X-Context-Token: $CONTEXTD_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project/queue","kind":"decision","text":"Очередь заказов использует доставку at-least-once."}'

curl -s -G http://127.0.0.1:8090/recall \
  -H "X-Context-Token: $CONTEXTD_TOKEN" \
  --data-urlencode 'q=доставка очереди заказов' --data-urlencode 'budget=500'
```

`/recall` возвращает `items`, собранный `context` и метрики `tokens_est`,
`budget`, `dropped`. Интерактивная документация API доступна по адресу
`http://127.0.0.1:8090/docs`, пока сервис запущен.

### PostgreSQL

```bash
export CONTEXTD_BACKEND=postgres
export CONTEXTD_PG_DSN='postgresql://contextd:CHANGE_ME@127.0.0.1:5433/contextd'
export CONTEXTD_TOKEN='CHANGE_ME'
```

Пример PostgreSQL 16 + pgvector — в
[`deploy/postgres.compose.yml`](deploy/postgres.compose.yml). Чтобы перенести
существующую базу SQLite, сначала снимите согласованную копию, затем выполните:

```bash
CONTEXTD_PG_DSN="$CONTEXTD_PG_DSN" python scripts/migrate_sqlite_to_pg.py \
  --sqlite data/context.db
```

Примеры systemd — в [`deploy/contextd.service`](deploy/contextd.service) и
[`deploy/contextd.env.example`](deploy/contextd.env.example).

## Настройка

Основные переменные окружения:

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `CONTEXTD_BACKEND` | `sqlite` | Движок хранения: `sqlite` или `postgres` |
| `CONTEXTD_DB` | `/srv/contextd/context.db` | Путь к базе SQLite |
| `CONTEXTD_PG_DSN` | — | Строка подключения PostgreSQL |
| `CONTEXTD_TOKEN` | — | Токен `X-Context-Token` / `Authorization: Bearer` |
| `CONTEXTD_TENANT_DIR` | `<каталог CONTEXTD_DB>/tenants` | Каталог SQLite-файлов именованных тенантов |
| `CONTEXTD_EMBED_URL` | — | OpenAI-совместимый endpoint `/v1/embeddings` |
| `CONTEXTD_EMBED_MODEL`, `CONTEXTD_EMBED_DIM` | `bge-m3`, `1024` | Модель и размерность эмбеддингов |
| `CONTEXTD_BUDGET` | `800` | Бюджет токенов по умолчанию |
| `CONTEXTD_GRAPH_W` | `0` | Вес графового сигнала в recall; `0` выключает его |
| `CONTEXTD_LLM_URL`, `CONTEXTD_LLM_MODEL` | — | OpenAI-совместимый chat-endpoint и модель |
| `CONTEXTD_LLM_API_KEY` | — | Необязательный ключ провайдера |
| `CONTEXTD_CODE_MAX_FILE_BYTES` | `262144` | Лимит на один файл при индексации кода |

Полный список — в [`server/contextd.py`](server/contextd.py). Храните секреты в
env-файле вне репозитория и ограничьте права на него. Пустой `CONTEXTD_TOKEN`
отключает проверку токена; с ним сервис не стартует при не-loopback адресе в
`--host` и предназначен только для тестов или локального запуска. Для
удалённого доступа используйте TLS-reverse-proxy или приватную сеть.

## SDK

Python- и JavaScript-клиенты не имеют внешних зависимостей и используют только
HTTP API:

```python
import os
import sys

sys.path.insert(0, "sdk/python")

from anamnesis import AnamnesisClient

client = AnamnesisClient("http://127.0.0.1:8090", token=os.environ["CONTEXTD_TOKEN"])
client.remember("Очередь заказов использует доставку at-least-once.", topic="project/queue", kind="decision")
result = client.recall("доставка очереди заказов", budget=500)
print(result["context"])
```

Справочник API, коннекторы, командные пространства и операции платформы — в
[`sdk/README.md`](sdk/README.md). Запускаемые примеры — в
[`examples/README.md`](examples/README.md); небольшой синтетический замер
нейтрального запроса — в
[`examples/neutral-benchmark.md`](examples/neutral-benchmark.md).

## Наполнение и интеграция клиента

`/remember` и `/remember_bulk` сохраняют факты синхронно; `/ingest` принимает
пачки и отдаёт расчёт эмбеддингов фоновому воркеру; коннекторы документов и
кода отправляют файлы по HTTP. Агент может забирать память через хук
`pre_llm_call`
([`clients/contextd_hook.py`](clients/contextd_hook.py)) или stdio MCP-сервер
([`server/contextd_mcp.py`](server/contextd_mcp.py)). Формат запросов, примеры на
SDK и контракт интеграции — в [docs/ingestion.md](docs/ingestion.md).

## Структура проекта

| Путь | Содержимое |
|---|---|
| `server/` | HTTP API, MCP-сервер, PostgreSQL-хранилище, MemFS, граф и LLM-модули |
| `docs/` | Архитектура, API, поиск, хранилище и руководства по эксплуатации |
| `sdk/python/`, `sdk/javascript/` | Python- и JavaScript-клиенты без внешних зависимостей |
| `scripts/` | CLI-помощники и мигратор SQLite → PostgreSQL |
| `clients/` | Минимальный recall-хук и shell-клиент |
| `deploy/` | Примеры systemd, env-файла и PostgreSQL compose |
| `examples/` | Синтетические примеры работы с памятью |
| `tests/` | Тесты SQLite, SDK, API и интеграции с PostgreSQL |

## Документация

Начните с [архитектуры](docs/architecture.md) — компоненты и потоки данных,
[HTTP API](docs/api.md) — эндпоинты и формат ответов,
[поиска](docs/retrieval.md) — каналы и RRF, [хранилища](docs/storage.md) —
схема SQLite и миграции, а также
[PostgreSQL + pgvector](docs/postgres.md) — второй бэкенд, настройки поиска и
тенанты.

Остальные руководства: [граф и LLM-консолидация](docs/graph-llm.md),
[понимание кода](docs/code.md), [профиль и таймлайн](docs/profile-timeline.md),
[MemFS](docs/memfs.md), [команды](docs/teamwork.md) и
[платформа](docs/platform.md). В повседневной работе пригодятся
[как писать в память](docs/writing.md),
[наполнение и интеграция клиента](docs/ingestion.md),
[эксплуатация](docs/ops.md) и [обновление](docs/update.md).

Справочник SDK, примеры и правила проекта — в
[`sdk/README.md`](sdk/README.md), [`examples/README.md`](examples/README.md),
[`CONTRIBUTING.md`](CONTRIBUTING.md),
[`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md), [`SECURITY.md`](SECURITY.md),
[`CHANGELOG.md`](CHANGELOG.md) и [`RELEASE_NOTES.md`](RELEASE_NOTES.md);
запущенный сервис отдаёт OpenAPI по `/docs` и `/openapi.json`.

## Разработка

```bash
pip install -r requirements.txt
pytest -q
node sdk/javascript/test.mjs
```

`pytest -q` гоняет SQLite. Для `tests/test_postgres_backend.py` нужна отдельная
база, в имени которой есть `test`, и переменные `CONTEXTD_BACKEND=postgres` и
`CONTEXTD_TEST_PG_DSN`:

```bash
CONTEXTD_BACKEND=postgres \
CONTEXTD_TEST_PG_DSN='postgresql://contextd:***@127.0.0.1:5433/contextd_test' \
pytest -q tests/test_postgres_backend.py
```

Никогда не запускайте мигратор и тесты против рабочей базы.

## Лицензия

AGPL-3.0-or-later с дополнительными условиями §7 — см. [LICENSE](LICENSE).
