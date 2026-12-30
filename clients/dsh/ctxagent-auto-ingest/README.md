# Anamnesis × DeepSeek Harness: автозапись ответов

Host-плагин DSH, который после **завершённого ответа агента** сохраняет новые
реплики сессии в память Anamnesis через `POST /ingest`. Таймера и опроса нет.
Плагин работает вместе с обычным recall-хуком: до хода можно запросить
`/recall_hook`, после завершённого хода — отправить новые сообщения в `/ingest`.

Готовый код: [`index.js`](index.js) (событийный триггер), [`ingest/dsh_sessions.py`](ingest/dsh_sessions.py)
(инкрементальный индексатор), [`docs/DETAIL.md`](docs/DETAIL.md) (подробности).
Как сделать аналог для другого клиента — в
[`docs/api.md`](../../../docs/api.md#клиентский-плагин-запись-после-завершения-ответа).

## Установка

1. Поставьте Python-зависимость индексатора (Python 3.10+):

   ```bash
   python -m pip install -r clients/dsh/ctxagent-auto-ingest/ingest/requirements.txt
   ```

   Зависимость одна — `zstandard`.

2. Укажите Anamnesis в окружении или в `~/.anamnesis.env`:

   ```dotenv
   ANAMNESIS_URL=http://127.0.0.1:8090
   ANAMNESIS_TOKEN=<токен>
   ```

   Токен не хранится в репозитории и не выводится в логи. Для удалённого
   сервера используйте TLS-reverse-proxy или VPN.

3. Установите каталог `clients/dsh/ctxagent-auto-ingest` как локальный бандл
   DSH (**Plugins → Add plugin**). В профиле появится строка
   `ctxagent-auto-ingest`; после применения бандла новые завершённые ответы
   начнут сохраняться.

4. Проверьте:

   ```powershell
   node --test clients/dsh/ctxagent-auto-ingest/test/auto-ingest.test.mjs
   python clients/dsh/ctxagent-auto-ingest/ingest/dsh_sessions.py --dry
   ```

После следующего завершённого ответа в журнале лаунчера (см. «Куда пишет
служебные файлы» ниже) появится `start … rc=0`. Уже накопленную историю DSH
можно один раз залить вручную:

```bash
python clients/dsh/ctxagent-auto-ingest/ingest/dsh_sessions.py
```

## Что происходит

- Плагин слушает `session/event` и реагирует только на `turn/end` с
  `reason.kind = 'completed'`.
- `assistant/message` внутри шага, `tool/result`, `turn/start`, прерванный или
  ошибочный ход, а также сессии субагентов (`delegationDepth > 0`) запись не
  запускают.
- Одновременно работает один индексатор; если во время его работы завершился
  ещё один ход, после выхода выполняется ровно один дополнительный прогон.
- Индексатор читает `~/.dsh/sessions/**/session.v4.jsonl.zstd`, берёт события
  после водяного знака `dsh_sessions.state.json`, режет текст на чанки,
  редактирует секреты и отправляет пачки в `/ingest` с
  `episode_id = id сессии`, `topic = dsh/chat/<YYYY-MM>`, `kind = chat`.
- `agent_id` и `metadata` добавляются к элементам `/ingest` только при явной
  настройке (`agentId`/`metadata` в конфиге плагина, `--agent-id`/`--metadata`
  или `ANAMNESIS_DSH_AGENT_ID`/`ANAMNESIS_DSH_METADATA`). Без них payload
  прежний. `agent_id` — slug, `metadata` — плоский JSON-объект; ошибка
  серверной валидации значения (`422`) не сдвигает водяной знак, а битый
  JSON в `--metadata` останавливает ручной запуск до отправки.
- Водяной знак сдвигается только после HTTP 2xx и `ok: true`. Ошибка сети
  оставляет курсор на месте; следующий завершённый ход повторит отправку.
- В `/ingest` свежие записи идут с `priority=31` (обычный `chat` — 30), чтобы
  во время большого исторического backfill они не стояли в конце очереди.

## Настройки плагина

| Параметр | По умолчанию | Смысл |
|---|---|---|
| `enabled` | `true` | выключить автозапись без удаления бандла |
| `runCmd` | `ingest/run.cmd` (Windows) или `ingest/run.sh` | свой лаунчер; относительный путь считается от каталога плагина |
| `agentId` | пусто | логическая область `agent_id` для записей; необязательно; алиас `agent_id` |
| `metadata` | пусто | плоский JSON-объект (или JSON-строка) со scalar-значениями; необязательно |

Пример строки конфигурации — в [`cordis.patch.yml`](cordis.patch.yml); поля
области можно добавить так:

```yaml
- insert:
    - id: ctxagent-auto-ingest
      name: '@anamnesis/ctxagent-auto-ingest'
      config:
        enabled: true
        agentId: planner
        metadata:
          env: prod
```

`metadata` можно задать и строкой: `metadata: '{"env":"prod"}'`. Объект
передаётся индексатору как JSON в `ANAMNESIS_DSH_METADATA`; строка — как есть.
`agentId` уходит в `ANAMNESIS_DSH_AGENT_ID`. Пустое значение не задаёт область.

Переменные индексатора: `ANAMNESIS_URL`, `ANAMNESIS_TOKEN` (также понимаются
`CTXD_URL`/`CTXD_TOKEN`), `ANAMNESIS_DSH_SESSIONS_DIR`,
`ANAMNESIS_DSH_STATE_DIR`, `ANAMNESIS_DSH_PYTHON`, `ANAMNESIS_DSH_PRIORITY`,
`ANAMNESIS_DSH_EMBED=0`, `ANAMNESIS_DSH_AGENT_ID` и
`ANAMNESIS_DSH_METADATA` (плоский JSON-объект). Все они описаны в
[`docs/DETAIL.md`](docs/DETAIL.md).

При ручном запуске область задают флаги `--agent-id` и `--metadata`; приоритет
CLI выше env. `episode_id` индексатор уже передаёт как id DSH-сессии.

## Куда пишет служебные файлы

По умолчанию вне репозитория:

- Windows: `%LOCALAPPDATA%\Anamnesis\dsh-ingest`;
- Linux/macOS: `${XDG_STATE_HOME:-~/.local/state}/Anamnesis/dsh-ingest`.

Там лежат `dsh_sessions.state.json`, `dsh_sessions.log` (лаунчер) и
`dsh_sessions.err.log` (ошибки HTTP/чтения). Каталог можно переопределить
`ANAMNESIS_DSH_STATE_DIR`. Не коммитьте state и логи.

## Ограничения

- Это эвристическая фильтрация секретов, а не гарантия. Не отправляйте в
  Anamnesis то, что нельзя хранить на сервере.
- Формат DSH-сессий (`session.v4.jsonl.zstd`) может меняться между версиями
  DSH; при обновлении проверьте `python …/dsh_sessions.py --dry`.
- Без эмбеддера записи доступны лексическому поиску; векторный поиск
  включается на стороне Anamnesis.
- Плагин — клиентская интеграция, а не часть сервера. Сервер не имеет доступа
  к файлам клиента.
