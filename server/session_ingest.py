#!/usr/bin/env python3
"""session_ingest - turn agent transcripts into atomic facts in anamnesis.

Drops JSON/Markdown/text transcripts into an inbox, asks the local model to
extract only durable facts, and stores them via anamnesis. Falls back to a
conservative line filter when no model is reachable.

Usage:
  session_ingest.py --once            process the inbox and exit (timer)
  session_ingest.py --file PATH       process one file
  session_ingest.py --stdin           read a transcript from stdin
  session_ingest.py --once --dry-run  show what would be stored

Environment:
  ANAMNESIS_URL, ANAMNESIS_TOKEN
  INGEST_LLM_URL    default http://127.0.0.1:8080/v1/chat/completions
  INGEST_LLM_KEY    API key for llama-server
  INGEST_LLM_MODEL  default qwen3.5-4b
  INGEST_INBOX      default /srv/anamnesis/inbox
  INGEST_DONE       default /srv/anamnesis/processed
  INGEST_AGENT_ID   default memory scope agent for stored facts (empty = none)
  INGEST_EPISODE_ID default session/episode id (empty = none)
  INGEST_METADATA   default flat JSON object with scalar metadata

Scope precedence for a transcript: explicit CLI flag, then environment, then
top-level fields of a JSON transcript (``agent_id``, ``episode_id`` or
``session_id``, and ``metadata``). Facts keep ``episode_id`` so a session can
be filtered and scoped-deleted as one run.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ENV_FILE = os.environ.get("INGEST_ENV", "/etc/anamnesis/ingest.env")
if os.path.exists(ENV_FILE):
    with open(ENV_FILE, encoding="utf-8") as _fh:
        for _line in _fh:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip())

CTX_URL = os.environ.get("ANAMNESIS_URL", "http://127.0.0.1:8090").rstrip("/")
CTX_TOKEN = os.environ.get("ANAMNESIS_TOKEN", "").strip()
LLM_URL = os.environ.get("INGEST_LLM_URL", "http://127.0.0.1:8080/v1/chat/completions")
LLM_KEY = os.environ.get("INGEST_LLM_KEY", "").strip()
LLM_MODEL = os.environ.get("INGEST_LLM_MODEL", "qwen3.5-4b")
INBOX = os.environ.get("INGEST_INBOX", "/srv/anamnesis/inbox")
DONE = os.environ.get("INGEST_DONE", "/srv/anamnesis/processed")
MAX_CHARS = int(os.environ.get("INGEST_MAX_CHARS", "12000"))
DEFAULT_AGENT_ID = os.environ.get("INGEST_AGENT_ID", "").strip()
DEFAULT_EPISODE_ID = os.environ.get("INGEST_EPISODE_ID", "").strip()
DEFAULT_METADATA_RAW = os.environ.get("INGEST_METADATA", "").strip()

PROMPT = """Ты — экстрактор фактов. Ниже транскрипт работы над проектом.
Выдели только то, что стоит помнить между сессиями.

Правила:
- один факт = одно короткое утверждение, до 200 символов;
- только конкретика: решения, ограничения, размеры, настройки, пути, названия;
- не включай болтовню, приветствия и рассуждения модели;
- не более 10 фактов;
- пиши на языке оригинала.

Ответ — ТОЛЬКО JSON-массив без пояснений:
[{"text": "...", "topic": "...", "kind": "fact|decision|constraint|settings|path", "tags": "..."}]
"""


def _http(method: str, url: str, body=None, headers=None, timeout=60):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


_EVENT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EVENT_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d{1,6})?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})$"
)

# Явные поля метаданных JSON-транскрипта, которые считаются временем события
# всего транскрипта. created_at сюда не входит: это время создания файла/
# экспорта, а не события. Если поля нет — occurred_at не передаётся.
TRANSCRIPT_TIME_KEYS = ("occurred_at", "started_at", "timestamp", "date", "time")


def _format_occurred_at(value) -> str | None:
    """Дата из метаданных → канонический UTC ISO; битое/пустое → None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            # epoch: большие значения — миллисекунды, иначе секунды
            seconds = float(value) / 1000.0 if abs(float(value)) > 1e11 else float(value)
            return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        if _EVENT_DATE_RE.fullmatch(raw):
            dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        elif _EVENT_TS_RE.fullmatch(raw):
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return None
            dt = dt.astimezone(timezone.utc)
        else:
            return None
        return dt.isoformat()
    except ValueError:
        return None


def read_raw(path: str | None) -> str:
    return sys.stdin.read() if path is None else open(path, encoding="utf-8", errors="replace").read()


def transcript_occurred_at(raw: str) -> str | None:
    """Время события из метаданных транскрипта, только если оно явно есть.

    Понимается JSON-объект с одним из полей ``TRANSCRIPT_TIME_KEYS`` на
    верхнем уровне (occurred_at, started_at, timestamp, date, time). Это
    время относится ко всему транскрипту: отдельные сообщения не разбираются,
    поэтому дата не выдумывается для «голого» текста или Markdown.
    """
    stripped = (raw or "").lstrip()
    if not (stripped.startswith("{") or stripped.startswith("[")):
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    for key in TRANSCRIPT_TIME_KEYS:
        if key in data:
            value = _format_occurred_at(data.get(key))
            if value:
                return value
    return None


def parse_metadata_arg(value) -> dict | None:
    """Разобрать metadata из CLI/окружения: только плоский JSON-объект."""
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


def transcript_scope(raw: str) -> dict:
    """Явные agent_id/episode_id/metadata из верхнего уровня JSON-транскрипта.

    Ничего не придумывается: отсутствующих полей в результате нет. Для сессии
    принимаются оба написания — ``episode_id`` и ``session_id`` (синоним).
    """
    out: dict = {}
    stripped = (raw or "").lstrip()
    if not (stripped.startswith("{") or stripped.startswith("[")):
        return out
    try:
        data = json.loads(raw)
    except Exception:
        return out
    if not isinstance(data, dict):
        return out
    agent = data.get("agent_id")
    if isinstance(agent, str) and agent.strip():
        out["agent_id"] = agent.strip()
    episode = data.get("episode_id") or data.get("session_id")
    if isinstance(episode, str) and episode.strip():
        out["episode_id"] = episode.strip()
    meta = data.get("metadata")
    if isinstance(meta, dict):
        out["metadata"] = meta
    return out


def _transcript_text(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    if raw.startswith("{") or raw.startswith("["):
        try:
            data = json.loads(raw)
        except Exception:
            return raw[:MAX_CHARS]
        messages = data.get("messages") if isinstance(data, dict) else data
        if isinstance(messages, list):
            parts = []
            for m in messages:
                if not isinstance(m, dict):
                    continue
                role = m.get("role", "?")
                content = m.get("content")
                if isinstance(content, list):
                    content = " ".join(
                        p.get("text", "") for p in content
                        if isinstance(p, dict) and p.get("type") == "text"
                    )
                if content:
                    parts.append(f"{role}: {content}")
            return "\n".join(parts)[:MAX_CHARS]
    return raw[:MAX_CHARS]


def read_transcript(path: str | None) -> str:
    return _transcript_text(read_raw(path))


def extract_with_llm(text: str) -> list[dict]:
    body = {
        "model": LLM_MODEL,
        "temperature": 0.1,
        "max_tokens": 700,
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": text},
        ],
    }
    headers = {"Authorization": f"Bearer {LLM_KEY}"} if LLM_KEY else {}
    res = _http("POST", LLM_URL, body=body, headers=headers, timeout=180)
    content = res["choices"][0]["message"].get("content") or ""
    content = re.sub(r"^```(?:json)?|```$", "", content.strip(), flags=re.M).strip()
    start, end = content.find("["), content.rfind("]")
    if start == -1 or end == -1:
        raise ValueError("model did not return a JSON array")
    items = json.loads(content[start:end + 1])
    if not isinstance(items, list):
        raise ValueError("model returned a non-array")
    return [i for i in items if isinstance(i, dict) and i.get("text")]


def extract_heuristic(text: str) -> list[dict]:
    """Conservative fallback: keep lines that look like decisions or settings."""
    out, seen = [], set()
    for line in text.splitlines():
        line = line.strip(" -•\t")
        line = re.sub(r"^(user|assistant|system)\s*:\s*", "", line, flags=re.I)
        if len(line) < 15 or len(line) > 220:
            continue
        if not re.search(r"[=:\d]|[А-ЯA-Z]{2,}", line):
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({"text": line, "topic": "session/auto", "kind": "fact", "tags": ""})
        if len(out) >= 10:
            break
    return out


def store(items: list[dict], dry: bool, occurred_at: str | None = None,
          agent_id: str = "", episode_id: str = "",
          metadata: dict | None = None) -> int:
    if not items:
        return 0
    payload_items = []
    for i in items:
        item = {
            "text": i["text"],
            "topic": i.get("topic") or "session/auto",
            "kind": i.get("kind") or "fact",
            "tags": i.get("tags") or "",
            "source": "session",
        }
        # Время транскрипта передаём, только если оно было в метаданных.
        if occurred_at:
            item["occurred_at"] = occurred_at
        # Область и metadata: только заданные; ручной прогон без них
        # оставляет прежний payload (общая память, без области).
        if agent_id:
            item["agent_id"] = agent_id
        if episode_id:
            item["episode_id"] = episode_id
        if metadata:
            item["metadata"] = metadata
        payload_items.append(item)
    payload = {"items": payload_items}
    if dry:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return len(items)
    headers = {"X-Context-Token": CTX_TOKEN} if CTX_TOKEN else {}
    res = _http("POST", f"{CTX_URL}/remember_bulk", body=payload, headers=headers, timeout=60)
    return res.get("count", 0)


def process(text: str, dry: bool, allow_heuristic: bool,
            occurred_at: str | None = None, agent_id: str = "",
            episode_id: str = "", metadata: dict | None = None) -> int:
    try:
        items = extract_with_llm(text)
        mode = "llm"
    except Exception as exc:
        if not allow_heuristic:
            print(f"ingest: llm extraction failed ({exc})", file=sys.stderr)
            return -1
        print(f"ingest: llm unavailable ({exc}); using heuristic", file=sys.stderr)
        items = extract_heuristic(text)
        mode = "heuristic"
    scope: dict = {}
    if agent_id:
        scope["agent_id"] = agent_id
    if episode_id:
        scope["episode_id"] = episode_id
    if metadata:
        scope["metadata"] = metadata
    n = store(items, dry, occurred_at=occurred_at, **scope)
    print(f"ingest: {n} fact(s) via {mode}", file=sys.stderr)
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="process the inbox and exit")
    ap.add_argument("--file")
    ap.add_argument("--stdin", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--require-llm", action="store_true")
    ap.add_argument("--agent-id", default=None,
                    help="memory scope agent_id (default: INGEST_AGENT_ID)")
    ap.add_argument("--episode-id", default=None,
                    help="session/episode id (default: INGEST_EPISODE_ID)")
    ap.add_argument("--metadata", default=None,
                    help="flat JSON object with scalar metadata (default: INGEST_METADATA)")
    args = ap.parse_args()

    if not (args.once or args.file or args.stdin):
        ap.print_help()
        return 1

    try:
        base_metadata = parse_metadata_arg(
            args.metadata if args.metadata is not None else DEFAULT_METADATA_RAW)
    except ValueError as exc:
        ap.error(str(exc))
    base_scope = {
        "agent_id": (args.agent_id if args.agent_id is not None
                     else DEFAULT_AGENT_ID),
        "episode_id": (args.episode_id if args.episode_id is not None
                       else DEFAULT_EPISODE_ID),
        "metadata": base_metadata,
    }

    def scope_for(raw: str) -> dict:
        # CLI/окружение сильнее полей транскрипта: оператор может перекрыть
        # область явно. Пустые значения не заполняются догадками.
        scope = dict(base_scope)
        explicit = transcript_scope(raw)
        for key in ("agent_id", "episode_id"):
            if not scope.get(key) and explicit.get(key):
                scope[key] = explicit[key]
        if not scope.get("metadata") and explicit.get("metadata"):
            scope["metadata"] = explicit["metadata"]
        return {k: v for k, v in scope.items() if v}

    def run_process(raw: str, text: str) -> int:
        return process(text, args.dry_run, allow_heuristic,
                       occurred_at=transcript_occurred_at(raw),
                       **scope_for(raw))

    allow_heuristic = not args.require_llm
    total = 0

    if args.stdin:
        raw = read_raw(None)
        return 0 if run_process(raw, _transcript_text(raw)) >= 0 else 1

    if args.file:
        raw = read_raw(args.file)
        total += run_process(raw, _transcript_text(raw))
        return 0

    os.makedirs(DONE, exist_ok=True)
    os.makedirs(INBOX, exist_ok=True)
    for name in sorted(os.listdir(INBOX)):
        path = os.path.join(INBOX, name)
        if not os.path.isfile(path) or name.startswith("."):
            continue
        raw = read_raw(path)
        text = _transcript_text(raw)
        ok = 0
        if text.strip():
            ok = run_process(raw, text)
            total += max(ok, 0)
        if not args.dry_run and ok >= 0:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            os.replace(path, os.path.join(DONE, f"{stamp}-{name}"))
    print(f"ingest: total {total}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
