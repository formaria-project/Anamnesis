# MemFS: markdown как источник истины

MemFS — слой памяти Anamnesis, в котором **канонический markdown хранится в БД**
(таблицы `memfs_doc`, `memfs_revision`, `memfs_block`, `memfs_commit`), а факты,
поиск и эмбеддинги являются производным индексом. Это не файловый watcher и не
двусторонняя синхронизация с каталогом: единственная точка записи — HTTP API
(или MCP/SDK над ним). Сервис не читает и не пишет файлы на диске.

Формат и упаковщики реализованы в `server/memfs.py` (только стандартная
библиотека), HTTP-контракт — в `server/anamnesis.py` (раздел MemFS).

## Зоны и пути

| Зона | Пути | Запись |
|---|---|---|
| Профиль | `profile.md`, `profile/**/*.md` | редактируемая |
| Темы | `topics/**/*.md` | редактируемая |
| Таймлайн | `timeline/**/*.md` | редактируемая |
| Служебные | `README.md`, `index.md`, `timeline.md`, `.anamnesis/*` | read-only, генерируются |
| Проекции | `inbox/*`, `sources/*`, `streams/*` | read-only, генерируются из `facts` |

Путь относительный, без `..`, `\`, NUL и пустых сегментов; максимум 240
символов, сегмент — 80. Сегмент кодируется либо безопасным литералом
`[a-z0-9_-]+`, либо целиком percent-кодированием UTF-8. Вложенные каталоги
разрешены во всех трёх редактируемых зонах. Topic документа выводится из пути:
`topics/infra/power.md` → `infra/power`, `profile.md` → `profile`,
`profile/prefs.md` → `profile/prefs`, `timeline/2026.md` → `timeline/2026`.

## Markdown-формат

Frontmatter — одна JSON-строка между `---`:

```markdown
---
{"kind":"topic","schema":"anamnesis.memfs/v1","title":"Инфраструктура"}
---
<!-- anamnesis:fact {"kind":"fact","tags":["power"],"pinned":false,"priority":0} -->
Сервер на 203.0.113.5 работает.

<!-- anamnesis:fact {"id":"b1a2c3d4e","kind":"fact"} -->
Мощность 450 Вт.
```

- `kind` документа (из пути: `profile` / `topic` / `timeline`) и `schema` —
  обязательны для канонического документа; `parse_markdown` дополняет
  остальные поля значениями по умолчанию.
- Блоки — HTML-комментарий `<!-- anamnesis:fact {JSON} -->`, затем текст.
  Метаданные блока: `id`, `kind`, `tags`, `pinned`, `priority`, `expires_at`,
  `review_after`, `valid_from`.
- `id` блока — `b` + 8 hex. Новым блокам сервер назначает id; клиент может
  передать существующий id, но обязан сохранять уникальность в документе.
  При правке текста **с тем же id** новый факт получает тот же
  `source_path` и наследует id/историю.
- Лимиты: файл 256 КиБ UTF-8, 1000 блоков, 8000 символов в блоке, 8192 байта
  frontmatter. Некорректный markdown → 400 `invalid_markdown`.
- `POST/PUT` возвращают канонический markdown (нормализованные переводы строк,
  отсортированные поля frontmatter, назначенные id). Клиент должен хранить
  именно его, иначе повторная запись без id создаст новые блоки.

## Факты-индекс

Для каждого живого блока в `facts` создаётся/обновляется строка с
`source='memfs'`, `source_path='memfs://<path>#<block_id>'`,
`source_hash=''`, `topic` из пути. `expires_at`, `review_after`, `pinned`,
`priority`, `tags`, `valid_from` переносятся из блока; TTL по типу не
назначается. FTS/сущности/граф/`fact_keys` обновляются тем же кодом, что и для
обычных фактов; эмбеддинг — best-effort после коммита (`embed` не блокирует
запись markdown).

При изменении текста/вида блока:

1. старый факт получает `invalid_at`, `superseded_by` = новый факт;
2. новый факт наследует `hits`, `revision_count` старого + 1;
3. `memfs_block.fact_id` переключается на новый факт, `position` — на новую
   позицию;
4. прежние ревизии markdown остаются в `memfs_revision`.

Если изменились только метаданные, факт остаётся тем же (id не меняется).
Удалённый блок помечается `memfs_block.retired_at`, его факт гаснет. Удаление
документа — tombstone-ревизия с `content=''` и `status='deleted'`; повторное
удаление идемпотентно.

**Владение.** Факты MemFS нельзя изменить обычными средствами:
`/forget` (по id или теме, если затронут memfs-факт), `/pin`, `/verify`,
`/expire`, `/source/forget`, `/source/version` отвечают 409/400 с кодом
`memfs_owned`; `POST /archive` и `POST /restore` — тоже 409 `memfs_owned`, если
в выборке (по id, ids или теме) есть факт с `source='memfs'`, даже при
`dry_run=true`; состояние MemFS-фактов меняется только через markdown;
`/dedupe`, `/maintenance/run`, `_near_dup`, `_vec_neighbors`,
`/remember` (sha/nkey-дубли), LLM-консолидация/Dream (ни факт-цель, ни
кандидат, ни тема Dream) и `/reindex` не трогают `source='memfs'`.
Менять содержимое можно только через MemFS-запись/rollback/import или
`DELETE /memfs/file`.

Read-only проекции `inbox/`, `sources/`, `streams/` (и `GET /memfs/export` с
`scope=all`) не показывают архивные нативные факты: архив скрывает их так же,
как `/recall` и `/source`. `GET /memfs/search` ищет только по живым
markdown-документам и к `facts` не обращается.

## API

Все эндпоинты требуют токен; GET — scope `read`, мутации — `write`;
`POST /memfs/import` — `admin` (как `/reindex`/`/dedupe`). Ошибки — FastAPI
`{"detail": {"code": "...", "message": "..."}}`; коды: `invalid_path`,
`invalid_markdown`, `base_rev_required`, `rev_conflict`, `not_found`,
`base_commit_conflict`, `invalid_archive`, `file_too_large`,
`import_too_large`, `too_many_files`, `invalid_mode`, `invalid_json`.

| Метод и путь | Назначение |
|---|---|
| `GET /memfs/tree?prefix=&include=docs,service&limit=500&offset=0` | Дерево путей. `include`: `docs`, `service` (README/index/timeline/.anamnesis), `inbox`, `sources`, `streams`, `all`. Для больших деревьев используйте `prefix`/`limit`. |
| `GET /memfs/file?path=&rev=` | Текущий канонический документ или любая ревизия (включая tombstone). Read-only путь отдаёт сгенерированную проекцию. |
| `PUT /memfs/file?path=` `{content, base_rev?, force?, message?}` | Создать/обновить. Для существующего файла нужен `base_rev` (иначе 400 `base_rev_required`); несовпадение → 409 `rev_conflict` с `current_rev`/`current_hash`. `force=true` обходит проверку. Идентичный канонический контент → `action: "unchanged"`, ревизия не растёт. |
| `DELETE /memfs/file?path=&base_rev=&force=&message=` | Tombstone. Для живого файла нужен `base_rev` (кроме `force`); уже удалённый → `deleted: 0`. |
| `GET /memfs/history?path=&limit=50&offset=0` | Ревизии файла, новые сверху. |
| `GET /memfs/diff?path=&from_rev=&to_rev=&context_lines=3` | Unified diff. `from_rev=0` — предыдущая ревизия перед `to_rev`; `to_rev=0` — текущая. |
| `POST /memfs/rollback?path=` `{to_rev, base_rev?, force?, message?}` | Новая ревизия с содержимым старой. Ничего не переписывает; нужна `base_rev` (кроме `force`). |
| `GET /memfs/search?q=&path=&limit=20` | Casefold-AND по токенам (через пробел) в тексте и тегах блоков живых документов. Только SQL/LIKE, без эмбеддингов; `path` — префикс пути. |
| `GET /memfs/export?format=json|tar|tar.gz|zip|git-bare-tar&scope=docs|all` | Детерминированный снимок (JSON) или бинарный архив. Заголовки `X-Memfs-Commit`, `X-Memfs-Tree-Hash`, для файлов — `Content-Disposition`. |
| `POST /memfs/import` | Атомарный импорт. JSON `{files:[{path,content}], mode:"merge"|"replace", base_commit?, force?, dry_run?, message?}` либо `application/zip` / `application/x-tar` с телом архива (опции в query). `admin`. |

Каждая мутация создаёт ровно один `memfs_commit` (линейный `parent_id`) с
`changes`, `tree_hash` (sha256 по живым редактируемым документам) и ревизиями.
`force` не удаляет историю.

### Импорт

- JSON: до 2000 файлов, до 32 МиБ суммарно, каждый файл проходит лимиты
  markdown. Read-only пути в JSON запрещены (400). Дубликаты путей без учёта
  регистра запрещены.
- Архив (`.zip`, `.tar`, `.tar.gz`): каталоги пропускаются, symlink/hardlink,
  абсолютные пути и `..` отвергаются; read-only пути из архива попадают в
  `ignored` и не импортируются. Кодировка — строгий UTF-8.
- `mode="merge"` не трогает неперечисленные документы; `mode="replace"`
  tombstone-ит живые документы, которых нет в пакете. Всё — одним коммитом.
- `dry_run=true` возвращает план `changes` без записи и без коммита.
- `base_commit` — проверка оптимистичной блокировки против последнего коммита;
  несовпадение → 409 `base_commit_conflict` (обходится `force`).
- Идентичный канонический контент → `action: "noop"`; новых ревизий нет.

## Экспорт

- `json` — `{ok, format, scope, tenant, commit, tree_hash, files}`; файлы —
  редактируемые документы + служебные `.anamnesis/*`, `README.md`, `index.md`,
  `timeline.md`; при `scope=all` добавляются read-only проекции.
- `tar`, `tar.gz`, `zip` — детерминированы: mtime 0, uid/gid 0, файлы 0644,
  фиксированный порядок; `scope=all` включает проекции.
- `git-bare-tar` — tar.gz с bare-репозиторием `anamnesis-<tenant>.git/`:
  один `memfs_commit` → один git-коммит, полный снимок редактируемых
  документов на этот момент (плюс служебные файлы), SHA-1/zlib на stdlib,
  фиксированный author/committer. Пустая история даёт корневой коммит с
  README/format. `scope=all` добавляет проекции в последний снимок.

README/index/`.anamnesis/manifest.json` пересчитываются из текущих документов;
`timeline.md`, `inbox/<encoded topic>.md`, `sources/<sha1(path)[:16]>.md`,
`streams/<kind>/<YYYY-MM>.md` — read-only проекции из `facts` (memfs-факты не
дублируются в inbox/sources/streams). Их нельзя писать через `PUT`; источник
истины для них — факты/события.

## MCP, SDK и CLI

- MCP: инструмент `memory_fs` с `action` =
  `tree|read|write|delete|search|history|diff|rollback|export|import`.
  Бинарный export возвращается как `{filename, content_type, bytes, sha256,
  base64, commit, tree_hash}` и ограничен 2 МиБ; для больших архивов — HTTP.
  Import принимает `files` или `archive_base64` + `content_type`.
- Python SDK: `memfs_tree/read/write/delete/history/diff/rollback/search/export/import`;
  `memfs_export` для бинарных форматов возвращает `data` (bytes) и метаданные;
  для JSON — ответ сервера. Есть HTTP-метод `_request_raw`.
- JavaScript SDK: те же camelCase-методы и snake_case-алиасы; бинарный export
  возвращает `Uint8Array` в `data`.
- CLI: `python scripts/ctx_memfs.py ls|cat|write|rm|history|diff|rollback|search|export|import|verify-git`
  (читает `ANAMNESIS_URL`/`ANAMNESIS_TOKEN` или `~/.anamnesis.env`).

## Границы

- Нет файлового watcher/автосинка с диском, нет git push и серверного git-клиента
  для приёма — экспорт самодостаточный, импорт принимает markdown/архив.
- Git-экспорт — снимок канонических документов и служебных файлов; README,
  index, manifest пересчитываются, а не хранятся в ревизиях.
- Поиск MemFS — только лексический AND; эмбеддинги в него не входят (общий
  `/recall` видит производные факты с обычными каналами).
- `memfs_doc` хранит только живое состояние, историю — `memfs_revision`;
  восстановление старого снимка — через rollback/import, а не SQL.
- В MemFS-документах не поддерживается вложенный markdown с произвольными
  заголовками как структурой: блоки — только `anamnesis:fact`-комментарии.
- Изменения, сделанные в обход API, индекс не увидят; чтение с диска не
  поддерживается.

Тесты: `tests/test_memfs_format.py` (173 — формат/пути/детерминизм/git),
`tests/test_memfs.py` (SQLite и PostgreSQL: жизненный цикл, факты, история,
rollback, экспорт, импорт, ownership, проекции, scopes/тенанты).
