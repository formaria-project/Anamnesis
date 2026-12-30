#!/usr/bin/env python3
"""Инкрементально отправить историю чатов DSH в Anamnesis через POST /ingest.

Читает ~/.dsh/sessions/**/session.v4.jsonl.zstd (поток zstd-кадров, по строке
JSON-события), берёт user/message и текстовые блоки assistant/message, режет
текст на чанки, редактирует секреты и отправляет новые записи. Рассуждения и
вывод инструментов по умолчанию не отправляются.

Настройки — окружение или ~/.anamnesis.env (KEY=VALUE):
  ANAMNESIS_URL, ANAMNESIS_TOKEN  (алиасы CTXD_URL, CTXD_TOKEN)
  ANAMNESIS_DSH_SESSIONS_DIR   каталог сессий DSH (по умолчанию ~/.dsh/sessions)
  ANAMNESIS_DSH_STATE_DIR      state, журнал ошибок (по умолчанию — каталог
                               Anamnesis/dsh-ingest в LOCALAPPDATA или XDG_STATE_HOME)
  ANAMNESIS_DSH_PRIORITY       priority записей (по умолчанию 31)
  ANAMNESIS_DSH_EMBED=0        не просить эмбеддинги
  ANAMNESIS_DSH_AGENT_ID       область памяти agent_id для записей (пусто — общая)
  ANAMNESIS_DSH_METADATA       плоский JSON-объект metadata для записей

Запуск:
  python dsh_sessions.py [--dry] [--limit N] [--since YYYY-MM-DD]
                           [--include-subagents]

Требует zstandard (см. requirements.txt). Токен не выводится и не пишется в лог.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import zstandard as zstd


HOME = Path.home()
SESSIONS = Path(os.environ.get("ANAMNESIS_DSH_SESSIONS_DIR")
                or (HOME / ".dsh" / "sessions"))


def _data_dir() -> Path:
    override = os.environ.get("ANAMNESIS_DSH_STATE_DIR")
    if override:
        return Path(override)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or HOME)
    else:
        base = Path(os.environ.get("XDG_STATE_HOME")
                    or (HOME / ".local" / "state"))
    return base / "Anamnesis" / "dsh-ingest"


DATA = _data_dir()
STATE = DATA / "dsh_sessions.state.json"
ERRLOG = DATA / "dsh_sessions.err.log"

SOURCE = "dsh-chat-index"
BATCH = 100
CHUNK = 700
MIN_CHUNK = 80
MIN_MSG = 40
PRIORITY = max(1, min(100, int(os.environ.get("ANAMNESIS_DSH_PRIORITY", "31"))))
EMBED = os.environ.get("ANAMNESIS_DSH_EMBED", "1").strip().lower() not in ("0", "false", "no", "off")

MAGIC_COMPACTION = ("[CONTEXT COMPACTION", "[IMPORTANT:", "[INTERNAL NOTIFICATION",
                    "[OUT-OF-BAND", "[SYSTEM:")
TOOL_MARKERS = ("[tool_call]", "[tool_result]")
SERIALIZED_RX = re.compile(r"^\s*\(\s*(['\"])(?P<text>.*)\1\s*(?:,\s*\d+)?\s*\)\s*$", re.S)
ESCAPES = (("\\n", "\n"), ("\\t", "\t"), ("\\r", ""), ("\\'", "'"),
           ('\\"', '"'), ("\\\\", "\\"))
SECRET_RX = re.compile(
    r"(?i)(password|passwd|пароль|token|токен|secret|api[_-]?key|authorization|bearer)"
    r"(\s*[:=]\s*|\s+)(\S{6,})"
)


def _load_env() -> dict[str, str]:
    """Прочитать ~/.anamnesis.env; ошибки/отсутствие файла не критичны."""
    env: dict[str, str] = {}
    try:
        with open(HOME / ".anamnesis.env", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip()
    except OSError:
        pass
    return env


_ENV = _load_env()
CTXD = (os.environ.get("ANAMNESIS_URL") or _ENV.get("ANAMNESIS_URL")
        or os.environ.get("CTXD_URL") or _ENV.get("CTXD_URL")
        or "http://127.0.0.1:8090").rstrip("/")
TOKEN = (os.environ.get("ANAMNESIS_TOKEN") or _ENV.get("ANAMNESIS_TOKEN")
         or os.environ.get("CTXD_TOKEN") or _ENV.get("CTXD_TOKEN") or "")
AGENT_ID = (os.environ.get("ANAMNESIS_DSH_AGENT_ID")
            or _ENV.get("ANAMNESIS_DSH_AGENT_ID") or "").strip()
METADATA_RAW = (os.environ.get("ANAMNESIS_DSH_METADATA")
                or _ENV.get("ANAMNESIS_DSH_METADATA") or "").strip()


def parse_metadata(value) -> dict | None:
    """metadata из env/CLI: только плоский JSON-объект (пусто -> None)."""
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        return value
    try:
        data = json.loads(str(value))
    except Exception as exc:
        raise ValueError(f"metadata должен быть JSON-объектом: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError("metadata должен быть JSON-объектом")
    return data


try:
    METADATA = parse_metadata(METADATA_RAW)
except ValueError as _meta_exc:
    print(f"dsh_sessions: {_meta_exc}", file=sys.stderr)
    METADATA = None


def redact(text: str) -> str:
    return SECRET_RX.sub(lambda m: f"{m.group(1)}{m.group(2)}<скрыто>", text)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def chunk_text(text: str, size: int = CHUNK) -> list[tuple[str, int]]:
    """Нарезать текст на чанки; вернуть (текст, номер первой строки, 1-based)."""
    text = text.replace("\r\n", "\n").replace("\t", "    ")
    raw = text.split("\n")
    blocks: list[tuple[int, str]] = []
    i = 0
    while i < len(raw):
        if not raw[i].strip():
            i += 1
            continue
        start = i + 1
        buf: list[str] = []
        while i < len(raw) and raw[i].strip():
            buf.append(raw[i])
            i += 1
        blocks.append((start, "\n".join(buf)))

    out: list[tuple[str, int]] = []
    cur = ""
    cur_start = 1
    for start, block in blocks:
        if len(cur) + len(block) + 2 <= size:
            if not cur:
                cur_start = start
            cur = f"{cur}\n\n{block}" if cur else block
            continue
        if cur:
            out.append((cur, cur_start))
            cur = ""
        while len(block) > size:
            cut = block.rfind("\n", 0, size)
            if cut < size // 2:
                cut = block.rfind(". ", 0, size)
                cut = cut + 1 if cut > 0 else size
            piece = block[:cut].strip()
            out.append((piece, start))
            rest = block[cut:]
            body = rest.lstrip()
            start += (block[:cut] + rest[:len(rest) - len(body)]).count("\n")
            block = body
        cur = block
        cur_start = start
    if cur:
        out.append((cur, cur_start))
    return [(c, ln) for c, ln in out if len(c) >= MIN_CHUNK]


def read_events(path: Path) -> list[dict]:
    """Прочитать поток zstd-кадров; вернуть JSON-события файла сессии."""
    dctx = zstd.ZstdDecompressor()
    with open(path, "rb") as fh:
        raw = dctx.stream_reader(fh, read_across_frames=True).read()
    out: list[dict] = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def unwrap_serialized(text: str) -> str:
    match = SERIALIZED_RX.match(text or "")
    if match:
        text = match.group("text")
        for src, dst in ESCAPES:
            text = text.replace(src, dst)
    return text


def text_of(message: dict) -> str:
    parts: list[str] = []
    for block in message.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(unwrap_serialized(str(block.get("text") or "")))
    return "\n".join(part for part in parts if part.strip())


def month_of(event: dict, fallback_ms: int = 0) -> str:
    ts = event.get("time") or event.get("createdAt") or fallback_ms or 0
    try:
        return time.strftime("%Y-%m", time.gmtime(int(ts) / 1000.0)) if ts else "unknown"
    except (TypeError, ValueError, OSError):
        return "unknown"


def occurred_at_of(event: dict) -> str | None:
    """Время события DSH (epoch в миллисекундах) → UTC ISO-8601.

    Берём только собственное время события: `time`, а при его отсутствии —
    `createdAt` этого же события. `createdAt` заголовка сессии — дата
    создания сессии, а не сообщения, и на сообщения не переносится. Если
    времени в событии нет (или оно битое), возвращаем None — сервер сохранит
    occurred_at=NULL, то есть «неизвестно», а не «сейчас».
    """
    raw = event.get("time")
    if raw is None:
        raw = event.get("createdAt")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        ms = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if ms <= 0:
        return None
    try:
        seconds, millis = divmod(ms, 1000)
        dt = datetime.fromtimestamp(seconds, tz=timezone.utc)
        if millis:
            dt = dt.replace(microsecond=millis * 1000)
        return dt.isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def is_tool_transcript(text: str) -> bool:
    return any(marker in (text or "") for marker in TOOL_MARKERS)


def session_items(events: list[dict], start: int, agent_id: str = "",
                  metadata: dict | None = None) -> tuple[list[dict], int]:
    items: list[dict] = []
    header = events[0] if events else {}
    sid = str(header.get("id") or "")
    short = sid.replace("session-", "")[:18] or "dsh"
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
        # PostgreSQL text fields cannot contain NUL bytes. Tool output captured
        # in chat messages may include them (for example a decoded UTF-16
        # stream), so strip them before chunking and ingest.
        text = redact(text_of(msg).replace("\x00", "")).strip()
        if (not text or text.startswith(MAGIC_COMPACTION)
                or is_tool_transcript(text) or len(text) < MIN_MSG):
            continue
        month = month_of(event, header_ms)
        occurred_at = occurred_at_of(event)
        for chunk, line in chunk_text(text):
            item = {
                "text": f"{role}: {chunk}",
                "topic": f"dsh/chat/{month}",
                "kind": "chat",
                "tags": f"{short} s{idx}",
                "source": SOURCE,
                "sha": sha(f"{role}:{chunk}"),
                "embed": EMBED,
                "priority": PRIORITY,
                "episode_id": sid,
                "source_line": int(line),
            }
            if occurred_at:
                item["occurred_at"] = occurred_at
            # episode_id выше — id сессии DSH; agent_id/metadata — только
            # заданные явно (env/CLI/конфиг плагина), без догадок.
            if agent_id:
                item["agent_id"] = agent_id
            if metadata:
                item["metadata"] = dict(metadata)
            items.append(item)
    unique: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if item["sha"] in seen:
            continue
        seen.add(item["sha"])
        unique.append(item)
    return unique, len(events)


def _state_load() -> dict:
    try:
        with open(STATE, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return {"v": 1, "sessions": {}}
    if not isinstance(state, dict) or not isinstance(state.get("sessions"), dict):
        return {"v": 1, "sessions": {}}
    return state


def _state_save(state: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def _error(message: str) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    with open(ERRLOG, "a", encoding="utf-8") as fh:
        fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message[:500]}\n")


def push(items: list[dict]) -> bool:
    """POST /ingest одной пачкой. HTTP-успех — очередь приняла; иначе False."""
    body = json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if TOKEN:
        headers["X-Context-Token"] = TOKEN
    req = urllib.request.Request(f"{CTXD}/ingest", data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        if not data.get("ok"):
            raise RuntimeError(f"/ingest вернул {data.get('error') or data}")
        return True
    except (OSError, ValueError, urllib.error.URLError, RuntimeError) as exc:
        _error(f"POST /ingest {len(items)} items: {type(exc).__name__}: {exc}")
        return False


def session_files() -> list[Path]:
    if not SESSIONS.is_dir():
        return []
    return sorted(SESSIONS.rglob("session.v4.jsonl.zstd"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Incremental DSH history -> Anamnesis /ingest")
    parser.add_argument("--dry", action="store_true", help="only count; send nothing")
    parser.add_argument("--limit", type=int, default=None, help="max sessions this run")
    parser.add_argument("--since", default=None, help="YYYY-MM-DD: only sessions whose next event is not earlier")
    parser.add_argument("--include-subagents", action="store_true")
    parser.add_argument("--agent-id", default=None,
                        help="memory scope agent_id (default: ANAMNESIS_DSH_AGENT_ID)")
    parser.add_argument("--metadata", default=None,
                        help="flat JSON object with scalar metadata (default: ANAMNESIS_DSH_METADATA)")
    args = parser.parse_args()

    agent_id = AGENT_ID if args.agent_id is None else str(args.agent_id).strip()
    if args.metadata is not None:
        try:
            metadata = parse_metadata(args.metadata)
        except ValueError as exc:
            parser.error(str(exc))
    else:
        metadata = METADATA

    if not args.dry and not TOKEN:
        print("ANAMNESIS_TOKEN не задан (окружение или ~/.anamnesis.env)", file=sys.stderr)
        return 2

    state = _state_load()
    todo = []
    files = session_files()
    for path in files:
        rec = state["sessions"].get(str(path)) or {}
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if rec.get("size") and size < rec["size"]:
            rec = {}  # файл переписан/сжат заново — читаем с начала
        try:
            events = read_events(path)
        except Exception as exc:  # один битый файл не должен останавливать остальные
            _error(f"read {path}: {type(exc).__name__}: {exc}")
            continue
        if not events:
            continue
        header = events[0]
        if not args.include_subagents and int(header.get("delegationDepth") or 0) > 0:
            continue
        done = int(rec.get("events") or 0)
        if done >= len(events):
            continue
        if args.since:
            first_ts = events[done].get("time") or 0
            if first_ts and time.strftime("%Y-%m-%d", time.gmtime(first_ts / 1000.0)) < args.since:
                continue
        todo.append((path, events, done, size))
        if args.limit and len(todo) >= args.limit:
            break

    print(f"сессий всего: {len(files)}, к разбору: {len(todo)}, в state: {len(state['sessions'])}")
    if args.dry:
        total = 0
        for path, events, done, _size in todo[:10]:
            items, _ = session_items(events, done, agent_id=agent_id,
                                     metadata=metadata)
            total += len(items)
            print(f"  {path.parent.name[:30]} событий +{len(events) - done} → записей {len(items)}")
        if len(todo) > 10:
            print(f"   … ещё {len(todo) - 10} (в примерах записей {total})")
        return 0

    sent = failed = 0
    for path, events, done, size in todo:
        items, mark = session_items(events, done, agent_id=agent_id,
                                    metadata=metadata)
        if items:
            ok = True
            for start in range(0, len(items), BATCH):
                if not push(items[start:start + BATCH]):
                    ok = False
                    break
            if not ok:
                failed += 1
                print(f"  ! {path.parent.name[:30]}: пачка не ушла, повтор при следующем запуске")
                continue
            sent += len(items)
        state["sessions"][str(path)] = {
            "events": mark, "size": size, "id": events[0].get("id") or "",
            "updated_at": int(time.time()),
        }
        _state_save(state)
        if items:
            print(f"  {path.parent.name[:30]}: +{len(items)} (всего {sent})")

    _state_save(state)
    print(f"готово: записей {sent}, сессий с ошибкой {failed}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
