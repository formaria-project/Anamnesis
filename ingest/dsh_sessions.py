#!/usr/bin/env python3
"""Индекс истории чатов DSH (DeepSeek Harness) в память contextd.

Зачем. История Hermes в память попадает (`sessions_index.py`), а разговоры с DSH —
нет: агент при следующем заходе не помнит, что вы уже решали. Этот индексер
читает сессии DSH и кладёт реплики в ту же память, с тем же провенансом, что и
остальные источники.

Откуда. `~/.dsh/sessions/<workspace>/session-*/session.v4.jsonl.zstd` — поток
zstd-кадров, в каждом строка JSON-события. Берём `user/message` и текстовые
блоки `assistant/message`; рассуждения и вывод инструментов — только по флагу
`--traces` (они не нужны поиску и раздувают базу).

Инкремент. В `dsh_sessions.state.json` на каждую сессию хранится номер уже
разобранного события. Файл только дописывается, индексы старых событий не
меняются, поэтому водяной знак стабилен; если файл стал короче — сессия
перечитывается заново.

Запуск:
    python dsh_sessions.py [--dry] [--limit N] [--traces] [--include-subagents]
                           [--since YYYY-MM-DD]

Требует `zstandard` (pip install zstandard) и `CTXD_TOKEN` в `~/.hermes_srv_ai.env`.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

import zstandard as zstd

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import sessions_index as sx  # noqa: E402  (redact, sha, chunk_text через si)

SESSIONS = os.path.expanduser("~/.dsh/sessions")
STATE = os.path.join(BASE, "dsh_sessions.state.json")
ERRLOG = os.path.join(BASE, "dsh_sessions.err.log")
SOURCE = "dsh-chat-index"
BATCH = 100
MIN_MSG = 40
SESSION_PREFIX = "session-"

MAGIC_COMPACTION = ("[CONTEXT COMPACTION", "[IMPORTANT:", "[INTERNAL NOTIFICATION",
                    "[OUT-OF-BAND", "[SYSTEM:")


def read_events(path: str) -> list[dict]:
    """Все события сессии: файл — поток zstd-кадров, читаем через stream_reader."""
    dctx = zstd.ZstdDecompressor()
    with open(path, "rb") as fh:
        raw = dctx.stream_reader(fh, read_across_frames=True).read()
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def text_of(message: dict) -> str:
    blocks = message.get("content") or []
    parts = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            # DSH иногда сериализует вставку как repr кортежа. Снимаем обёртку
            # по КАЖДОМУ блоку: в одном сообщении их может быть несколько, и
            # склеенный текст уже не совпадёт с шаблоном целиком.
            parts.append(unwrap_serialized(str(block.get("text") or "")))
    return "\n".join(part for part in parts if part.strip())


def month_of(event: dict, fallback_ms: int = 0) -> str:
    """Месяц по времени события; у заголовка сессии — по createdAt."""
    ts = event.get("time") or event.get("createdAt") or fallback_ms or 0
    try:
        return time.strftime("%Y-%m", time.gmtime(int(ts) / 1000.0)) if ts else "unknown"
    except (TypeError, ValueError, OSError):
        return "unknown"


# DSH вставляет в текстовые блоки расшифровку вызовов инструментов:
# "I'll start by reading… [tool_call] execute_code {…}". Это машинный лог, а не
# ответ, и в памяти он только засоряет выдачу.
TOOL_MARKERS = ("[tool_call]", "[tool_result]")


def is_tool_transcript(text: str) -> bool:
    return any(marker in (text or "") for marker in TOOL_MARKERS)


# DSH сериализует некоторые вставки как repr кортежа: "('текст', 203)".
# В памяти это лишняя обёртка и экранированные переводы строк — снимаем.
SERIALIZED_RX = re.compile(r"^\s*\(\s*(['\"])(?P<text>.*)\1\s*(?:,\s*\d+)?\s*\)\s*$", re.S)
ESCAPES = (("\\n", "\n"), ("\\t", "\t"), ("\\r", ""), ("\\'", "'"),
           ('\\"', '"'), ("\\\\", "\\"))


def unwrap_serialized(text: str) -> str:
    """Снять обёртку repr-кортежа и развернуть экранированные переводы строк."""
    match = SERIALIZED_RX.match(text or "")
    if match:
        text = match.group("text")
        for src, dst in ESCAPES:
            text = text.replace(src, dst)
    return text


def session_items(events: list[dict], start: int, traces: bool):
    """Реплики сессии начиная с события `start`. → (items, новый водяной знак)."""
    items: list = []
    header = events[0] if events else {}
    sid = str(header.get("id") or "")
    short = sid.replace(SESSION_PREFIX, "")[:18] or "dsh"
    header_ms = int(header.get("createdAt") or 0)
    for idx in range(start, len(events)):
        event = events[idx]
        kind = event.get("type")
        data = event.get("data") or {}
        if kind == "user/message":
            msg = data if "role" in data else (data.get("message") or {})
            role = "U"
        elif kind == "assistant/message":
            msg = data.get("message") or {}
            role = "A"
        else:
            continue
        text = sx.redact(text_of(msg)).strip()
        if not text or text.startswith(MAGIC_COMPACTION) or is_tool_transcript(text):
            continue
        month = month_of(event, header_ms)
        if role == "U":
            if len(text) < MIN_MSG:
                continue
            # chunk_text отдаёт (текст, номер строки): раньше кортеж целиком
            # попадал в f-строку, и в памяти оказывалось "U: ('…', 87)".
            for chunk, line in sx.si.chunk_text(text):
                items.append({
                    "text": f"U: {chunk}", "topic": f"dsh/chat/{month}", "kind": "chat",
                    "tags": f"{short} s{idx}", "source": SOURCE, "sha": sx.sha(f"U:{chunk}"),
                    "embed": True, "episode_id": sid, "source_line": int(line),
                })
        else:
            if traces:
                for block in (msg.get("content") or []):
                    if isinstance(block, dict) and block.get("type") == "reasoning":
                        think = sx.redact(str(block.get("text") or "")).strip()
                        if len(think) >= MIN_MSG:
                            items.append({
                                "text": think, "topic": f"dsh/reasoning/{month}",
                                "kind": "reasoning", "tags": f"{short} s{idx}",
                                "source": SOURCE, "sha": sx.sha(think), "embed": False,
                                "episode_id": sid,
                            })
            if len(text) < MIN_MSG:
                continue
            for chunk, line in sx.si.chunk_text(text):
                items.append({
                    "text": f"A: {chunk}", "topic": f"dsh/chat/{month}", "kind": "chat",
                    "tags": f"{short} s{idx}", "source": SOURCE, "sha": sx.sha(f"A:{chunk}"),
                    "embed": True, "episode_id": sid, "source_line": int(line),
                })
    uniq, seen = [], set()
    for item in items:
        if item["sha"] in seen:
            continue
        seen.add(item["sha"])
        uniq.append(item)
    return uniq, len(events)


def load_state() -> dict:
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"v": 1, "sessions": {}}


def save_state(state: dict) -> None:
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def session_files() -> list[str]:
    out = []
    for root, _dirs, files in os.walk(SESSIONS):
        for name in files:
            if name == "session.v4.jsonl.zstd":
                out.append(os.path.join(root, name))
    return sorted(out)


def main() -> int:
    args = set(sys.argv[1:])
    dry = "--dry" in args
    traces = "--traces" in args
    include_sub = "--include-subagents" in args
    limit = None
    since = None
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--limit" and i + 1 < len(argv):
            limit = int(argv[i + 1])
        if a == "--since" and i + 1 < len(argv):
            since = argv[i + 1]

    if not dry and not sx.si.TOKEN:
        print("нет CTXD_TOKEN в ~/.hermes_srv_ai.env")
        return 2

    state = load_state()
    files = session_files()
    todo = []
    for path in files:
        rec = state["sessions"].get(path) or {}
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        if rec.get("size") and size < rec["size"]:
            rec = {}  # файл переписан — читаем заново
        events = read_events(path)
        if not events:
            continue
        header = events[0]
        if not include_sub and int(header.get("delegationDepth") or 0) > 0:
            continue
        done = int(rec.get("events") or 0)
        if done >= len(events):
            continue
        if since:
            first_ts = events[done].get("time") or 0
            if first_ts and time.strftime("%Y-%m-%d", time.gmtime(first_ts / 1000.0)) < since:
                continue
        todo.append((path, events, done, size))
        if limit and len(todo) >= limit:
            break

    print(f"сессий всего: {len(files)}, к разбору: {len(todo)}, "
          f"в state: {len(state['sessions'])}")
    if dry:
        total = 0
        for path, events, done, size in todo[:10]:
            items, _ = session_items(events, done, traces)
            total += len(items)
            print(f"  {os.path.basename(os.path.dirname(path))[:30]} "
                  f"событий +{len(events) - done} → записей {len(items)}")
        if len(todo) > 10:
            print(f"   … ещё {len(todo) - 10} (в примерах записей {total})")
        return 0

    sent = failed = 0
    t0 = time.time()
    for path, events, done, size in todo:
        items, mark = session_items(events, done, traces)
        if items:
            ok = True
            for start in range(0, len(items), BATCH):
                if not sx.push(items[start:start + BATCH]):
                    ok = False
                    break
            if not ok:
                failed += 1
                print(f"  ! {os.path.basename(os.path.dirname(path))[:30]}: "
                      f"пачка не ушла, повтор в следующий раз")
                continue
            sent += len(items)
        state["sessions"][path] = {"events": mark, "size": size,
                                   "id": events[0].get("id") or ""}
        save_state(state)
        if items:
            print(f"  {os.path.basename(os.path.dirname(path))[:30]}: +{len(items)} "
                  f"(всего {sent})")

    save_state(state)
    print(f"готово: записей {sent}, сессий с ошибкой {failed}, "
          f"{time.time() - t0:.0f} с")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
