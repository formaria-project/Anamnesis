# Anamnesis SDK

Минималистичные клиенты HTTP API Anamnesis на Python и JavaScript и
коннекторы для индексации кода и документов. Без внешних зависимостей:
Python — только стандартная библиотека, JavaScript — встроенный `fetch`
(Node 18+). Версия SDK — `0.2.0` (`anamnesis.__version__` в Python и
`VERSION` в JavaScript).

## Состав

| Файл | Назначение |
|---|---|
| `sdk/python/anamnesis.py` | `AnamnesisClient`, `AnamnesisError` (Python 3.10+) |
| `sdk/python/anamnesis_connectors.py` | `CodeRepoConnector`, `MemoryDirectoryConnector`, `chunk_text` |
| `sdk/javascript/anamnesis.mjs` | `AnamnesisClient`, `AnamnesisError` (ESM, Node 18+ / `fetch`) |
| `sdk/javascript/connectors.mjs` | `CodeRepoConnector`, `MemoryDirectoryConnector`, `chunkText` (Node 18+) |
| `sdk/javascript/package.json` | пакет `@anamnesis/sdk`, `npm test` |
| `tests/test_sdk.py`, `tests/test_sdk_connectors.py` | офлайн-тесты Python (pytest, mock transport) |
| `sdk/javascript/test.mjs` | офлайн-тесты JavaScript (`node:assert`, mock fetch) |

Нужные эндпоинты должны быть развёрнуты на сервере: разделы «код» и
«платформа» появились в API позже остальных. На старом сервере такие
запросы вернут `404` → `AnamnesisError` со `status=404`.

Интерактивная документация сервера доступна по `/docs`, схема — по
`/openapi.json` (оба пути не требуют токена). Очередь `/ingest` в SDK не
обёрнута; для неё используйте HTTP API — см.
[docs/ingestion.md](../docs/ingestion.md).

## Подключение

### Python

Пакет не устанавливается через pip: добавьте каталог `sdk/python` в
`sys.path` или `PYTHONPATH` и импортируйте модули по именам.

```python
import os
import sys

sys.path.insert(0, "sdk/python")  # или: export PYTHONPATH="$PWD/sdk/python"

from anamnesis import AnamnesisClient, AnamnesisError
from anamnesis_connectors import CodeRepoConnector, MemoryDirectoryConnector

client = AnamnesisClient(
    os.environ.get("ANAMNESIS_URL", "http://127.0.0.1:8090"),
    token=os.environ["ANAMNESIS_TOKEN"],
    team=os.environ.get("ANAMNESIS_TEAM") or None,  # None — личный store профиля
    timeout=30,
)
```

`transport` в конструкторе необязателен. Это функция
`(method, url, headers, body_bytes_or_None, timeout) -> (status:int, headers:dict, body:bytes)`;
она удобна для тестов и нестандартных адаптеров. По умолчанию используется
`urllib.request`.

### JavaScript

```js
// из этого репозитория
import { AnamnesisClient, AnamnesisError } from "./sdk/javascript/anamnesis.mjs";
import { CodeRepoConnector, MemoryDirectoryConnector } from "./sdk/javascript/connectors.mjs";

// либо локальная установка пакета @anamnesis/sdk:
//   npm install ./sdk/javascript
//   import { AnamnesisClient } from "@anamnesis/sdk";
//   import { CodeRepoConnector } from "@anamnesis/sdk/connectors";

const client = new AnamnesisClient({
  baseUrl: process.env.ANAMNESIS_URL ?? "http://127.0.0.1:8090",
  token: process.env.ANAMNESIS_TOKEN,
  team: process.env.ANAMNESIS_TEAM ?? "",  // пусто — личный store профиля
  timeoutMs: 30000,
});
```

Конструктор также понимает позиционные формы
`new AnamnesisClient(baseUrl, token, { timeoutMs, fetchImpl })` и
`new AnamnesisClient({ baseUrl, token, timeoutMs, fetchImpl })`.
`fetchImpl` можно подменить (тесты, прокси, кастомный HTTP-клиент).

Если конструктору передан `team` (Python) / `team` в опциях (JavaScript),
клиент добавляет `X-Context-Team: <team>` ко всем запросам: data-запросы
работают с общим store команды, а без `team` — с личным store профиля.
Подробная модель командных пространств и ограничения —
[docs/teamwork.md](../docs/teamwork.md).
Модуль `anamnesis.mjs` не использует Node-API и пригоден для браузера при
включённом CORS на сервере; `connectors.mjs` работает только в Node.

## Быстрый старт

### Python

```python
from anamnesis import AnamnesisClient, AnamnesisError

client = AnamnesisClient("http://127.0.0.1:8090", token=os.environ["ANAMNESIS_TOKEN"])

print(client.health())                       # GET /health (сервер отдаёт и без токена)

client.remember(
    "PSU450 тянет одну карту ~180 Вт",
    topic="infra/power",
    kind="constraint",
    tags="power gpu",
)

found = client.recall("карта", limit=5, budget=800)
print(found["context"])
print(client.context(budget=800))            # только строка контекста
print(client.context_response(800))          # весь ответ /context

try:
    client.remember("")                      # сервер ответит 422
except AnamnesisError as exc:
    print(exc.status, exc.message, exc.payload)
```

### JavaScript

```js
import { AnamnesisClient, AnamnesisError } from "./sdk/javascript/anamnesis.mjs";

const client = new AnamnesisClient({ baseUrl: "http://127.0.0.1:8090", token: process.env.ANAMNESIS_TOKEN });

console.log(await client.health());
await client.remember("PSU450 тянет одну карту ~180 Вт", {
  topic: "infra/power", kind: "constraint", tags: "power gpu",
});
const found = await client.recall("карта", { limit: 5, budget: 800 });
console.log(found.context);
console.log(await client.context(800));      // строка
console.log(await client.contextResponse(800)); // весь ответ

try {
  await client.remember("");
} catch (error) {
  if (error instanceof AnamnesisError) console.log(error.status, error.detail, error.payload);
}
```

В JS основные имена методов — `camelCase`. Для совместимости с Python у
всех методов есть `snake_case`-алиасы: `remember_bulk`, `graph_search`,
`code_index`, `code_callgraph`, `create_token` и т. д. Там, где в Python
несколько необязательных аргументов, JS принимает как позиционные
аргументы в том же порядке, так и объект опций (например,
`graphNeighbors(id, { hops: 2, directed: true })`,
`codeCallgraph(repo, symbol, { direction: "out", depth: 3 })`).

## Методы

Аутентификация: при непустом токене клиент отправляет и `X-Context-Token`,
и `Authorization: Bearer`; сервер принимает любой из этих заголовков.
`Content-Type: application/json` ставится только у запросов с телом.
`base_url` хранится без завершающего `/`. Параметры запроса с `None`/`null`
не отправляются; булевы значения кодируются как `true`/`false`.

| Python | JavaScript | HTTP |
|---|---|---|
| `health()` | `health()` | `GET /health` |
| `remember(text, topic="general", kind="fact", tags="", source="sdk", pinned=False, agent_id=None, metadata=None, **extra)` | `remember(text, { topic, kind, tags, source, pinned, agent_id, metadata, ...extra })` | `POST /remember` |
| `remember_bulk(items)` | `rememberBulk(items)` / `remember_bulk(items)` | `POST /remember_bulk` |
| `recall(query="", **params)` | `recall(query = "", params = {})` | `GET /recall` |
| `feedback(fact_id=None, verdict="useful", **extra)` (или `feedback(id=7, verdict="wrong")`) | `feedback(id, verdict = "useful")` / `feedback({ id, verdict })` | `POST /feedback` |
| `memories(limit=20, cursor=None, **filters)` | `memories(options = {})` | `GET /memories` |
| `fact_history(fact_id, context_lines=2)` | `factHistory(factId, contextLines = 2)` / `fact_history(...)` | `GET /fact/{id}/history` |
| `context(budget=800)` → `str` | `context(budget = 800)` → `string` | `GET /context` |
| `context_response(budget=800)` | `contextResponse(budget = 800)` | `GET /context` (весь JSON) |
| `forget(id=None, topic=None, agent_id=None, episode_id=None, dry_run=None)` | `forget(id, topic)` / `forget({ id, topic, agent_id, episode_id, dry_run })` | `DELETE /forget` |
| `expire(kinds="reasoning,tool,code", days=7, limit=50000, dry_run=True, agent_id=None, episode_id=None)` | `expire(options = {})` (`kinds`, `days`, `limit`, `dry_run`, `agent_id`, `episode_id`) | `POST /expire` |
| `stats()` | `stats()` | `GET /stats` |
| `graph_search(query, limit=20, kind=None)` | `graphSearch(query, limit = 20, kind = null)` | `GET /graph/search` |
| `graph_node(node_id)` | `graphNode(nodeId)` | `GET /graph/node/{id}` |
| `graph_neighbors(node_id, hops=1, limit=50, directed=False, relation=None)` | `graphNeighbors(nodeId, hops = 1, limit = 50, directed = false, relation = null)` | `GET /graph/neighbors` |
| `graph_path(src, dst, max_hops=4, directed=False, relation=None)` | `graphPath(src, dst, maxHops = 4, directed = false, relation = null)` | `GET /graph/path` |
| `graph_facts(node_id, limit=50, include_invalid=None)` | `graphFacts(nodeId, limit = 50, includeInvalid = null)` | `GET /graph/facts` |
| `graph_stats()` | `graphStats()` | `GET /graph/stats` |
| `conflicts(status="open", limit=20)` | `conflicts(status = "open", limit = 20)` | `GET /conflicts` |
| `code_index(repo, files, prune=False, force=False)` | `codeIndex(repo, files, prune = false, force = false)` | `POST /code/index` |
| `code_repos()` | `codeRepos()` | `GET /code/repos` |
| `code_status()` | `codeStatus()` | `GET /code/status` |
| `code_outline(repo, path=None)` | `codeOutline(repo, path = null)` | `GET /code/outline` |
| `code_search(repo, query, kind=None, limit=20)` | `codeSearch(repo, query, kind = null, limit = 20)` | `GET /code/search` |
| `code_definition(repo, name, path=None, limit=10)` | `codeDefinition(repo, name, path = null, limit = 10)` | `GET /code/definition` |
| `code_references(repo, name=None, symbol_id=None, path=None, limit=50)` | `codeReferences(repo, name, symbolId, path, limit = 50)` или `codeReferences(repo, { name, symbolId, path, limit })` | `GET /code/references` |
| `code_callgraph(repo, symbol, path=None, direction="both", depth=2)` | `codeCallgraph(repo, symbol, path = null, direction = "both", depth = 2)` | `GET /code/callgraph` |
| `code_impact(repo, symbol, path=None, depth=2, limit=100)` | `codeImpact(repo, symbol, path = null, depth = 2, limit = 100)` | `GET /code/impact` |
| `code_context(repo, query, budget=800)` | `codeContext(repo, query, budget = 800)` | `GET /code/context` |
| `code_delete_repo(name)` | `codeDeleteRepo(name)` | `DELETE /code/repo` |
| `whoami()` | `whoami()` | `GET /platform/whoami` |
| `list_tenants()` | `listTenants()` | `GET /platform/tenants` |
| `create_tenant(slug, name="")` | `createTenant(slug, name = "")` | `POST /platform/tenants` |
| `update_tenant(slug, **fields)` | `updateTenant(slug, fields)` | `PATCH /platform/tenants/{slug}` |
| `create_token(tenant=None, name="", role="editor", scopes=None, expires_at=None, profile=None)` | `createToken({ tenant, profile, name, role = "editor", scopes, expiresAt })` | `POST /platform/tokens` |
| `list_tokens(tenant=None, include_revoked=False)` | `listTokens(tenant, includeRevoked = false)` / `listTokens({ tenant, includeRevoked })` | `GET /platform/tokens` |
| `revoke_token(token_id)` | `revokeToken(tokenId)` | `DELETE /platform/tokens/{id}` |
| `list_teams()` | `listTeams()` | `GET /platform/teams` |
| `create_team(slug, name="")` | `createTeam(slug, name = "")` | `POST /platform/teams` |
| `get_team(slug)` | `getTeam(slug)` | `GET /platform/teams/{slug}` |
| `update_team(slug, **fields)` | `updateTeam(slug, fields)` | `PATCH /platform/teams/{slug}` |
| `list_profiles()` | `listProfiles()` | `GET /platform/profiles` |
| `create_profile(slug, name="", team=None, role="editor")` | `createProfile(slug, name = "", team = null, role = "editor")` | `POST /platform/profiles` |
| `update_profile(slug, **fields)` | `updateProfile(slug, fields)` | `PATCH /platform/profiles/{slug}` |
| `list_team_members(team)` | `listTeamMembers(team)` | `GET /platform/teams/{team}/members` |
| `add_team_member(team, profile, role="reader")` | `addTeamMember(team, profile, role = "reader")` | `POST /platform/teams/{team}/members` |
| `update_team_member(team, profile, role)` | `updateTeamMember(team, profile, role)` | `PATCH /platform/teams/{team}/members/{profile}` |
| `remove_team_member(team, profile)` | `removeTeamMember(team, profile)` | `DELETE /platform/teams/{team}/members/{profile}` |
| `get_extraction_policy()` | `getExtractionPolicy()` / `get_extraction_policy()` | `GET /policy/extraction` |
| `get_platform_policy(scope="", id="")` | `getPlatformPolicy(scopeOrOptions, id)` / `get_platform_policy(...)` | `GET /platform/policy` |
| `list_platform_policy_versions(scope="", id="", limit=50)` | `listPlatformPolicyVersions(options = {})` / `list_platform_policy_versions(...)` | `GET /platform/policy/versions` |
| `put_platform_policy(policy, scope="", id="", expected_version=None)` | `putPlatformPolicy(policy, { scope, id, expectedVersion })` / `put_platform_policy(...)` | `PUT /platform/policy` |
| `profile_slot_get(topic, sub_topic)` | `profileSlotGet(topic, subTopic)` | `GET /profile/slot` |
| `profile_slot_set(topic, sub_topic, value, kind=None, confidence=None, source=None, source_fact_id=None)` | `profileSlotSet(topic, subTopic, value, { kind, confidence, source, sourceFactId })` | `POST /profile/slot` |
| `profile_slot_delete(topic, sub_topic)` | `profileSlotDelete(topic, subTopic)` | `DELETE /profile/slot` |
| `profile_list(topic=None, topic_prefix=None, kind=None, limit=200, cursor=None, order="asc")` / `profile_get` (алиас) | `profileList(options = {})` / `profileGet(options = {})` | `GET /profile` |
| `profile_clear(topic=None, all=False)` | `profileClear(topic = "", all = false)` | `DELETE /profile` |
| `timeline_add(occurred_at, title, detail="", **extra)` | `timelineAdd(event = {})` (camelCase или snake_case поля) | `POST /timeline` |
| `timeline_list(from_=None, to=None, **params)` | `timelineList(options = {})` (в т.ч. `from`/`from_`) | `GET /timeline` |
| `timeline_get(id)` | `timelineGet(id)` | `GET /timeline/event` |
| `timeline_update(id, **fields)` | `timelineUpdate(id, fields = {})` | `PATCH /timeline/event` |
| `timeline_delete(id)` | `timelineDelete(id)` | `DELETE /timeline/event` |
| `memfs_tree(prefix="", include="docs,service", limit=500, offset=0)` | `memfsTree(options = {})` | `GET /memfs/tree` |
| `memfs_read(path, rev=None)` | `memfsRead(path, rev = null)` | `GET /memfs/file` |
| `memfs_write(path, content, base_rev=None, force=False, message=None)` | `memfsWrite(path, content, { baseRev, force = false, message })` | `PUT /memfs/file` |
| `memfs_delete(path, base_rev=None, force=False, message=None)` | `memfsDelete(path, options = {})` | `DELETE /memfs/file` |
| `memfs_history(path, limit=50, offset=0)` | `memfsHistory(path, options = {})` | `GET /memfs/history` |
| `memfs_diff(path, from_rev=0, to_rev=0, context_lines=3)` | `memfsDiff(path, options = {})` | `GET /memfs/diff` |
| `memfs_rollback(path, to_rev, base_rev=None, force=False, message=None)` | `memfsRollback(path, toRev, { baseRev, force = false, message })` | `POST /memfs/rollback` |
| `memfs_search(q, path="", limit=20)` | `memfsSearch(q, options = {})` | `GET /memfs/search` |
| `memfs_export(format="json", scope="docs")` | `memfsExport(format = "json", scope = "docs")` | `GET /memfs/export` |
| `memfs_import(files, mode="merge", base_commit=None, force=False, dry_run=False, message=None)` | `memfsImport(files, options = {})` или `memfsImport({ files, ... })` | `POST /memfs/import` |

Методы этапа 4 (`work_*` / `work*`) собраны в подразделе «Задачи и сессии
(этап 4)» ниже; они требуют сервер этапа 4.

`remember(..., **extra)` / `remember(text, { ...extra })` пробрасывают
дополнительные поля `RememberIn`: `priority`, `ttl_days`, `expires_at`,
`source_path`, `source_line`, `episode_id`, `occurred_at` и др. (значения
`None`/`null` опускаются). `remember_bulk` принимает готовый список словарей и
не дополняет их значениями по умолчанию — это делает сервер.

Через те же `**extra`/`...extra` (и в словарях `remember_bulk`/`rememberBulk`)
передаются поля этапа 7: `category`, `policy_version`, `policy_ref`. Сервер
проверяет формат категории и пару провенанса, но политику к ручной записи не
применяет. Методы политик работают через admin-токен области (кроме
`get_extraction_policy`, которому достаточно read); JS-формы
`getPlatformPolicy({ scope, id })`, `putPlatformPolicy(policy, { scope, id,
expectedVersion })` и snake_case-алиасы возвращают JSON API как есть. Формат
документа и права — в [docs/policies.md](../docs/policies.md).

`recall(..., **params)` / `recall(query, { ...params })` передают параметры
`/recall` как есть, включая временную основу `time_basis`, опорную дату
`reference_date` и фильтр `occurred_from`/`occurred_to` (см.
[docs/api.md](../docs/api.md)). Туда же входят `agent_id`, `episode_id`,
`kind`, `tags`, `source`, `created_from/to` и `metadata`.
`remember(..., agent_id=..., metadata=...)` в Python и `agent_id`/`metadata` в
объекте JS задают область и плоскую разметку записи; `agent_id` и `metadata`
не переопределяют уже известные значения при повторе и не меняют
дедупликацию.

Новых методов для затухания по обращениям (этап 6) в SDK нет. `recall`
возвращает ответ сервера как есть: у элементов появились `score_no_decay`,
`decay_multiplier`, `use_count` и `last_used_at`, а в ответе есть блок `decay`
(см. [docs/api.md](../docs/api.md#get-recall)); `memories` отдаёт `use_count` и
`last_used_at`. Флаг `ANAMNESIS_DECAY` действует на сервере и по умолчанию
выключен. `track_hits` по умолчанию **`false`**: обычный `recall` больше не
меняет `hits`/usage. Передайте `track_hits=True` (JS: `track_hits: true`) там,
где нужна статистика обращений.

Для качества поиска (P1) `recall` принимает `min_score=0…1` (отсечка по
`score_no_decay`; `ent: 1` не отсекается) и возвращает поля `min_score`,
`vector_reason`/`vector_error`/`vector_used`, `feedback_multiplier`,
`useful_count`, `wrong_count` и блок `feedback`. Явная оценка полезности:

```python
client.feedback(7, "useful")      # или client.feedback(id=7, verdict="wrong")
found = client.recall("доставка заказов", min_score=0.02, track_hits=True)
```

```js
await client.feedback(7, "useful");          // или feedback({ id: 7, verdict: "wrong" })
const found = await client.recall("order delivery", {
  min_score: 0.02, track_hits: true,
});
```

`feedback` возвращает `{ok, id, verdict, useful_count, wrong_count,
feedback_multiplier}`; `useful`/`wrong` — единственные допустимые значения
`verdict`, неизвестный id даёт `404`, другой verdict — `422`. Оценки не
меняют `hits`, `use_count` и `last_used_at`; сервер применяет множитель
`0.5…1.5` при ранжировании. Подробности — в
[docs/api.md](../docs/api.md#post-feedback) и
[docs/retrieval.md](../docs/retrieval.md#явная-полезность-post-feedback).

`metadata` в Python-`remember` должен быть `Mapping` (иначе `TypeError`), а
`recall`/`memories` раскладывают mapping в `metadata.<key>=...` с JSON-типами:
`metadata={"env": "prod", "n": 5, "flag": True}` даёт
`metadata.env=%22prod%22&metadata.n=5&metadata.flag=true`. В JS
`encodeQuery` делает то же для plain object в `recall`/`memories`; массивы
передаются повторением ключа (`tags: ["a", "b"]`), вложенные object внутри
object и неконечные `number` (`NaN`/`Infinity`) дают `TypeError`, `null`
кодируется как `null`.
Сервер сравнивает metadata по типу: строка `"true"` не равна boolean `true`,
а `5` и `5.0` — одно число.

`memories` — read-only инспектор (`GET /memories`): возвращает
`{ok, count, items, next_cursor}` с полным сохранённым текстом. Передайте
`cursor=page["next_cursor"]` (JS: `cursor: page.next_cursor`) для следующей
страницы; пустой `next_cursor` — конец списка, невалидный курсор — `400`, а
роль `reader` достаточна. Это не замена `recall`: здесь нет скоринга, бюджета,
слоёв и `context`.

`forget()` без аргументов не валидируется на клиенте — сервер вернёт `400`.
Хотя бы один из `id`/`topic`/`agent_id`/`episode_id` обязателен; `dry_run=true`
возвращает `would_delete`, `count`, первые 100 `ids` и `truncated`. Нужно
право `write`. `expire()` по умолчанию делает сухой прогон (`dry_run=True`) и
тоже требует `write`; `agent_id`/`episode_id` в обоих методах только сужают
выборку внутри store.

```python
client.remember(
    "Доставка заказов работает at-least-once.",
    agent_id="planner",
    metadata={"env": "prod", "n": 5},
)
hits = client.recall("доставка заказов", agent_id="planner",
                     metadata={"env": "prod"})
page = client.memories(limit=50, agent_id="planner")
if page["next_cursor"]:
    page = client.memories(limit=50, cursor=page["next_cursor"],
                           agent_id="planner")
preview = client.forget(agent_id="planner", dry_run=True)
plan = client.expire(agent_id="planner", dry_run=True)
```

```js
await client.remember("Order delivery is at-least-once.", {
  agent_id: "planner",
  metadata: { env: "prod", n: 5 },
});
const hits = await client.recall("order delivery", {
  agent_id: "planner",
  metadata: { env: "prod" },
});
let page = await client.memories({ limit: 50, agent_id: "planner" });
if (page.next_cursor) {
  page = await client.memories({
    limit: 50, cursor: page.next_cursor, agent_id: "planner",
  });
}
const preview = await client.forget({ agent_id: "planner", dry_run: true });
const plan = await client.expire({ agent_id: "planner", dry_run: true });
```

### Задачи и сессии (этап 4)

Полный контракт, статусы, коды ошибок и точные ответы — в
[docs/work.md](../docs/work.md). Методы — тонкие обёртки над `/work/*`: тот же
токен, тот же `team`/`X-Context-Team` и та же изоляция store; данные хранятся
в текущем store профиля/команды, `reader` читает, `editor` пишет, владелец
записи или `admin` архивирует задачи и меняет статус проекта, `force` в
claim/release — только `admin`. Сервер должен быть этапа 4: на старом сервере
вызовы вернут `404`/ошибку `AnamnesisError`.

| Python | JavaScript | HTTP |
|---|---|---|
| `work_stats()` | `workStats()` | `GET /work/stats` |
| `work_projects(status="", include_archived=False, limit=50, offset=0)` | `workProjects(options = {})` | `GET /work/projects` |
| `work_project_create(key, name="", description="")` | `workProjectCreate(key, name = "", description = "")` | `POST /work/projects` |
| `work_project(key)` | `workProject(key)` | `GET /work/projects/{key}` |
| `work_project_update(key, **fields)` | `workProjectUpdate(key, fields)` | `PATCH /work/projects/{key}` |
| `work_project_archive(key)` | `workProjectArchive(key)` | `DELETE /work/projects/{key}` |
| `work_project_events(key, kind="", actor_id="", limit=100, before_id=None, order="desc")` | `workProjectEvents(key, options = {})` | `GET /work/projects/{key}/events` |
| `work_ready(project="", kind="", assignee_agent="", agent_id="", owner_profile_slug="", episode_id="", parent_id=None, limit=50, offset=0)` | `workReady(options = {})` | `GET /work/ready` |
| `work_tasks(project="", status="", kind="", ready=None, blocked=None, assignee_agent="", agent_id="", owner_profile_slug="", episode_id="", parent_id=None, project_id=None, include_archived=False, limit=50, offset=0, order="id")` | `workTasks(options = {})` | `GET /work/tasks` |
| `work_task_create(title, project="", *, project_id=None, **fields)` | `workTaskCreate({ title, ... })` | `POST /work/tasks` |
| `work_task(task_id)` | `workTask(taskId)` | `GET /work/tasks/{id}` |
| `work_task_update(task_id, **fields)` | `workTaskUpdate(taskId, fields)` | `PATCH /work/tasks/{id}` |
| `work_task_archive(task_id, version=None)` | `workTaskArchive(taskId, version = null)` | `DELETE /work/tasks/{id}?version=` |
| `work_task_restore(task_id, version=None)` | `workTaskRestore(taskId, version = null)` | `POST /work/tasks/{id}/restore` |
| `work_claim(task_id, agent="", ttl_seconds=None, force=False, version=None)` | `workClaim(taskId, options = {})` | `POST /work/tasks/{id}/claim` |
| `work_release(task_id, agent="", force=False, version=None)` | `workRelease(taskId, options = {})` | `POST /work/tasks/{id}/release` |
| `work_events(task_id=None, project="", project_id=None, episode_id="", kind="", actor_id="", limit=100, before_id=None, order="desc")` | `workEvents(options = {})` | `GET /work/events` |
| `work_event(event_id)` | `workEvent(eventId)` | `GET /work/events/{id}` |
| `work_task_events(task_id, kind="", actor_id="", limit=100, before_id=None, order="desc")` | `workTaskEvents(taskId, options = {})` | `GET /work/tasks/{id}/events` |
| `work_task_event_add(task_id, kind, body="", data=None, episode_id="", version=None)` | `workTaskEventAdd(taskId, kind, options)` или `workTaskEventAdd(taskId, { kind, ... })` | `POST /work/tasks/{id}/events` |
| `work_checkpoint(task_id, kind="checkpoint", body="", data=None, episode_id="", version=None)` | `workCheckpoint(taskId, options = {})` | то же событие `checkpoint`/`progress` |
| `work_dependencies(task_id)` | `workDependencies(taskId)` | `GET /work/tasks/{id}/dependencies` |
| `work_dependency_add(task_id, depends_on, relation="blocks")` | `workDependencyAdd(taskId, dependsOn, relation = "blocks")` | `POST /work/tasks/{id}/dependencies` |
| `work_dependency_remove(task_id, depends_on_id, relation="blocks")` | `workDependencyRemove(taskId, dependsOnId, relation = "blocks")` | `DELETE /work/tasks/{id}/dependencies/{depends_on_id}?relation=` |
| `work_task_sessions(task_id)` | `workTaskSessions(taskId)` | `GET /work/tasks/{id}/sessions` |
| `work_link_session(task_id, episode_id, role="primary", agent_id="", title="", version=None)` | `workLinkSession(taskId, episodeId, options = {})` | `POST /work/tasks/{id}/sessions` |
| `work_unlink_session(task_id, episode_id, version=None)` | `workUnlinkSession(taskId, episodeId, version = null)` | `DELETE /work/tasks/{id}/sessions/{episode_id}` |
| `work_task_facts(task_id)` | `workTaskFacts(taskId)` | `GET /work/tasks/{id}/facts` |
| `work_task_fact_link(task_id, fact_id)` | `workTaskFactLink(taskId, factId)` | `POST /work/tasks/{id}/facts` |
| `work_task_fact_unlink(task_id, fact_id)` | `workTaskFactUnlink(taskId, factId)` | `DELETE /work/tasks/{id}/facts/{fact_id}` |
| `work_sessions(agent_id="", status="", limit=50, offset=0)` | `workSessions(options = {})` | `GET /work/sessions` |
| `work_session_create(episode_id, agent_id="", title="", status="active")` | `workSessionCreate(episodeId, options = {})` | `POST /work/sessions` |
| `work_session(episode_id)` | `workSession(episodeId)` | `GET /work/sessions/{episode_id}` |
| `work_session_update(episode_id, **fields)` | `workSessionUpdate(episodeId, fields)` | `PATCH /work/sessions/{episode_id}` |
| `work_event_facts(event_id)` | `workEventFacts(eventId)` | `GET /work/events/{id}/facts` |
| `work_event_fact_link(event_id, fact_id)` | `workEventFactLink(eventId, factId)` | `POST /work/events/{id}/facts` |
| `work_event_fact_unlink(event_id, fact_id)` | `workEventFactUnlink(eventId, factId)` | `DELETE /work/events/{id}/facts/{fact_id}` |

В JavaScript у всех 37 методов есть `snake_case`-алиасы (`work_stats` →
`workStats` и т. п.); аргументы-опции принимают `camelCase` (`projectId`,
`assigneeAgent`, `ttlSeconds`, `beforeId`, `includeArchived`, `episodeId`, …)
и `snake_case`. `workTaskCreate` требует `title` и без него бросает
`TypeError`; `workTaskEventAdd` требует `kind`; `workCheckpoint` — тонкая
обёртка над `workTaskEventAdd` с `kind` по умолчанию `checkpoint`. В Python
`work_task_create` принимает `title` первым позиционным аргументом, остальные
поля — именованно; `work_project_update`, `work_task_update` и
`work_session_update` отправляют только переданные поля.

```python
proj = client.work_project_create("release", "Релиз")
task = client.work_task_create("Проверить миграцию v5", project="release")["task"]
client.work_claim(task["id"], agent="worker-1", ttl_seconds=3600)
client.work_checkpoint(task["id"], kind="progress",
                       data={"current": 1, "total": 2})
client.work_task_fact_link(task["id"], 42)
print(client.work_ready(project="release"))
print(client.work_events(project="release", order="asc"))
```

```js
const proj = await client.workProjectCreate("release", "Релиз");
const task = (await client.workTaskCreate({
  title: "Проверить миграцию v5", project: "release",
})).task;
await client.workClaim(task.id, { agent: "worker-1", ttlSeconds: 3600 });
await client.workCheckpoint(task.id, {
  kind: "progress", data: { current: 1, total: 2 },
});
await client.workTaskFactLink(task.id, 42);
console.log(await client.workReady({ project: "release" }));
console.log(await client.workEvents({ project: "release", order: "asc" }));
```

MCP-инструменты этапа 4 (тот же `ANAMNESIS_URL`/`ANAMNESIS_TOKEN` и при
необходимости `ANAMNESIS_TEAM`): `work_ready` (список готовых задач),
`work_create` (создать задачу), `work_update` (изменить задачу),
`work_checkpoint` (добавить `checkpoint`/`progress`-событие; `current`/`total`
мержатся в `data`) и `work_link_session` (привязать сессию к задаче). Это все
work-инструменты MCP: claim/release, зависимости, архив и связи с фактами
доступны через REST или SDK. Полные параметры — в [docs/work.md](../docs/work.md).

### Профиль, таймлайн, MemFS

Полные контракты — [docs/profile-timeline.md](../docs/profile-timeline.md) и
[docs/memfs.md](../docs/memfs.md).

Основные операции:

- `profile_slot_set`/`profileSlotSet` отправляют только переданные поля:
  непереданный `kind`/`confidence`/`source_fact_id` не затирает значения слота.
  Возвращается `{ok, action, slot}`; `profile_list`/`profileList` принимает
  `topic`, `topic_prefix`, `kind`, `limit`, `cursor`, `order`.
- `timeline_add`/`timelineAdd` принимает `occurred_at`/`occurredAt`, `title`,
  `detail`, `granularity`, `source`, `topic`, `fact_ids`/`factIds`,
  `dedupe_key`/`dedupeKey`; `timeline_update` — те же изменяемые поля плюс
  `id`. `timeline_list` — `from`, `to`, `q`, `source`, `topic`,
  `topic_prefix`, `fact_id`, `limit`, `cursor`, `order`. `timeline_get`
  возвращает `{ok, event, facts}`.
- `memfs_export`/`memfsExport` для `format="json"` возвращает разобранный
  JSON-объект; для `tar`, `tar.gz`, `zip`, `git-bare-tar` — бинарный ответ:
  Python `{data: bytes, content_type, filename, commit, tree_hash}`, JS
  `{data: Uint8Array, content_type, filename, commit, tree_hash}`. В JS
  `memfsRead`/`memfsWrite` возвращают объекты ответа сервера; `memfsWrite`
  принимает `content` строкой.
- `memfs_import`/`memfsImport` — только JSON-пакет `files` (до 2000 markdown-
  файлов); архивы и `archive_base64` — через MCP `memory_fs` или HTTP.
  `base_commit`/`baseCommit` — оптимистичная блокировка импорта; `force`
  обходит её и `base_rev`. `dry_run`/`dryRun` возвращает план без записи.
- Ошибки приходят как `AnamnesisError` (Python) / `AnamnesisError` с
  `status` и `body` (JS); `detail` может быть объектом `{code, message}` —
  SDK не маскирует его.

## Код: индексация и навигация

```python
files = [
    {"path": "src/app.py", "text": "def main():\n    return helper()\n"},
    {"path": "src/util.py", "text": "def helper():\n    return 1\n"},
]
print(client.code_index("demo", files, prune=True))  # один POST /code/index

print(client.code_repos())
print(client.code_status())
print(client.code_outline("demo", path="src/app.py"))
print(client.code_search("demo", "helper", kind="function", limit=10))
print(client.code_definition("demo", "helper"))
print(client.code_references("demo", name="helper"))
print(client.code_references("demo", symbol_id="<id из выдачи>"))
print(client.code_callgraph("demo", "main", direction="both", depth=2))
print(client.code_impact("demo", "helper", depth=2, limit=100))
print(client.code_context("demo", "где вызывается helper", budget=800))
print(client.code_delete_repo("demo"))
```

```js
const files = [
  { path: "src/app.py", text: "def main():\n    return helper()\n" },
  { path: "src/util.py", text: "def helper():\n    return 1\n" },
];
console.log(await client.codeIndex("demo", files, true));
console.log(await client.codeSearch("demo", "helper", "function", 10));
console.log(await client.codeDefinition("demo", "helper", { path: "src/app.py" }));
console.log(await client.codeReferences("demo", { name: "helper" }));
console.log(await client.codeCallgraph("demo", "main", { direction: "both", depth: 2 }));
console.log(await client.codeContext("demo", "где вызывается helper", 800));
await client.codeDeleteRepo("demo");
```

`POST /code/index` принимает `{repo, files:[{path, text}], prune?, force?}`.
Клиент всегда шлёт `prune` (по умолчанию `false`) и добавляет `force: true`
только при `force=True`/`force = true`. `prune=True` означает «зеркалить
индекс»: сервер уберёт из индекса файлы репозитория, которых нет в
текущей отправке. Поэтому не режьте набор файлов на несколько запросов с
`prune=True` вручную.

## Платформа

Управление тенантами и токенами доступно только токену с достаточными
правами (обычно root); SDK лишь передаёт запросы и не проверяет роль
локально.

```python
print(client.whoami())                       # {tenant, role, scopes, is_root, auth}
print(client.list_tenants())
client.create_tenant("acme", "Acme Corp")
client.update_tenant("acme", status="suspended")

created = client.create_token(
    tenant="acme", name="ci-indexer", role="editor",
    scopes=["read", "code:index"], expires_at="2027-01-01T00:00:00Z",
)
new_token = created["token"]                 # показывается сервером один раз!
# не логируйте created целиком: сохраните new_token в защищённый секрет

print(client.list_tokens(tenant="acme", include_revoked=True))
client.revoke_token(created["id"])
```

```js
const created = await client.createToken({
  tenant: "acme", name: "ci-indexer", role: "editor",
  scopes: ["read", "code:index"], expiresAt: "2027-01-01T00:00:00Z",
});
const newToken = created.token;              // показывается один раз
console.log(await client.listTokens({ tenant: "acme", includeRevoked: true }));
await client.revokeToken(created.id);
```

## Коннекторы

### CodeRepoConnector

```python
repo = CodeRepoConnector(".")                # repo = имя каталога
# полный набор параметров:
repo = CodeRepoConnector(
    root=".",
    repo="demo",                             # или имя каталога по умолчанию
    extensions=None,                         # None -> 31 расширение парсера
    max_file_bytes=262144,                   # 256 КиБ на файл
    max_files=2000,
    excludes=["generated", "*.min.js", "docs/private"],
    batch_files=100,                         # для sync_batched
)

print(repo.sync(client))                     # один POST /code/index, prune=True
print(repo.sync(client, prune=False))        # не удалять устаревшие файлы
print(repo.payload(prune=True))              # {"repo", "files", "prune"} без запроса

for response in repo.sync_batched(client, prune=False):  # большие деревья
    print(response["indexed"])
```

```js
const repo = new CodeRepoConnector(".", {
  repo: "demo", extensions: null, maxFileBytes: 262144, maxFiles: 2000,
  excludes: ["generated", "*.min.js"], batchFiles: 100,
});
console.log(await repo.sync(client));        // один POST /code/index
console.log(await repo.payload(true));       // { repo, files, prune }
```

Правила обхода (одинаковые в Python и JS):

* не обходятся каталоги `.git`, `node_modules`, `vendor`, `.venv`, `venv`,
  `dist`, `build`, `__pycache__`, `target` на любой глубине;
* симлинки на файлы и каталоги пропускаются (внутрь не заходим);
* пропускаются секретные пути: `.env`, любые `.env.*` кроме
  `*.example`/`*.sample`/`*.template` (например, `.env.example`,
  `.env.local.example`; а вот `.env.example.local` уже считается
  секретом), `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `id_dsa*`,
  `credentials.json`, `secrets.json`, `.npmrc`, `.pypirc`, `.netrc`,
  `.git-credentials`, всё внутри `.ssh/` и `.aws/credentials`;
* файлы с байтом NUL (бинарные), нечитаемые файлы и файлы больше
  `max_file_bytes`/`maxFileBytes` пропускаются; текст декодируется как
  UTF-8 с заменой ошибочных байтов (`U+FFFD`);
* расширения по умолчанию: `py, js, jsx, mjs, cjs, ts, tsx, go, rs, java,
  c, h, cc, cpp, cxx, hpp, hh, cs, kt, kts, rb, php, swift, sql, sh, bash,
  zsh, json, yml, yaml, md`; сравнение без учёта регистра; `extensions`
  заменяет набор целиком (можно передать `[]` или `[""]` для файлов без
  расширения);
* пути в результате — относительные, в posix-виде (`/`), отсортированы;
  `repo` по умолчанию — имя каталога `root`;
* `excludes` — имена/шаблоны каталогов (`generated`, `*.min.js`) или
  пути/шаблоны относительно `root` (`docs/private`); совпадение с именем
  каталога исключает всё его поддерево.

`collect()`/`sync()` отказываются работать, если подходящих файлов больше
`max_files`/`maxFiles`: поднимается `ValueError` (Python) / `Error` (JS)
**до** запроса к серверу, поэтому индекс не меняется. Для больших
деревьев есть необязательный `sync_batched(client, prune=False)`
(JS: `syncBatched`): он шлёт батчи по `batch_files`/`batchFiles` и
возвращает список ответов. С `prune=True` несколько батчей небезопасны
(ранний батч удалит из индекса файлы, которые ещё не отправлены) — метод
бросает исключение до запросов. Пустой репозиторий: `prune=False` — ноль
запросов, `prune=True` — один запрос с пустым `files` для очистки индекса.

### MemoryDirectoryConnector

```python
docs = MemoryDirectoryConnector(
    client,
    "docs",                                  # каталог с .md/.txt
    topic="docs",                            # тема всех записей
    extensions=(".md", ".txt"),
    max_chars=1800,
    source="connector-files",
    batch_size=100,                          # чанков в одном remember_bulk
    kind="document",
)
print(docs.sync())
# {'files': 4, 'chunks': 7, 'batches': 1, 'remembered': 7, 'topic': 'docs',
#  'source': 'connector-files', 'responses': [...]}
```

```js
const docs = new MemoryDirectoryConnector(client, "docs", {
  topic: "docs", extensions: [".md", ".txt"], maxChars: 1800,
  source: "connector-files", batchSize: 100, kind: "document",
});
console.log(await docs.sync());
```

Каждый чанк уходит как
`{text, topic, kind, source, source_path, source_line}`: `source_path` —
относительный posix-путь (обрезается до 512 символов), `source_line` —
1-based номер строки начала чанка. Если чанков нет, запросы не
отправляются, сводка нулевая.

Разбиение (`chunk_text` / `chunkText`, без перекрытия):

1. переводы строк нормализуются в `\n`, пустые строки разделяют абзацы;
2. абзац, помещающийся в `max_chars`, остаётся целым; абзацы пакуются в
   один чанк, пока помещаются (разделитель `\n\n`);
3. длинный абзац режется по строкам (разделитель `\n`);
4. слишком длинная строка режется на куски по `max_chars`; в JS
   суррогатная пара не разрывается (кроме `maxChars = 1`);
5. пустые/пробельные чанки не возвращаются, хвостовые пробелы в конце
   чанка отбрасываются.

Длина считается в символах Python (code points) или в единицах UTF-16
(`String.length`) в JavaScript — для эмодзи и других не-BMP символов
число чанков может отличаться. Текст декодируется как UTF-8 с заменой
ошибочных байтов; файлы с NUL, пустые/пробельные файлы, секретные пути,
игнорируемые каталоги и симлинки пропускаются. Ограничения размера файла
у документного коннектора нет. Расширения задаются без учёта регистра;
`extensions=None` в Python и отсутствие `extensions` в JS дают
`.md`/`.txt`.

Сводка `sync()`: `files` (сколько файлов дали чанки), `chunks`, `batches`,
`remembered` (сумма `count` из ответов сервера; если поля нет — размер
батча), `topic`, `source`, `responses` (сырые ответы `/remember_bulk`).

## Безопасность

* Токен не печатается: `repr`/`str` Python-клиента и `String`/`inspect`/
  `JSON.stringify` JS-клиента показывают `***` или пустую строку.
  В JS токен хранится только в приватных полях.
* Токен вычищается (`***`) из текста ошибок, `AnamnesisError.message`,
  `payload` и вложенных структур, если сервер или транспорт его
  проэхоили. Это точное совпадение строки токена, а не полноценная
  редакция секретов: не кладите токен в URL и не логируйте запросы сами.
* `create_token`/`createToken` возвращает `token`, который сервер
  показывает один раз. Не печатайте ответ целиком, не коммитьте его в
  git и не отправляйте в логи; храните в секрет-хранилище. SDK не
  кэширует и не сохраняет выданные токены.
* Передавайте токен через переменную окружения или защищённый файл;
  используйте HTTPS (или доверенный loopback/туннель) и минимальные
  `scopes`/`role`. Отзывайте лишние токены (`revoke_token`).
* Коннекторы — эвристика «лучше перестраховаться», а не гарантия: список
  секретных имён фиксирован, `.gitignore` не читается, нестандартные
  секреты (`config.local.json`, ключи в других форматах) не
  распознаются. Проверяйте `payload()`/`collect()` перед отправкой на
  общий сервер; добавляйте свои `excludes`.
* SDK не выполняет команды, не запускает код и не делает сетевых вызовов,
  кроме запросов к `baseUrl` (тесты — полностью офлайн).

## Ошибки и таймауты

* HTTP-ошибка (`status` вне 2xx) → `AnamnesisError(status, message, payload)`
  в Python и `AnamnesisError` с полями `status`, `detail`, `message`,
  `payload` в JS. FastAPI `{"detail": "..."}` извлекается в понятный
  текст; `detail`-список/объект сериализуется в JSON; при отсутствии
  `detail` используются ключи `error`/`message`, сырое тело (до 500
  символов) или стандартный текст статуса. `payload` — разобранный JSON
  (или строка до 4000 символов для не-JSON тела; `None`/`null` для
  пустого).
* Сетевые ошибки, отказ соединения и таймауты → `AnamnesisError` со
  `status=None`/`null`. Python: `"request timed out after 30s"` при
  `TimeoutError`/`socket.timeout`/`URLError` с таймаутом. JS: таймер
  `timeoutMs` + `AbortController`; по истечении — `"request timed out
  after 30000ms"`, даже если `fetchImpl` игнорирует `AbortSignal`.
* Пустой ответ (в т. ч. `204`) → `{}`. Невалидный JSON в успешном ответе
  → `AnamnesisError` со `status=None`.
* Python: `recall`/`context` принимают `None`-параметры и пропускают их;
  `forget()` без аргументов не валидируется на клиенте — сервер вернёт
  `400`, клиент поднимет `AnamnesisError(400, ...)`.

## Ограничения

* Нет автоматических ретраев, экспоненциального backoff, streaming и
  параллельных запросов; один вызов метода — один HTTP-запрос. Повторы и
  очередь — на стороне вызывающего кода.
* Постраничные методы (`memories(limit=20, cursor=None, **filters)` / `memories(options)`,
  `profile_list` / `profileList`, `timeline_list` / `timelineList` и т. п.)
  возвращают `next_cursor`, но не листают автоматически: следующую страницу
  запрашивает вызывающий код, передавая курсор. Единого авто-итератора по
  всем страницам нет.
* Python-транспорт по умолчанию — синхронный `urllib.request` (без
  connection pooling и HTTP/2); JS — `fetch` (Node 18+ / браузер).
* Обычные вызовы — только JSON; загрузка multipart не поддерживается.
  Исключение — `GET /memfs/export`: бинарные форматы возвращаются как
  `bytes`/`Uint8Array` (Python/JS); архивы в `POST /memfs/import` — только
  через MCP или HTTP (SDK Python/JS шлёт JSON `files`). `base_url` должен
  включать схему (`http://` или `https://`).
* `code_index`/`sync` каждый раз отправляет полные тексты файлов (сервер
  сам решает, что не изменилось); инкрементальной отправки патчей нет.
  `CodeRepoConnector.collect()` держит тексты файлов в памяти.
* `CodeRepoConnector`: по умолчанию не более 2000 файлов по 256 КиБ;
  пустые файлы включаются (сервер индексирует их как пустые); файлы
  нестандартных расширений не отправляются; `sync_batched`
  небезопасен с `prune=True` при нескольких батчах; `excludes` не читает
  `.gitignore`.
* `MemoryDirectoryConnector`: чанкинг механический (без семантики и
  перекрытия), пустые строки на границах абзацев могут не попасть в
  чанк; ограничения на размер документа нет; путь `source_path`
  обрезается до 512 символов; файлы без расширения из
  `.md`/`.txt` не берутся.
* Разделы «код» и «платформа» требуют соответствующей версии сервера;
  SDK не проверяет версию и не эмулирует отсутствующие эндпоинты.
* Методы `work_*`/`work*` требуют сервер этапа 4 (REST `/work/*`, схема
  v5/таблицы `work_*`); MCP-покрытие ограничено пятью инструментами
  (`work_ready`, `work_create`, `work_update`, `work_checkpoint`,
  `work_link_session`). SDK не создаёт задачи/факты автоматически и не
  проверяет роли локально — права и изоляция store остаются на сервере.
* В браузере для `anamnesis.mjs` нужен CORS на сервере Anamnesis;
  коннекторы к файловой системе — только Node.

## Тесты

```bash
# Python (pytest; из корня репозитория; сеть не используется)
python -m pytest -q tests/test_sdk.py tests/test_sdk_connectors.py

# JavaScript (Node 18+; mock fetch + временные каталоги)
node sdk/javascript/test.mjs
# или: cd sdk/javascript && npm test
```

Тесты Python подменяют `transport` (и `urllib.request.urlopen` для
проверки штатного транспорта), тесты JS — `fetchImpl`; коннекторы
работают с временными каталогами (`tmp_path` / `os.tmpdir()`) и не
обращаются к сети.
