# Понимание кода

Anamnesis умеет индексировать исходники и отвечать на структурные вопросы:
«где определён символ», «кто его вызывает», «что затронет изменение», «дай
компактный контекст по функции». Код живёт в отдельном пространстве имён
(`code_*`) и не смешивается с фактами памяти.

## Что индексируется

Индекс строится из push-пейлоада: клиент/коннектор присылает путь и текст
файлов, сервер сам разбирает их, раскладывает на символы и рёбра и хранит
исходный текст для snippet-выдачи. Файловая система сервера не читается.

| Таблица | Что хранит |
|---|---|
| `code_repo` | Репозиторий: уникальное имя, описание, даты |
| `code_file` | Путь, язык, sha256, размер, число строк, текст, ошибка разбора, время индексации |
| `code_symbol` | Символ: имя, qualified name, kind, строки, сигнатура, docstring, токены, `parent_id`, экспорт |
| `code_edge` | Связь: `imports`, `calls`, `inherits`, `implements`, `references`; источник/цель, строка, уверенность |

`code_symbol.parent_id` восстанавливает вложенность (методы класса, вложенные
функции). `code_edge.dst_symbol_id` заполняется резолвером по имени после
индексации: сначала ищется qualified name, затем имя/хвост `self.foo` внутри
репозитория с приоритетом того же файла. Поэтому вызовы через импорт
связываются с определением в другом файле. Неразрешённые вызовы остаются с
`dst_symbol_id=0` и не участвуют в callgraph/impact, но видны в окружении.

### Языки и парсер

Нет обязательных внешних зависимостей и компиляции грамматик:

- **Python** — настоящий AST через stdlib `ast`: классы, вложенность, функции,
  async-функции, методы, декораторы (в сигнатуре), docstring, импорты,
  наследование, константы, поля классов, вызовы `Name`/`Attribute`.
  Синтаксически битый файл не роняет индексацию: сохраняется `parse_error`,
  возвращаются частичные символы, если структурный fallback смог их найти.
- **JavaScript/TypeScript, Go, Rust, Java, C#, C/C++** — структурный сканер
  без зависимостей: классы/интерфейсы/структуры/трейты/функции/методы,
  импорты, наследование, вызовы и doc-комментарии. Это эвристика, а не полный
  semantic resolution; для Python качество выше.
- **Ruby, PHP, Swift, Kotlin, SQL, shell** — облегчённые построчные сканеры:
  находят базовые объявления (`class`/`def`, `class`/`function`, `class`/
  `func`, `class`/`fun`, `CREATE TABLE/VIEW/FUNCTION`, `name()`/`function
  name()`), но не строят полный граф вызовов; импорты/наследование есть лишь
  частично. SQL `TABLE`/`VIEW` возвращаются с kind `class` (иначе схема
  нормализует неизвестный kind в `symbol`), концы блоков и многострочные
  сигнатуры приблизительны. C++ out-of-line методы и поля классов не
  выделяются отдельными символами.
- **JSON/YAML/Markdown/text** — файл сохраняется и доступен в списке файлов
  outline, но ложных символов/рёбер не создаётся.

Идентификаторы и docstring переводятся в токены: разбиение по разделителям,
которые не являются буквами или цифрами (`-`, `_`, пробел), по границам
`camelCase` и аббревиатур
(`XMLHttpRequest -> xml http request`, `getHTTPResponse -> get http response`),
приведение к нижнему регистру. Буквы и цифры внутри alnum-серии не разделяются,
а дефис разделяет: `PSU-450 -> psu 450`. Поиск `getUser` находит `get_user` и
наоборот. Язык определяется по расширению (`CODE_EXTENSIONS`); неизвестное
расширение получает `text` без ложных символов.

### Безопасность индексации

- Пути нормализуются в POSIX; абсолютные пути, `..`, NUL и слишком длинные
  отклоняются (`errors`), а не обрезаются молча.
- Секретные и игнорируемые пути не индексируются сервером, даже если клиентский
  коннектор их пропустил: `.env`, `.env.*` (кроме ровно `.env.example`,
  `.env.sample`, `.env.template`; `.env.local.example` сервер считает
  секретом),
  `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `credentials.json`, `secrets.json`,
  `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`, `.ssh/*`, `.aws/credentials`,
  а также `.git/`, `node_modules/`, `vendor/`, `.venv/`, `build/`, `dist/`,
  `target/`, `__pycache__/` и т.п. Они попадают в `skipped` с причиной.
- Лимиты по умолчанию: `ANAMNESIS_CODE_MAX_FILE_BYTES=262144` (один файл),
  `ANAMNESIS_CODE_MAX_FILES=2000` (файлов за запрос),
  `ANAMNESIS_CODE_MAX_TOTAL_BYTES=16777216` (суммарно за запрос). Превышения —
  `413` или `skipped: too large`.
- Индекс хранит полный текст разрешённых файлов в `code_file.content`: без
  него нельзя вернуть snippet определения. Бэкапы БД теперь
  содержат и код; права на БД/бэкапы должны это учитывать.

## Индексация и обновление

`POST /code/index` принимает:

```json
{
  "repo": "demo",
  "files": [
    {"path": "app.py", "text": "class UserService:\n    def get_user(self):\n        return load_profile()\n"},
    {"path": "helpers.py", "text": "def load_profile():\n    return {'id': 1}\n"}
  ],
  "prune": false,
  "force": false
}
```

Ответ:

```json
{
  "ok": true, "repo": "demo",
  "indexed": 2, "unchanged": 0, "removed": 0,
  "symbols": 3, "edges": 2, "resolved_edges": 1,
  "skipped": [], "errors": [],
  "totals": {"files": 2, "symbols": 3, "edges": 2}
}
```

- `indexed`/`unchanged` считаются по файлам; одинаковый `content_hash` при
  `force=false` пропускает разбор. Изменённый файл заменяет свои символы,
  исходящие рёбра, а входящие рёбра других файлов перерезолвятся после
  обновления.
- `prune=true` удаляет из репозитория файлы, пути которых не встречались в
  текущем пейлоаде (включая пропущенные/битые), и их символы/рёбра. Для
  частичного обновления всегда передавайте полный список файлов или
  `prune=false`; иначе можно удалить нужное.
- `force=true` переиндексирует файл даже при совпавшем хеше.
- Имя репозитория: `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. Индекс привязан к
  текущему тенанту: у `acme` и `default` одинаковое имя `demo` — разные
  хранилища.
- `symbols`/`edges` в ответе — сколько добавлено в этом запросе; полные
  размеры — в `totals` и `GET /code/repos`/`/code/status`.

Для локального репозитория используйте готовый `CodeRepoConnector` из
[`sdk/`](../sdk/README.md): он сам применяет ignore/secret-правила, считает
байты и отправляет файлы. Коннектор не обходит симлинки и не читает бинарники.

## Навигация по API

Все эндпоинты требуют токен (скоуп `read` для GET, `write` для индексации и
удаления). Примеры:

```bash
# индексация
curl -s -X POST "$ANAMNESIS_URL/code/index" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"repo":"demo","files":[{"path":"app.py","text":"def f():\n    pass\n"}]}'

# список репозиториев и возможностей
curl -s "$ANAMNESIS_URL/code/repos" -H "X-Context-Token: $ANAMNESIS_TOKEN"
curl -s "$ANAMNESIS_URL/code/status" -H "X-Context-Token: $ANAMNESIS_TOKEN"

# структура файла / список файлов без path
curl -sG "$ANAMNESIS_URL/code/outline" -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'repo=demo' --data-urlencode 'path=app.py'

# поиск символа
curl -sG "$ANAMNESIS_URL/code/search" -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'repo=demo' --data-urlencode 'q=getUser' --data-urlencode 'limit=10'

# определение + код сниппета
curl -sG "$ANAMNESIS_URL/code/definition" -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'repo=demo' --data-urlencode 'name=UserService.get_user'

# кто вызывает / кого вызывает (до 4 шагов)
curl -sG "$ANAMNESIS_URL/code/callgraph" -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'repo=demo' --data-urlencode 'symbol=UserService.get_user' \
  --data-urlencode 'direction=callers' --data-urlencode 'depth=2'

# что затронет изменение (обратные calls/inherits/implements/references)
curl -sG "$ANAMNESIS_URL/code/impact" -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'repo=demo' --data-urlencode 'symbol=load_profile' \
  --data-urlencode 'depth=3'

# компактный контекст в бюджет токенов
curl -sG "$ANAMNESIS_URL/code/context" -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'repo=demo' --data-urlencode 'q=getUser' --data-urlencode 'budget=800'
```

| Эндпоинт | Параметры | Ответ |
|---|---|---|
| `POST /code/index` | JSON выше | `indexed/unchanged/removed/symbols/edges/resolved_edges/skipped/errors/totals` |
| `GET /code/repos` | — | `items[{name,description,files,symbols,edges,created_at,updated_at}]` |
| `GET /code/status` | — | Языки, лимиты, счётчики по языкам/видам, число репозиториев |
| `DELETE /code/repo` | `name` | Удаляет репозиторий и все его файлы/символы/рёбра; `removed_*` |
| `GET /code/outline` | `repo`, `path` (опц.) | С `path`: язык, ошибка разбора, символы с `parent_id`; без `path`: `files[]` |
| `GET /code/search` | `repo`, `q`, `kind` (опц.), `limit=20` | `items[]` с `score`, file/path/языком/строками; camel/snake-совместимость |
| `GET /code/definition` | `repo`, `name`, `path` (опц.), `limit=10` | `items[]` с `code` и `truncated`; точный `name`/`qualified_name`, fallback по хвосту/регистру |
| `GET /code/symbol` | `repo`, `id` | Один символ со сниппетом кода |
| `GET /code/references` | `repo`, `name` или `symbol_id`, `path` (опц.), `limit=50` | Цели `targets[]`, вхождения `items[{kind,line,path,from:{id,name,...}}]` |
| `GET /code/callgraph` | `repo`, `symbol` или `symbol_id`, `path`, `direction=callers|callees|both`, `depth=2` | `root`, `nodes[]` с `distance`, `edges[]` между узлами |
| `GET /code/impact` | `repo`, `symbol` или `symbol_id`, `path`, `depth=2`, `limit=100` | `root`, `affected[]` с `distance`, `via_kind`, `direct`, `via_symbol_id` |
| `GET /code/context` | `repo`, `q`, `budget=800` | `context` с fenced-сниппетами, `items[]`, `tokens_est`; обрезка по бюджету |

Ошибки: неизвестный репозиторий/файл/символ — `404`; некорректные
`direction`/пустые обязательные параметры — `400`/`422`; отсутствие скоупа —
`403`; неверный токен — `401`. `limit` поиска ограничен 100, `depth`
callgraph/impact — 4, `limit` impact — 500.

`code` не добавляется автоматически в `/recall`: у памяти и кода разные бюджеты
и назначение. Агент вызывает `code_search`/`code_context`, а затем при
необходимости сохраняет вывод в память как обычный факт.

## MCP

В `anamnesis_mcp.py` добавлены инструменты:

- `code_index` — отправить файлы в индекс (`repo`, `files[{path,text}]`, `prune`, `force`).
- `code_navigate` — единая навигация: `repos`, `status`, `search`, `outline`,
  `definition`, `symbol`, `references`, `callgraph`, `impact`, `context`.
- `platform_whoami` — показать тенанта/роль/скоупы текущего токена.

Инструменты не обходят авторизацию: MCP использует `ANAMNESIS_TOKEN` и обычный
HTTP API, поэтому для клиента тенанта задайте его токен.

## Ограничения и развитие

- Python-разбор полноценный; остальные языки — структурная эвристика без
  type inference: перегрузки, динамические вызовы, макросы и generics могут
  не резолвиться. Это ограничение текущей версии, а не ошибка данных.
- Нет вычисления типов, поиска реализаций интерфейсов по типам, git-истории
  и автоматической переиндексации по файловым событиям — индексацию запускает
  клиент/connector или CI.
- Векторного поиска по коду нет: поиск идёт по точным токенам/идентификаторам
  и квалифицированным именам, что для кода обычно точнее и дешевле.
- Следующий шаг — опциональный tree-sitter backend для большего покрытия
  языков и уточнения диапазонов; контракт `parse_file` уже это допускает.
