# HTTP API

Все эндпоинты, кроме `/health`, требуют токен: заголовок `X-Context-Token: <токен>`
или `Authorization: Bearer <токен>`. Если `CONTEXTD_TOKEN` в окружении пустой,
проверка отключается — так удобно в тестах; с пустым токеном служба **откажется
стартовать**, если её слушающий адрес не loopback (`_check_exposure`), чтобы
пропущенная строка в env-файле не открыла память всей сети.

Токен задаётся в `/etc/contextd/contextd.env`, база — `CONTEXTD_DB`
(по умолчанию `/srv/contextd/context.db`).

| Метод | Путь | Что делает |
|---|---|---|
| GET | `/health` | состояние, счёт фактов, бэкенды векторов |
| POST | `/remember` | записать факт (с дедупом) |
| POST | `/remember_bulk` | то же пачкой |
| POST | `/ingest` | событие в очередь; эмбеддинги считает воркер |
| GET | `/ingest/stats` | глубина и состав очереди, последние ошибки |
| GET | `/recall` | гибридный поиск в бюджете |
| POST | `/recall_hook` | блок памяти, готовый к вставке в промпт |
| GET | `/context` | постоянный блок «что известно»: только живое и содержательное (`pinned_only`, `include_superseded`, `include_expired`, `traces` — флаги) |
| GET | `/episode` | соседние чанки эпизода или файла |
| GET | `/source` | все живые чанки файла по порядку строк |
| POST | `/source/version` | новая версия файла: старые чанки гаснут (история), счётчики переезжают |
| POST | `/source/forget` | удалить из памяти чанки файла |
| POST | `/pin` | закрепить/открепить запись |
| POST | `/reindex` | пересчитать векторы (`force=true` — после смены модели) |
| POST | `/entity_backfill` | посчитать сущности у старых фактов |
| POST | `/expire` | проставить срок задним числом (`dry_run` по умолчанию) |
| DELETE | `/forget` | удалить запись или тему |
| POST | `/dedupe` | уборка накопленных дублей и мусора |
| GET/POST/DELETE | `/profile`, `/profile/slot` | слоты профиля `(topic, sub_topic)` — [profile-timeline.md](profile-timeline.md) |
| GET/POST/PATCH/DELETE | `/timeline`, `/timeline/event` | события с датой/интервалом и ссылками на факты — [profile-timeline.md](profile-timeline.md) |
| GET/PUT/DELETE | `/memfs/file`, `/memfs/tree`, `/memfs/history`, `/memfs/diff`, `/memfs/search` | MemFS: markdown-документы, ревизии, diff, поиск по блокам — [memfs.md](memfs.md) |
| POST | `/memfs/rollback`, `/memfs/import` | rollback ревизии; импорт markdown/zip/tar (import — admin) |
| GET | `/memfs/export` | json / tar / tar.gz / zip / git-bare-tar |

## GET /health

```json
{"ok": true, "facts": 9212, "pinned": 3, "expired": 0, "due_review": 4,
 "with_ttl": 812, "entities": 11053, "entities_pending": 0, "vectors": true,
 "sqlite_vec": true, "vec_rows": 31962, "vec_orphans": 0,
 "db": "/srv/contextd/context.db"}
```

`expired` и `due_review` — разные счётчики: первое уже не выдаётся, второе ещё
выдаётся, но просит внимания (`stale: true` в `/recall`). `with_ttl` — сколько
записей вообще имеют срок жизни: если он годами ноль, TTL никто не ставит.

`entities` — строк в `fact_entity`, `entities_pending` — фактов без `ent_at`.
Ненулевой `entities_pending` после деплоя — норма до первого
`POST /entity_backfill`; ненулевой через сутки — забыли бэкфилл, и половина базы
в сущностном канале не участвует.

`sqlite_vec: true` и `vectors: true` — рабочая конфигурация;
а не деградация. `/health` отвечает без токена, чтобы работал мониторинг.

## POST /remember

```bash
curl -s -X POST localhost:8090/remember \
  -H "X-Context-Token: $TOK" -H 'Content-Type: application/json' \
  -d '{"text":"PF450 тянет одну карту ~180 Вт, две нет","topic":"infra/power","kind":"constraint"}'
```

| Поле | Тип | По умолчанию | Смысл |
|---|---|---|---|
| `text` | str, ≥1 | — | одна мысль, 1–2 предложения |
| `topic` | str | `general` | ключ темы: `print/petg`, `infra/power`, `skill/<имя>` |
| `kind` | str | `fact` | `fact` · `decision` · `constraint` · `settings` · `skill` · `chat` (можно свои) |
| `tags` | str | `""` | пробелы разделяют теги |
| `source` | str | `manual` | кто положил: `manual`, `skills-index`, `chat-index` |
| `source_path` | str, ≤512 | `""` | откуда буквально: файл, из которого вырезан чанк |
| `source_line` | int, ≥0 | `0` | строка начала чанка в файле, 1-based; 0 — неизвестна |
| `episode_id` | str, ≤128 | `""` | эпизод-владелец: `skill/<имя>`, id сессии, имя документа |
| `pinned` | bool | `false` | попадает в `/context` всегда, priority 100 |
| `priority` | int 1–100 | по `kind` | явно перебивает автоматический |
| `ttl_days` | int | по `kind` | через сколько дней запись перестанет выдаваться |
| `expires_at` | ISO-8601 | — | явная дата протухания, перебивает `ttl_days` |
| `review_after` | ISO-8601 | по `kind` | когда показать запись на ревью |

TTL по умолчанию ставится только для «состояний мира»: `config`/`preference` —
90 дней, `decision`/`discovery`/`pattern` — 180, `architecture`/`bugfix`/`policy` —
365. `fact` и `constraint` бессрочны. Подробнее — `storage.md`, раздел «Срок жизни
и ревью».

Ответ всегда `ok: true` плюс исход:

```json
{"ok": true, "id": 9137, "action": "inserted", "priority": 75}
```

| `action` | Что произошло |
|---|---|
| `inserted` | новая запись |
| `updated` | тот же `(topic, kind, text)` — обновлены теги/приоритет/время |
| `duplicate` | тот же текст после нормализации (`U:`, `>`, `[ran tool: …]`, регистр, ё, пробелы) — вернулся id существующей |
| `merged` | тот же факт с дописанным хвостом: основы короткого текста целиком входят в длинный **и совпадает набор чисел** — остался более длинный текст, теги объединены |
| `superseded` | тот же `topic`, близкий текст, но `kind` из `decision`/`constraint`/`settings` и числа другие — старая запись погашена (`invalid_at`, `superseded_by`), новая активна |
| `skipped` | мусор; причина в `reason`: `пусто`, `только вызовы тулов`, `слишком коротко`, `оборванный ход` |

Вектор пишется после записи в базу. Недоступный эмбеддер не мешает `inserted`:
факт найдётся лексикой, вектор досчитается `/reindex`.

Провенанс (`source_path`, `source_line`, `episode_id`) — три отдельные колонки, а
не JSON в `tags`: по ним нужен фильтр и ссылка «открыть источник». Повторная
запись того же текста **дозаполняет пустые** поля провенанса и никогда не затирает
непустые — иначе перезаливка чанка без пути стирала бы известный источник.
`source` при этом остаётся от первого прихода (запись не переписывается, только
подтверждается). Записи, созданные до появления провенанса, остаются с пустыми
полями: выдумывать путь к тому, что пришло руками, нельзя.

## POST /remember_bulk

```json
{"items": [{"text": "…", "topic": "…", "kind": "skill"}, {"text": "…"}]}
```

Ответ: `{"ok":true,"count":N,"items":[{"id":…,"action":…}, …]}`. Каждый элемент
проходит тот же путь, что и одиночный `/remember`; порядок сохраняется.
Индексаторы шлют этим эндпоинтом по 32 записи, чтобы не платить RTT за чанк.

## GET /recall

Единственный «умный» эндпоинт. Все параметры необязательны.

| Параметр | По умолчанию | Диапазон | Смысл |
|---|---|---|---|
| `q` | `""` | | запрос; пустой — просто свежие записи |
| `limit` | 8 | 1–50 | сколько записей вернуть максимум |
| `budget` | 800 | 100–8000 | бюджет токенов на выдачу (`len/3.2`) |
| `max_chars` | 250 | 60–8000 | обрезка текста в выдаче (база не меняется) |
| `chat_max_chars` | 900 | 0–4000 | свой лимит для `kind=chat`; `0` — резать как всё. Замер: hits@5 0.20 → 0.64 при той же латентности (`docs/research/chat-chunking.md`) |
| `per_topic` | 2 | 1–50 | не больше N записей одной темы |
| `dedup` | true | | выброс почти одинаковых (Jaccard основ ≥ 0.72) |
| `fts_w` | 1.0 | 0–5 | вес лексического канала в RRF |
| `vec_w` | 0.5 | 0–5 | вес векторного канала (0 — канал выключен) |
| `ent_w` | 0.8 | 0–5 | вес канала сущностей |
| `rare_w` | 1.0 | 0–3 | вес канала редких термов (0 — выключить) |
| `rare_df` | 20 | 1–5000 | до скольких записей терм считается указателем |
| `graph_w` | `CONTEXTD_GRAPH_W` (0) | 0–3 | вес графового канала; 0 — канал не выполняется вовсе |
| `graph_hops` | `CONTEXTD_GRAPH_HOPS` (2) | 1–4 | глубина BFS графового канала |
| `prio_w` | 1.0 | 0–1 | амплитуда множителя приоритета: 0 — `priority` не влияет |
| `temporal_w` | 0.03 | 0–0.08 | сила свежести как доля лучшего совпадения |
| `recency_w` | 0.0 | 0–2 | буст свежести (выключен) |
| `recency_days` | 14 | 1–365 | полураспад свежести |
| `chat_w` | 1.0 | 0–5 | множитель для `kind=chat` (штраф, если < 1) |
| `rerank` | false | | переставить top-N кросс-энкодером. По умолчанию off и таким остаётся: замер на `gold-v2` дал −26 попаданий и +4,6 с, см. `docs/research/rerank.md` |
| `rerank_n` | 12 | | сколько кандидатов отдать реранку |
| `as_of` | — | ISO-8601 | состояние памяти на дату: запись видна, если уже существовала и ещё не была погашена |
| `include_superseded` | false | | вернуть и погашенные, с полями `invalid_at` / `superseded_by` |
| `include_expired` | false | | вернуть и протухшие по TTL (по умолчанию скрыты) |
| `track_hits` | true | | увеличивать `hits` у выданных записей; `false` — для замеров, чтобы прогон не менял базу |

Погашенные записи (`invalid_at IS NOT NULL`) в обычную выдачу не идут: их место
заняла новая версия того же решения. Из базы они не исчезают — `as_of=` и
`include_superseded=true` достают историю. Эвристика near-dup/semantic сама
гасит только `decision`, `constraint` и `settings`; `fact` она не гасит — два
верных факта с похожей формулировкой (БП на 450 и 1200 Вт) это не «устарело».
Явно погасить `fact` могут только LLM `UPDATE`/`DELETE` по проверенному
кандидату, `POST /verify outdated` или решение по конфликту `keep_a`/`keep_b`.

Протухшие (`expires_at` в прошлом) скрыты так же по умолчанию: TTL, который не
фильтрует выдачу, — это декорация, а не срок жизни. `include_expired=true` нужен
для разбора «что у нас протухло», а не для повседневного поиска.


Ответ:

```json
{
  "query": "какое сопло для петг",
  "context": "- [print/petg] PETG печатать: сопло 240, стол 80",
  "items": [
    {"id": 9137, "topic": "print/petg", "kind": "settings",
     "text": "PETG печатать: сопло 240, стол 80", "cropped": false,
     "tags": "", "pinned": false, "priority": 65, "score": 0.03211,
     "valid_from": "2026-11-04T09:12:00", "invalid_at": "", "superseded_by": null,
     "expires_at": "2027-02-02T09:12:00", "review_after": "2026-12-04T09:12:00",
     "source": "skills-index", "source_path": "C:/skills/fdm-design-engineer/SKILL.md",
     "source_line": 42, "episode_id": "skill:fdm-design-engineer",
     "stale": false, "verified_at": "2026-11-28T10:00:00+00:00",
     "duplicate_count": 2, "revision_count": 1,
     "ent": 0, "temporal": 0.95, "base_score": 0.01237,
     "layer": "L1", "crop_limit": 220, "age_days": 12.4}
  ],
  "tokens_est": 18,
  "budget": 800,
  "dropped": {"dup": 0, "topic": 0, "layer": 1, "budget": 0, "cands": 14},
  "temporal_w": 0.03,
  "matched": true,
  "reason": "ok",
  "channels": {"fts": 9, "vector": 8, "entity": 1, "rare": 2, "graph": 0},
  "vectors": true
}
```

`source_path`/`source_line`/`episode_id` в выдаче — тот же провенанс, что пришёл
при записи: из него строится «открыть место в файле». Пустая строка и `0` значат
«источник не записан» (ручная заметка, старая запись), а не «файл с первой строки».

`channels` — сколько кандидатов дал каждый канал до дедупа: по нему видно, что
сработало. `entity` больше нуля при запросе с кодом (`PF450`), адресом или путём;
`matched: false` с `reason: "no_channel_hit"` — честный промах, а не «вот что
попалось». Поле `ent: 1` у записи означает, что она пришла каналом сущностей:
это точное совпадение идентификатора, и `recall_hook` пропускает такой хит мимо
порога `min_score`.

`graph_w > 0` включает дополнительный графовый канал (по умолчанию выключен):
`channels.graph` — сколько фактов он достиг, `items[].graph_hops` — кратчайшее
расстояние в графе (0 у фактов, найденных только основными каналами или при
выключенном канале). Семантика, ограничения хабов и backfill — в
[graph-llm.md](graph-llm.md).

`temporal` — сила свежести по бакетам: 1.00 у новой записи, 0.05 у самой старой,
шаг 0.05. Это не отдельный канал, а надбавка внутри RRF весом `temporal_w`
от лучшего совпадения (по умолчанию 3 %, максимум ~2,3 позиции ранга). Убывает
по экспоненте от `valid_from`, скорость задаётся видом: `fact`/`constraint`
стареют в 10 раз медленнее `config`/`preference`. Свежесть не переворачивает
приоритет — приоритет стоит снаружи надбавки, и свежий `chat` не обгонит старый
`constraint`. `temporal_w=0` выключает её полностью.

### Слои выдачи

Слой — роль записи в ответе, а не возрастная корзина. Два режима, `layer_mode` в
ответе говорит, каким собрана выдача:

* `search` (по умолчанию) — порядок по совпадению, слой только метка и граница
  обрезки. Это то, что нужно хуку и любому «найди мне вот это»;
* `context` (`layers=true` или `CONTEXTD_LAYERS=1`) — бюджет делится между
  слоями с квотами: в фиксированном ответе должны быть и правила, и рабочая
  память, и архив.

Квоты бесплатны только на вид. Замер на gold-200 (fts-only, одна и та же база,
один инстанс, меняется только `layers`): при `budget=400`/`limit=5` с квотами
**97** попаданий из 220 при MRR 0.217, без них **139** при 0.339; при
`budget=800`/`limit=8` — 137/0.234 против **170**/0.368. Запись, идеально
совпавшая с запросом, уезжает вниз, потому что её слой выбрал свою долю, а
слот занял `constraint` с низким совпадением. Поэтому дефолт — `search`, а
`context` включают явно, когда нужен обзор, а не точечный ответ.
(`docs/research/measurement-traps.md`, §4.5.)

В режиме `context` квоты такие:

| слой | что попадает | кэп на 800 | `crop_limit` |
|---|---|---|---|
| L0 | `pinned` или `kind` ∈ {constraint, decision} | 270 | 250 |
| L1 | моложе 14 дней **или** `hits > 0` | 330 | 220 |
| L2 | архив: старше 14 дней и без обращений | 140 | 180 |
| L3 | протухшее (`expires_at`) и просроченная ревизия | 60 | 120 |

Невыбранный остаток течёт вниз по одному шагу: пустой L0 отдаёт свои 270 в L1,
пустой L3 — 60 в L1. При `budget < 600` L3 выключается и его доля уходит в L1,
при `budget < 240` остаются только L0/L1. Внутри L0 `per_topic` поднимается до 3:
три ограничения одной темы — это разные правила, а не дубли.

`layer` — куда попала запись, `crop_limit` — по какой границе её резали
(`cropped` остался булевым «текст короче исходного», старые потребители читают
его как раньше), `age_days` — возраст от `valid_from`.

`base_score` — тот же RRF до веса приоритета. `score` минус `base_score` это
надбавка за приоритет: видно, запись выиграла релевантностью или тем, что она
`constraint`.

В ответе есть `layers` по слоям: `cap` — квота слоя с перетоком, `base` —
номинальная доля без перетока, `used` — **токены**, потраченные этим слоем, `n` —
сколько записей он дал. `used` в токенах, а не в штуках: иначе значение `270`
читается как «270 записей». `used: 0` при непустом `cap` значит «слой упёрся в
`limit`» или «кандидатов не было» — различает `n`; выкинутые кэпом записи
считает `dropped.layer`. Сумма `used` по слоям равна `tokens_est`.

В режиме `context` слой ограничен ещё и числом записей (`L0` 3, `L1` 4, `L2` 2,
`L3` 1): по токенам в L0 влезло бы двадцать коротких правил, а в ответе читаются
три. Поэтому `used < cap` при `n == 3` — это норма, а не переток.

Кэп слоя считается по тратам самого слоя, поэтому L1 получает свои 330 токенов
(плюс доля пустого L3) целиком, а не «что осталось после правил». Строка в `context` помечена слоем и
возрастом — `⟨L0·12d⟩`: LLM-потребитель читает строки, а не JSON, и без маркера
не отличает правило от архивной записи.

Пул кандидатов — не меньше 60 записей на канал (`CONTEXTD_POOL_MIN`), а не
`limit*3`, как было изначально: при `limit=8` прежние 24 строки упирали
`recall@10` в размер пула. 200 не оправдалось: 15/60/200 дают на gold-200
144/138/139 попаданий (шум), а p90 растёт с 4010 до 4686 мс — см.
`docs/research/pool-and-channels.md`.

Частые термы из `MATCH` выкидываются только при `CONTEXTD_DF_MAX > 0` (доля
документов, где терм встречается; по умолчанию `0` — выключено, и на базе
меньше `DF_MIN = 500` записей не включается само). Замер на 110 248: при
`0.10` латентность падает вдвое-втрое (med 2308 → 1102 мс, p90 3750 → 1219), а
попадания на техническом наборе не растут (127 → 125 при fts-only, 106 → 99 на
дефолтных весах). Поэтому дефолт — выключено: это ручка под слабое железо, а
не улучшение качества.

Префиксное совпадение (`"слово"*` плюс усечённая основа) включается флагом
`CONTEXTD_FTS_PREFIX` и по умолчанию включено — так работает прод. Замер на
одной базе и пуле 200: с префиксом 140 попаданий при MRR 0.341, с точными
словоформами 140 при 0.299, но вдвое быстрее (med 278 против 559 мс,
p90 338 против 714). По кейсам это обмен 15 на 15: точные формы возвращают
`state.json`/`PROPFIND`, `Toolset`/`Interactive`, `whose`-ошибки в
`windows-host-config`, зато теряют другие. `CONTEXTD_FTS_PREFIX=0` — выбор в
пользу скорости при той же полноте.

`dropped` — сколько кандидатов дошло до сортировки (`cands`) и сколько выкинул
каждый ограничитель: `dup` — почти-дубли, `topic` — `per_topic`, `layer` — квота
слоя в режиме `context` (в `search` всегда 0), `budget` — общий бюджет ответа.
Кандидат считается один раз: добор до `limit` лимит на тему снимает (иначе
второй проход не находит ничего, кроме уже взятых), но отброшенных заново не
пересчитывает. `temporal_w` в ответе — фактический
вес свежести: env не проходит валидацию FastAPI, поэтому он клампится в 0–0.08, и
клиент видит применённое значение, а не то, что кто-то вписал в юнит. Если нужного факта нет, а `cands` большой — проблема в
фильтрах выдачи или в отборе, а не в «поиск не работает»; диагностика — `docs/retrieval.md`.

`valid_from` / `invalid_at` / `superseded_by` в выдаче — это не украшение: по ним
видно, что факт был верен на дату и чем его заменили. `stale: true` значит
«`review_after` прошёл» — запись ещё правдоподобна, но просит человеческого
взгляда. `duplicate_count` — сколько раз то же утверждение приезжало повторно
(признак важности и кандидат на будущее затухание). `revision_count` — какая это
версия: 0 — исходная, 1 — первая правка, 2 — вторая.

## POST /recall_hook

То, что дёргает shell-хук агента. Тело:

```json
{"q": "текст сообщения пользователя", "limit": 4, "budget": 350,
 "min_score": 0.0405, "max_chars": 900, "stem_boost": 0.02}
```

| Поле | По умолчанию | Смысл |
|---|---|---|
| `q` | `""` | запрос; короче 8 символов — сразу пустой ответ |
| `limit` | 4 | сколько строк памяти максимум |
| `budget` | 350 | внутренний бюджет recall (×3) |
| `min_score` | 0.0405 | нижняя отсечка RRF-скора (при `RRF_K=18`; раньше при 60 было 0.015) |
| `max_chars` | 900 | общий размер блока; строки режутся до `max_chars/limit`, **кроме чата** — он приходит уже обрезанным своим лимитом |
| `stem_boost` | 0.02 | прибавка за каждое совпадение основ |

```json
{"context": "Память (найдено по запросу, может быть нерелевантно):\n- [print/petg] сопло 240 …",
 "n": 3, "dropped": 1}
```

Пустой `context` — нормальный ответ: хук молчит и ход идёт без памяти. Причина
`reason: short` / `no-stems` говорит, на каком шаге отвалилось.

## GET /history

История версий файла-источника, как `git log` для памяти.

```
GET /history?path=C:/skills/x/SKILL.md&limit=20
```

```json
{"ok": true, "path": "...", "live": {"id": 15, "hash": "abc…", "status": "live", ...},
 "rollback_marker": "",
 "versions": [{"id": 15, "hash": "abc…", "created_at": "...", "status": "live",
               "prev_id": 12, "note": "", "chunks_live": 12, "chunks_total": 12}]}
```

Версии хранятся в `source_version`, состав каждой — в `version_chunk`.
`status`: `live` | `superseded`. `note` = `rollback к версии N` у откатов.

## GET /version

Содержимое версии: «что говорил файл на эту дату».

```
GET /version?path=C:/skills/x/SKILL.md&id=12
GET /version?path=C:/skills/x/SKILL.md&as_of=2026-12-01T00:00:00+00:00
```

Ответ: `{version, text, n_chunks, source_lines: {first, last}, note}`.
`text` — реконструкция по чанкам памяти в порядке `source_line`; это не
побайтовая копия файла (пробелы и заголовки могут отличаться), поэтому рядом
отдаётся диапазон строк и пометка в `note`. Для точного сравнения — `GET /diff`.

## GET /diff

Дифф двух версий файла: что исчезло и что появилось между ними.

```
GET /diff?path=C:/skills/x/SKILL.md&from_id=12&to_id=15&context_lines=2
GET /diff?path=C:/skills/x/SKILL.md&from_as_of=2026-12-01&to_as_of=2026-12-10
```

Версии можно задать id или датой (берётся версия, живая на эту дату).
Ответ: `{from, to, added, removed, lines: [унифицированный дифф]}`.

## POST /rollback

Откатить память по файлу на прежнюю версию (диск не трогаем).

```
POST /rollback?path=C:/skills/x/SKILL.md&to_id=12
POST /rollback?path=C:/skills/x/SKILL.md&as_of=2026-12-01T00:00:00+00:00
```

Восстанавливает живые чанки версии, гасит текущие, пишет новую версию с
`note: rollback к версии N` и ставит метку `rollback:<path>` = хеш откаченной
версии. Публикация файла с этим хешем подавляется (`{"suppressed": true}`),
пока содержимое файла не изменится — иначе индексатор через минуту вернул бы
всё назад. Ответ: `{restored, superseded, version_id, hash, note}`.

## GET /doctor

Проверка целостности памяти: один список «что не так и чем лечить».

```json
{"ok": true, "healthy": false,
 "checks": [{"name": "facts_keys", "ok": false, "critical": true,
             "detail": "фактов 100, ключей 99",
             "hint": "ключи теряются при удалении мимо API: POST /reindex?force=true"}]}
```

Проверки: `facts_keys`, `facts_fts`, `hash_orphans`, `entity_orphans`,
`vec_orphans`, `embeddings`, `versions`, `dup_text`, `queue` (критичные) и
`review`, `size` (информационные). `healthy` = все критичные `ok`.

## POST /verify

Итог перепроверки старой записи (см. `review_after`/`stale`).

```json
{"ids": [12345, 12346], "action": "confirm", "note": "проверил, всё так"}
```

- `action: confirm` — актуально: `verified_at = сейчас`, `review_after`
  пересчитан от текущего момента по типу записи (30/60/180 дней),
  `hits`/`pinned` не трогаются;
- `action: outdated` — больше не правда: запись гаснет (`invalid_at`), но
  остаётся в истории и видна через `as_of`/`include_superseded`.

Ответ: `{"ok": true, "action": "confirm", "updated": 2}`.

## POST /source/verify

Подтвердить живые факты файла, если хеш его содержимого совпал.

```
POST /source/verify?path=C:/skills/x/SKILL.md&hash=<sha256 файла>
```

Индексатор на машине с файлами сам вызывает это для неизменённых файлов:
файл не менялся → все его чанки подтверждены, срок ревью сброшен без хода
агента. Если хеш другой — подтверждаются только записи с совпавшей версией,
остальные остаются на ручную проверку (`mismatched`).

Ответ: `{"ok": true, "path": "...", "hash": "...", "confirmed": 12, "mismatched": 0}`.

## GET /consolidation

Журнал решений консолидации: что слилось, что погасло как старая версия, что
связано как противоречие. Без него «память сама себя убрала» не проверить.

```
GET /consolidation?limit=50&action=semantic-duplicate
```

## POST /maintenance/run

Запустить фоновый проход вручную. `dry_run=true` — только посчитать.

```json
{"ok": true, "dry_run": false,
 "actions": {"merged": 0, "expired": 12, "hash_orphans_removed": 0,
             "entity_orphans_removed": 0, "links_cleaned": 0,
             "fts_rebuilt": 0, "pairs_checked": 467}}
```

Проход сливает дубли по смыслу, гасит протухшее (`expires_at`), чистит сирот
`fact_hash`/`fact_entity`/`fact_link` и пересобирает FTS при расхождении.

## GET /maintenance

Последние проходы из `maintenance_log` + `every_seconds` и `next_run_in`.
Пусто, если `CONTEXTD_MAINTENANCE_EVERY=0` (проход выключен).

## POST /link

Ручная связь. `kind`: `related`, `supersedes`, `contradicts`, `duplicate_of`,
`manual`.

```json
{"src_id": 100, "dst_id": 200, "kind": "manual", "note": "проверил"}
```

## DELETE /link?id=

Мягко убрать связь (`invalid_at`), история остаётся.

## GET /links?id=

Все связи записи в обе стороны с превью соседа и направлением (`out`/`in`).

## GET /related?id=

«Через что связано»: соседи с `link_kind`, `confidence` и текстом.

## GET /conflicts

Карточки конфликтов из `fact_conflict`. Параметры `limit` (1…200) и
`status=open|resolved|dismissed|all` (по умолчанию `open`; открытые пары с уже
погашенным фактом в текущую выдачу не попадают). Ответ:
`items[{id, link_id, status, source, confidence, note, resolution,
resolution_note, created_at, updated_at, resolved_at, a:{id,topic,kind,text,
invalid_at}, b:{…}}]`. `link_id` сохранён для совместимости; `id` — id
карточки для решения.

## POST /conflicts/{id}/resolve

Тело `{"action": "keep_a|keep_b|both|dismiss", "note": "…"}`.
`keep_a`/`keep_b` мягко погашают проигравшего (`invalid_at`,
`superseded_by=победитель`) и добавляют связь `supersedes`; `both` оставляет
оба факта; `dismiss` закрывает карточку без изменения фактов. Повторное
решение по закрытой карточке — `409`, неизвестное действие — `400`. Решение
пишется в `/consolidation` (`conflict-resolve`). Подробности и гарантии —
[graph-llm.md](graph-llm.md).

## Граф знаний

Все эндпоинты требуют токен; обходы ограничены 1…4 шагами. Полное описание
модели и примеров — [graph-llm.md](graph-llm.md).

| Эндпоинт | Параметры/тело | Ответ/смысл |
|---|---|---|
| `GET /graph/search` | `q`, `kind`, `limit` | Узлы по имени/ключу с `degree` |
| `GET /graph/node/{id}` | `limit` | Узел, факт (для fact-узла), входящие/исходящие рёбра с соседями |
| `GET /graph/neighbors` | `id`, `hops=1`, `limit=50`, `directed=false`, `relation` | BFS-соседи с `distance`, `via_node`, `via_edge_kind`, `via_confidence` |
| `GET /graph/path` | `src`, `dst`, `max_hops=4`, `directed=false`, `relation` | `found`, `distance`, `node_ids`, `edges`, `nodes` |
| `GET /graph/facts` | `id`, `limit`, `include_invalid` | Факты, связанные с узлом |
| `GET /graph/stats` | — | Узлы/рёбра по типам, `pending_facts`, `open_conflicts` |
| `POST /graph/backfill` | `max_batches=5` | Идемпотентный backfill, `{indexed,batches,left,links}` |
| `POST /graph/node` | `{name, kind}` | Создать/обновить сущностный узел |
| `POST /graph/edge` | `{src, dst, kind, confidence, evidence}` | Ребро; `src`/`dst` — имя или `fact:<id>`; между фактами зеркалится в `fact_link` |
| `DELETE /graph/edge?id=` | — | Мягко снять ребро (`invalid_at`); зеркальный `fact_link` тоже |

Типы рёбер: `related`, `supports`, `contradicts`, `supersedes`, `duplicate_of`,
`depends_on`, `part_of`, `causes`, `derived_from`, `manual` (и
автогенерируемый `mentions`). `GET /recall` принимает `graph_w` и `graph_hops`
(см. выше); по умолчанию графовый канал выключен.

## LLM-консолидация

LLM выключена без `CONTEXTD_LLM_URL` + `CONTEXTD_LLM_MODEL`; тогда
`/llm/consolidate` и `/llm/dream` возвращают `503`. Полный контракт, env,
ADD/UPDATE/DELETE/NOOP, Dream и гарантии — [graph-llm.md](graph-llm.md).

| Эндпоинт | Параметры/тело | Ответ/смысл |
|---|---|---|
| `GET /llm/status` | — | `enabled`, `auto`, модель, очередь, последнее задание; без ключа/URL |
| `GET /llm/jobs` | `limit`, `state`, `kind` | История заданий с разобранным `result` (аудит) |
| `POST /llm/consolidate` | `fact_id`, `dry_run=false` | Решение по одному факту; `dry_run=true` только план, без изменений/задания |
| `POST /llm/dream` | `dry_run=false` | Один Dream-проход по очередной теме; `dry_run=true` только предложения |

Автоматическая очередь: при включённой LLM и `CONTEXTD_LLM_AUTO=1`
`/remember`, `/remember_bulk` и ingest ставят `consolidate`-задание для
подходящих действий/типов. Worker выполняет задания последовательно, при
ошибке делает retry с backoff (5, 10, 20… до 300 с, не более
`CONTEXTD_LLM_MAX_ATTEMPTS`), состояние и `result` видны в `/llm/jobs`.
`DELETE`/`UPDATE` — только мягкое погашение (`invalid_at`), без физического
удаления; `DELETE` гасит только новую запись, а `UPDATE` требует живых
`target_ids` из кандидатов и `confidence >= CONTEXTD_LLM_MIN_CONF`.
Dream создаёт выводы только с ≥2 свидетельствами и не переписывает старые
факты; конфликты от LLM всегда остаются открытыми для решения человеком.

## GET /stale

Живые записи, у которых срок перепроверки прошёл: `?limit=50&topic=infra/`.

```json
{"ok": true, "count": 2, "total_due": 4312, "now": "2026-12-10T17:00:00+00:00",
 "items": [{"id": 12345, "topic": "infra", "kind": "fact",
            "text": "…", "verified_at": "2026-01-05T10:00:00+00:00",
            "review_after": "2026-11-30T10:00:00+00:00",
            "source_path": "", "source_hash": ""}]}
```

## POST /expire

Проставить срок следовым записям задним числом. Не удаление: у записи
появляется `expires_at`, и дальше её не видно в выдаче, но `include_expired`,
`/source` и сам `sqlite3` её вернут.

| Параметр | По умолчанию | Что делает |
|---|---|---|
| `kinds` | `reasoning,tool,code` | классы через запятую; других `expire` не трогает |
| `days` | 7 | старше какого возраста считать просроченным |
| `limit` | 50000 | сколько записей за один вызов (1…1 000 000) |
| `dry_run` | **true** | только посчитать и показать первые 20 id |

Ответ: `{ok, dry_run, kinds, days, cutoff, would_expire | expired, sample}`.
`dry_run=true` даёт `would_expire` и `sample`, `dry_run=false` — `expired`.
Закреплённые (`pinned`) не трогаются ни в каком режиме.

```bash
# сколько уйдёт в архив — ничего не пишется
curl -X POST "http://192.168.88.161:8090/expire?days=7" -H "X-Context-Token: $CTXD_TOKEN"

# применить
curl -X POST "http://192.168.88.161:8090/expire?days=7&dry_run=false" -H "X-Context-Token: $CTXD_TOKEN"
```

Почему не автоматом при миграции: простановка срока старым записям разом
гасит часть памяти, которую никто не просил трогать. TTL работает только для
новых записей при вставке; архив старых — отдельное решение и отдельный вызов.

## GET /episode

Соседи найденного чанка: что лежит рядом в том же источнике. Провенанс сам по
себе — метка в выдаче, а тут по нему можно пройти.

`GET /episode?id=<id>&limit=8&max_chars=250`

| Поле | По умолчанию | Смысл |
|---|---|---|
| `id` | — | id записи, вокруг которой смотрим |
| `limit` | 8 | сколько соседей вернуть (1–50) |
| `max_chars` | 250 | обрезка текста соседа, 60–8000 |

Привязка: сначала `episode_id`, если он есть; иначе `source_path`. Причина —
один файл может кормить несколько эпизодов (скил и его пересказ в сессии), и
привязка по файлу в такой паре даёт ложное родство.

```json
{"id": 4711, "episode_id": "skill:fdm-design-engineer",
 "source_path": "C:/skills/fdm-design-engineer/SKILL.md", "line": 120,
 "count": 3, "reason": "ok",
 "items": [{"id": 4708, "topic": "skill/fdm-design-engineer", "kind": "skill",
            "text": "…", "source_path": "C:/skills/fdm-design-engineer/SKILL.md",
            "source_line": 96, "created_at": "2026-11-30T09:12:44"}]}
```

Сортировка — по расстоянию до строки иглы (`abs(source_line - line)`), потом по
строке: оба соседа сверху и снизу, ближний первым. Формат намеренно беднее
`/recall` — это навигация по источнику, а не поиск: тут нет `score`, слоёв и
каналов.

`reason`:

* `ok` — соседи есть или их честно ноль;
* `no_episode` — у записи нет ни `episode_id`, ни `source_path` (ручная заметка).
  Соседей «по теме в целом» не подставляем: похожесть по теме — не родство.
* `404` — записи с таким `id` нет.

Протухшие (`expires_at` в прошлом) и погашенные (`invalid_at`) соседи не
попадают в ответ. Сама запись `id` в список не входит — она уже есть у клиента.

## GET /context

Всегда-включённый блок: `pinned=1` плюс свежее, уложенное в `budget` (по умолчанию
800). Используется, когда нужен «cheat sheet» в начале разговора, а не под запрос.

Параметры: `budget` (100–8000), `pinned_only` (bool). Ответ — `{"context": "- …", "items":[…], "tokens_est": N}`.

## GET /source

Все живые чанки одного файла по порядку строк — не поиск, а чтение источника.

`GET /source?path=C:/skills/fdm/SKILL.md&limit=200&max_chars=250`

| Поле | По умолчанию | Смысл |
|---|---|---|
| `path` | — | `source_path` целиком, 3–512 символов, точное совпадение |
| `limit` | 200 | максимум чанков (1–2000) |
| `max_chars` | 250 | обрезка текста, 60–8000 |

```json
{"path": "C:/skills/fdm/SKILL.md", "count": 2, "total_live": 2, "reason": "ok",
 "items": [{"id": 4708, "topic": "skill/fdm", "kind": "skill", "source_line": 10,
            "text": "…", "created_at": "2026-11-30T09:12:44"}]}
```

Сортировка — `source_line`: у индексатора строка чанка считается по исходнику до
склейки блоков, поэтому список читается как файл сверху вниз. `count` — сколько
отдано с учётом `limit`, `total_live` — сколько живых всего; расхождение значит,
что чанков больше `limit`. `reason`: `ok` или `not_indexed` (по этому пути ничего
нет — не путать с «файл есть, но пустой»). Протухшие и погашенные не отдаются.

## POST /source/version

Опубликовать новую версию файла. Тело — `{"items": [{...RememberIn}], "hash": "<sha>"}`,
путь — параметром: `POST /source/version?path=C:/skills/alpha/SKILL.md`.

Поведение:

| Что | Как |
|---|---|
| неизменённый чанк | upsert по `(topic, kind, text, source_path)` — тот же id, `hits`/`pinned` целы |
| изменившийся чанк | новая запись; `hits`/`pinned` переезжают от старой с той же `source_line` |
| пропавший чанк | старый гасится: `invalid_at`, `superseded_by` на новую запись той же строки (если есть) |
| остальные файлы | не трогаются |

Ответ: `{"ok", "path", "hash", "version", "inserted", "updated", "superseded", "ids"}`.
Идемпотентно: повтор той же версии ничего не создаёт и не гасит. История остаётся
в базе — её видно через `as_of` и `include_superseded`, а `/source` отдаёт только
живую версию.

## POST /source/forget

Убрать из памяти все чанки файла: удалённый, переименованный, переехавший.

`POST /source/forget?path=C:/skills/old/SKILL.md&dry_run=false`

| Поле | По умолчанию | Смысл |
|---|---|---|
| `path` | — | `source_path`, точное совпадение |
| `dry_run` | `false` | только посчитать |

Удаление физическое, как у `/forget`, вместе со следами в `fact_vec`,
`fact_keys`, `fact_entity`: держать в памяти текст файла, которого нет,
значит отвечать про удалённый код как про живой. Возврат:
`{"ok": true, "path": "...", "deleted": 3}` или
`{"ok": true, "path": "...", "dry_run": true, "would_delete": 3}`.
Повторный вызов даёт `deleted: 0` — не ошибка.

## POST /pin

`?id=42&pinned=true` — ставит `pinned` и `priority=100`; `pinned=false` снимает
закрепление (приоритет остаётся, если не передан явно).

## POST /reindex

`?limit=100000` — считает эмбеддинги для фактов, у которых их нет, начиная с
наименьшего id. Долгий вызов на 9 тыс. записей: гонять в фоне и смотреть `/health`.
Ответ: `{"ok":true,"indexed":N,"total":M,"backend":"sqlite-vec"}`.

`?force=true` — полный пересчёт: удаляет все векторы, обновляет записанную
модель эмбеддера и считает заново с нуля. В обычном режиме следы хода
(`reasoning`/`tool`/`trace`, у них `embed=false`) пропускаются: векторов у них
нет по замыслу, и досчёт не должен их создавать. Нужен
после смены `CONTEXTD_EMBED_MODEL`/`_DIM`: пока расхождение не снято, обычный
`/reindex` отвечает `400` с текстом про смену эмбеддера — иначе в `fact_vec`
окажутся векторы из двух несовместимых пространств. `/health` показывает
`embed_model`, `embed_dim`, `embed_model_stored` и флаг `embed_mismatch`.

## POST /entity_backfill

`?batch=500&max_batches=0` — считает сущности у фактов, где их ещё не считали
(`ent_at IS NULL`). `batch` — размер транзакции, `max_batches=0` — до конца.
Ответ: `{"indexed":N,"batches":K,"left":0}`.

Идемпотентен: повторный вызов на свежей базе вернёт `indexed: 0, left: 0`.
Прогресс виден в `/health` через `entities_pending`. На 100 тыс. фактов это
десятки секунд (0,3 мс на факт), база в WAL — поиск на время бэкфилла не встаёт.

## DELETE /forget

`?id=42` — одна запись, `?topic=cad` — вся тема. Возвращает
`{"ok": true, "deleted": N}`. Факт, ключ и вектор удаляются вместе.

## POST /dedupe

`?apply=false` — только посчитать, `apply=true` — удалить. `garbage=true`
дополнительно сносит записи из вызовов тулов и оборванных ходов. `limit` —
сколько групп просматривать (по умолчанию 20 000).

```json
{"ok": true, "dry_run": true, "groups": 0, "would_delete": 0, "sample": []}
```

Группировка по нормализованному ключу, из группы остаётся самая длинная запись
(при равенстве — самая старая). Перед `apply=true` — бэкап базы: операция
необратимая и, как всякая массовая уборка, имеет право ошибиться.

## Понимание кода

Код — отдельное пространство имён (`code_repo`, `code_file`, `code_symbol`,
`code_edge`) внутри хранилища текущего тенанта. Все маршруты требуют токен;
GET — скоуп `read`, изменение — `write`. Полное описание языков, парсера,
форматов, безопасности и ограничений — [code.md](code.md).

| Метод и путь | Параметры / тело | Ответ |
|---|---|---|
| `POST /code/index` | `{repo, files:[{path,text}], prune=false, force=false}` | `{ok, repo, indexed, unchanged, removed, symbols, edges, resolved_edges, skipped, errors, totals}` |
| `GET /code/repos` | — | `{ok, items:[{name,description,created_at,updated_at,files,symbols,edges}]}` |
| `GET /code/status` | — | Языки, лимиты, счётчики по языкам и видам символов |
| `GET /code/outline` | `repo`, `path` (опционально) | С `path` — `{repo,path,language,line_count,content_hash,parse_error,symbols[]}`; без — `{repo,files[],symbols:[]}` |
| `GET /code/search` | `repo`, `q`, `kind` (опц.), `limit=20` (1..100) | `{ok,repo,query,count,items[{...symbol...,score}]}` |
| `GET /code/definition` | `repo`, `name`, `path` (опц.), `limit=10` (1..100) | `{ok,repo,name,count,items[]}` с `code` и `truncated` |
| `GET /code/symbol` | `repo`, `id` | `{ok,repo,symbol}` со сниппетом |
| `GET /code/references` | `repo`, `name` или `symbol_id`, `path` (опц.), `limit=50` | `{ok,repo,symbol,targets,count,items:[{edge_id,kind,line,path,language,from}]}` |
| `GET /code/callgraph` | `repo`, `symbol` или `symbol_id`, `path` (опц.), `direction=both`, `depth=2` | `{ok,repo,root,nodes,edges,direction,depth}` |
| `GET /code/impact` | `repo`, `symbol` или `symbol_id`, `path`, `depth=2`, `limit=100` | `{ok,repo,root,affected,count,depth}` |
| `GET /code/context` | `repo`, `q`, `budget=800` (120..4000) | `{ok,repo,query,context,items,tokens_est,budget}` |
| `DELETE /code/repo` | `?name=` | `{ok,repo,removed_files,removed_symbols,removed_edges}` |

Примеры:

```bash
curl -s -X POST "$ANAMNESIS_URL/code/index" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"repo":"demo","files":[{"path":"app.py","text":"def f():\n    return g()\n"}]}'
curl -sG "$ANAMNESIS_URL/code/definition" -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'repo=demo' --data-urlencode 'name=f'
curl -sG "$ANAMNESIS_URL/code/callgraph" -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'repo=demo' --data-urlencode 'symbol=f' --data-urlencode 'direction=both'
```

- `direction` callgraph: `callers`, `callees`, `both`; `depth` 1..4. `impact`
  идёт по обратным рёбрам `calls/inherits/implements/references`; у элементов
  есть `distance`, `direct`, `via_kind`, `via_symbol_id`.
- `references` ищет вхождения `calls/inherits/implements/references` в
  `code_edge` по резолвленному `dst_symbol_id`; для выбора конкретного
  омонима передайте `path` или `symbol_id`.
- `prune=true` удаляет файлы, которых нет в текущем пейлоаде. Секретные/
  игнорируемые пути и файлы сверх лимитов не индексируются; превышение
  `CODE_MAX_FILES`/`CODE_MAX_TOTAL_BYTES` даёт `413`. Опции:
  `CONTEXTD_CODE_MAX_FILE_BYTES=262144`, `CONTEXTD_CODE_MAX_FILES=2000`,
  `CONTEXTD_CODE_MAX_TOTAL_BYTES=16777216`.
- Неизвестный репозиторий/файл/символ — `404`; нет скоупа — `403`; неверный
  `ana_`-токен — `401`. MCP-инструменты: `code_index` и `code_navigate`
  (`repos|status|search|outline|definition|symbol|references|callgraph|impact|context`).

## Платформа: тенанты, токены и скоупы

Подробная модель — [platform.md](platform.md), командный режим —
[teamwork.md](teamwork.md). Legacy `CONTEXTD_TOKEN` — root/admin тенанта
`default`. Платформенные токены начинаются с `ana_`, в БД хранится только
sha256; открытый токен возвращается один раз при создании. Тенант запроса
определяется токеном; данные хранятся физически отдельно: SQLite-файл
`<TENANT_DIR>/<slug>.db` или PostgreSQL-схема `tenant_<slug>`. Профиль
человека — store `u_<profile>`, команда — store `t_<team>`; заголовок
`X-Context-Team: <team>` (алиас `X-Anamnesis-Team`) на время запроса выбирает
общий store команды. Без заголовка профильный токен работает с личным store.

| Метод и путь | Кто | Параметры / тело | Ответ |
|---|---|---|---|
| `GET /platform/whoami` | любой действующий токен | — | `{tenant,role,scopes,is_root,legacy,token_id,auth,profile,team,space,store,token_role,teams}` |
| `GET /platform/tenants` | root | — | `{ok,items:[{slug,name,status,created_at,updated_at}]}` |
| `POST /platform/tenants` | root | `{slug,name?}` | `{ok,slug,name,status,created_at,updated_at}`; `409` на дубликат |
| `PATCH /platform/tenants/{slug}` | root | `{name?,status?:active|disabled}` | Обновлённый тенант; `404` если нет |
| `POST /platform/tokens` | root или admin тенанта | `{tenant?,profile?,name?,role?:reader|editor|admin,scopes?,expires_at?}` | Метаданные + `token` (единственный раз); `profile` выбирает store профиля |
| `GET /platform/tokens` | root или admin тенанта | `tenant`, `include_revoked=false` | `{ok,items:[...]}`, без `token`/`token_hash`; админ тенанта видит только свой |
| `DELETE /platform/tokens/{id}` | root или admin тенанта | — | `{ok,id,tenant,revoked_at}`; мягкий отзыв, идемпотентно |
| `POST /platform/teams` | root | `{slug,name?}` | `{ok,slug,name,status,tenant,created_at,updated_at}`; `409` на дубликат |
| `GET /platform/teams` | root; профиль с admin-скоупом | — | `{ok,items:[...]}`; root видит все, профиль — свои команды с `role` |
| `GET /platform/teams/{slug}` | root или team-admin | — | `{ok,slug,name,status,tenant,...,role}` |
| `PATCH /platform/teams/{slug}` | root | `{name?,status?:active|disabled}` | Обновлённая команда; store-тенант синхронизируется |
| `POST /platform/profiles` | root | `{slug,name?,team?,role?:reader|editor|admin}` | `{ok,...,membership}`; создаёт личный store `u_<slug>` |
| `GET /platform/profiles` | root | — | `{ok,items:[{slug,name,status,tenant,...}]}` |
| `PATCH /platform/profiles/{slug}` | root | `{name?,status?:active|disabled}` | Обновлённый профиль; store-тенант синхронизируется |
| `GET /platform/teams/{team}/members` | root или team-admin | — | `{ok,team,items:[{team,profile,role,name,profile_status,...}]}` |
| `POST /platform/teams/{team}/members` | root или team-admin | `{profile,role?:reader|editor|admin}` | `{ok,team,profile,role,...}`; `409` если уже участник |
| `PATCH /platform/teams/{team}/members/{profile}` | root или team-admin | `{role}` | Обновлённое членство |
| `DELETE /platform/teams/{team}/members/{profile}` | root или team-admin | — | `{ok,team,profile,deleted:true}`; профиль и его store остаются |

- `scopes` — непустое подмножество скоупов роли; `expires_at` — ISO-8601 в
  будущем; роль можно сузить только вниз. Неизвестный `ana_`, отозванный,
  просроченный токен или токен отключённого тенанта → `401`; нехватка
  скоупа/root → `403`.
- Root-only: список/создание/изменение тенантов, выпуск/просмотр/отзыв токенов
  другого тенанта. `admin` тенанта управляет только его токенами и не может
  стать root. `whoami` доступен с любым действующим токеном.
- В команде роль участника (`reader`/`editor`/`admin`) пересекается со
  скоупами токена; `X-Context-Team` с неизвестной командой → `404`, без
  membership/для отключённой команды → `403`, недопустимый заголовок → `400`.
  Root может открыть любую активную команду без membership; обычный admin-токен
  — нет. Создание команд/профилей и `PATCH /platform/teams/*` — root-only;
  участниками управляет root или team-admin (`admin` в токене и в команде).
- Административные маршруты (`/reindex`, `/dedupe`, `/doctor`,
  `/maintenance/run`, `/source/forget`, `/llm/consolidate`, `/llm/dream`,
  `/memfs/import`)
  требуют `admin`; `/recall_hook` — `read`; остальные GET — `read`, POST/
  PATCH/DELETE изменяющие — `write`.
- Фоновые воркеры (очередь `/ingest`, LLM, maintenance, graph backfill)
  обходят активных тенантов; действия с токеном тенанта выполняются только в
  его хранилище. Коннекторы/SDK см. [sdk/README.md](../sdk/README.md).

## Профиль и таймлайн

Полный контракт, гранулярности, курсоры и семантику PATCH —
[profile-timeline.md](profile-timeline.md). Коротко:

| Метод и путь | Параметры / тело | Ответ |
|---|---|---|
| `POST /profile/slot` | `{topic, sub_topic, value, kind?, confidence?, source?, source_fact_id?}` | `{ok, action: inserted\|updated\|unchanged, slot}` |
| `GET /profile/slot` | `topic`, `sub_topic` | `{ok, slot}` или 404 |
| `GET /profile` | `topic?`, `topic_prefix?`, `kind?`, `limit?` (1…500), `cursor?`, `order?` | `{ok, count, order, has_more, next_cursor, items}` |
| `DELETE /profile/slot` | `topic`, `sub_topic` | `{ok, deleted: 0\|1}` |
| `DELETE /profile` | `topic=` или `all=true` | `{ok, deleted}`; иначе 400 |
| `POST /timeline` | `{occurred_at, title, detail?, granularity?, source?, topic?, fact_ids?, dedupe_key?}` | `{ok, action: inserted\|duplicate, id, event}` |
| `GET /timeline` | `from?`, `to?`, `q?`, `source?`, `topic?`, `topic_prefix?`, `fact_id?`, `limit?` (1…200), `cursor?`, `order?` | `{ok, count, order, has_more, next_cursor, items}` |
| `GET /timeline/event` | `id` | `{ok, event, facts}` или 404 |
| `PATCH /timeline/event` | `id` + только изменяемые поля | `{ok, changed, action, event}`; конфликт `dedupe_key` → 409 |
| `DELETE /timeline/event` | `id` | `{ok, deleted: 0\|1}` |

Слоты и события не попадают в `facts`/`/recall`, не требуют эмбеддингов и не
протухают. Менять их — scope `write`, читать — `read`. MCP-инструменты
`memory_profile` и `memory_timeline`; SDK-методы `profile_slot_*`,
`profile_list`, `profile_clear`, `timeline_*` (Python и JS).

## MemFS

Полный контракт, формат markdown, факты-индекс, импорт/экспорт и границы —
[memfs.md](memfs.md). Коротко:

| Метод и путь | Параметры / тело | Ответ |
|---|---|---|
| `GET /memfs/tree` | `prefix?`, `include?` (`docs,service,inbox,sources,streams,all`), `limit?`, `offset?` | `{ok, count, total, limit, offset, commit, tree_hash, items}` |
| `GET /memfs/file` | `path`, `rev?` | `{ok, path, content, content_hash, rev, …}` или 404 |
| `PUT /memfs/file` | `path` + `{content, base_rev?, force?, message?}` | `{ok, action: created\|updated\|unchanged, rev, content_hash, content, blocks, commit_id, tree_hash}` |
| `DELETE /memfs/file` | `path`, `base_rev?`, `force?`, `message?` | `{ok, action, deleted: 0\|1, rev?}` |
| `GET /memfs/history` | `path`, `limit?`, `offset?` | `{ok, path, current_rev, status, total, items}` |
| `GET /memfs/diff` | `path`, `from_rev?`, `to_rev?`, `context_lines?` | `{ok, path, from_rev, to_rev, changed, diff, added, removed}` |
| `POST /memfs/rollback` | `path` + `{to_rev, base_rev?, force?, message?}` | `{ok, action, path, rev, to_rev, content_hash, commit_id, tree_hash}` |
| `GET /memfs/search` | `q`, `path?`, `limit?` (1…100) | `{ok, query, count, items:[{path, block_id, fact_id, kind, tags, text, snippet}]}` |
| `GET /memfs/export` | `format?` (json по умолчанию), `scope?` (docs по умолчанию) | JSON-объект или бинарный ответ с `X-Memfs-Commit` / `X-Memfs-Tree-Hash` |
| `POST /memfs/import` | JSON `{files, mode?, base_commit?, force?, dry_run?, message?}` или zip/tar body | `{ok, mode, changed, changes, ignored, action, …}` |

`PUT`/`DELETE`/`rollback` для существующего файла без `base_rev` отвечают 400
`base_rev_required`; при несовпадении — 409 `rev_conflict` с `current_rev` и
`current_hash`. Импорт — `admin` (как `/reindex`/`/dedupe`). MCP — инструмент
`memory_fs`; SDK — `memfs_*`; CLI — `scripts/ctx_memfs.py`.
