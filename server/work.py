"""Этап 4: задачи, сессии и журнал процесса Anamnesis.

Модуль намеренно не импортирует ``anamnesis``: все операции получают
соединение с текущим store (SQLite или PostgreSQL) снаружи, а маршруты
``/work/*`` в ``anamnesis.py`` переводят ``WorkError`` в HTTPException.
Так нет циклического импорта, а логику можно проверять отдельно.

Модель хранения — в текущем store (профиль или команда): work_project,
work_task, work_dependency, work_session, work_task_session, work_event и
work_fact_link. Аккаунты и членства остаются в control plane и проверяются
маршрутами до вызова этого модуля.

Соглашения:
- ``version`` задачи — оптимистическая блокировка. Каждое изменение строки
  или запись события увеличивает её; при несовпадении ожидаемой версии
  выбрасывается 409. События только добавляются и никогда не переписываются.
- ``claimed_by`` — идентификатор актора (``account:N``, ``token:N``,
  ``legacy-token``) или явно переданное имя агента. Claim истекает по TTL.
- Блокировка зависимостями вычисляется: задача заблокирована, если хотя бы
  одна её связь ``blocks`` указывает на неархивную задачу в статусе не
  done/cancelled. Явный статус ``blocked`` хранится отдельно.
- ``ready`` = статус pending/active, проект активен, задача не в архиве, нет
  открытых блокирующих зависимостей и нет активного (неистёкшего) claim.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone

PROJECT_STATUSES = ("active", "archived")
TASK_KINDS = ("goal", "task", "bug", "idea")
TASK_STATUSES = ("pending", "active", "blocked", "paused", "done", "cancelled")
CLOSED_STATUSES = ("done", "cancelled")
OPEN_STATUSES = ("pending", "active", "blocked", "paused")
CREATABLE_STATUSES = ("pending", "active", "paused")
RELATIONS = ("blocks", "relates", "duplicates", "supersedes")
ACYCLIC_RELATIONS = ("blocks", "duplicates", "supersedes")
SESSION_STATUSES = ("active", "paused", "ended")
SESSION_ROLES = ("primary", "supporting")
ACTOR_KINDS = ("account", "agent", "system")
EXPLICIT_EVENT_KINDS = (
    "progress", "checkpoint", "report", "blocked", "unblocked", "stage",
    "commented", "review_requested", "artifact", "completed", "reopened",
    "cancelled",
)
GENERATED_EVENT_KINDS = (
    "created", "claimed", "released", "session_linked", "session_unlinked",
    "updated", "archived", "restored",
)
EVENT_KINDS = GENERATED_EVENT_KINDS + EXPLICIT_EVENT_KINDS

_PROJECT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_PROFILE_RE = re.compile(r"^[a-z][a-z0-9_]{1,29}$")
_SESSION_EPISODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+\-]{0,127}$")

_MIN_CLAIM_TTL = 30
_MAX_CLAIM_TTL = 7 * 24 * 3600
_EVENT_DATA_MAX_BYTES = 16384
_TITLE_MAX = 300
_TEXT_MAX = 20000
_BODY_MAX = 50000
_STAGE_MAX = 64


class WorkError(Exception):
    """Ошибка операций /work с предлагаемым HTTP-кодом и текстом detail."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = int(status_code)
        self.detail = str(detail)


# --- время -------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return _utcnow().isoformat(timespec="seconds")


def parse_ts(value) -> datetime | None:
    """Разобрать ISO-строку или datetime (SQLite/PG) в aware UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_after(seconds: int, now: datetime | None = None) -> str:
    when = (now or _utcnow()) + timedelta(seconds=int(seconds))
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


# --- проверка значений -------------------------------------------------------

def _text(value, field: str, *, max_len: int, required: bool = False,
          strip: bool = True) -> str:
    if value is None:
        if required:
            raise WorkError(400, f"{field} is required")
        return ""
    if not isinstance(value, str):
        raise WorkError(400, f"{field} must be a string")
    if "\x00" in value:
        raise WorkError(400, f"{field} must not contain NUL")
    out = value.strip() if strip else value
    if required and not out:
        raise WorkError(400, f"{field} must not be empty")
    if len(out) > max_len:
        raise WorkError(400, f"{field} is too long (max {max_len})")
    return out


def _int(value, field: str, *, minimum: int | None = None,
         maximum: int | None = None, required: bool = False) -> int | None:
    if value is None:
        if required:
            raise WorkError(400, f"{field} is required")
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise WorkError(400, f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise WorkError(400, f"{field} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise WorkError(400, f"{field} must be <= {maximum}")
    return int(value)


def _bool(value, field: str) -> bool:
    if not isinstance(value, bool):
        raise WorkError(400, f"{field} must be a boolean")
    return value


def _enum(value, field: str, allowed) -> str:
    if not isinstance(value, str):
        raise WorkError(400, f"{field} must be one of: {', '.join(allowed)}")
    out = value.strip().lower()
    if out not in allowed:
        raise WorkError(400, f"{field} must be one of: {', '.join(allowed)}")
    return out


def _project_key(value) -> str:
    raw = _text(value, "key", max_len=64, required=True).lower()
    if not _PROJECT_KEY_RE.fullmatch(raw):
        raise WorkError(
            400, "project key must match [a-z0-9][a-z0-9_.-]{0,63}")
    return raw


def _agent_arg(value, field: str = "agent_id") -> str:
    raw = _text(value, field, max_len=64)
    if raw and not _AGENT_ID_RE.fullmatch(raw):
        raise WorkError(
            400, f"{field} must match [a-z0-9][a-z0-9_.-]{{0,63}}")
    return raw


def _profile_arg(value, field: str = "owner_profile_slug") -> str:
    raw = _text(value, field, max_len=30)
    if raw and not _PROFILE_RE.fullmatch(raw):
        raise WorkError(400, f"{field} must match [a-z][a-z0-9_]{{1,29}}")
    return raw


def _episode(value, field: str = "episode_id") -> str:
    return _text(value, field, max_len=128, required=True)


def _session_episode(value, field: str = "episode_id") -> str:
    """episode_id сессии: URL-safe токен (используется в пути /work/sessions/...)."""
    raw = _text(value, field, max_len=128, required=True)
    if not _SESSION_EPISODE_RE.fullmatch(raw):
        raise WorkError(
            400, "episode_id must be a URL-safe token [A-Za-z0-9._:@+-], up to 128 chars")
    return raw


def _priority(value) -> int:
    out = _int(value, "priority", minimum=0, maximum=100)
    return 0 if out is None else out


def _progress(current, total, *, old_current: int = 0, old_total: int = 0) -> tuple[int, int]:
    """Проверить прогресс: либо 0/0, либо total > 0 и 0 <= current <= total."""
    cur = _int(current, "progress_current", minimum=0)
    tot = _int(total, "progress_total", minimum=0)
    cur = old_current if cur is None else cur
    tot = old_total if tot is None else tot
    if tot == 0 and cur != 0:
        raise WorkError(
            400, "progress_total must be > 0 when progress_current > 0")
    if tot > 0 and cur > tot:
        raise WorkError(400, "progress_current must be <= progress_total")
    return int(cur), int(tot)


def _actor(actor) -> dict:
    if not isinstance(actor, dict):
        raise WorkError(500, "actor is not resolved")
    kind = str(actor.get("kind") or "system")
    if kind not in ACTOR_KINDS:
        kind = "system"
    actor_id = _text(actor.get("id"), "actor_id", max_len=128, required=True)
    name = _text(actor.get("name"), "actor_name", max_len=200)
    return {"kind": kind, "id": actor_id, "name": name or actor_id}


def _data_json(data) -> str:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise WorkError(400, "data must be a JSON object")
    try:
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"),
                         sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise WorkError(400, f"data must be JSON-serializable: {exc}")
    if len(raw.encode("utf-8")) > _EVENT_DATA_MAX_BYTES:
        raise WorkError(400, f"data is too large (max {_EVENT_DATA_MAX_BYTES} bytes)")
    return raw


def _data_out(value) -> dict:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# --- представление строк -----------------------------------------------------

def _project_dict(row) -> dict:
    return {
        "id": int(row["id"]), "key": row["key"], "name": row["name"],
        "description": row["description"], "status": row["status"],
        "created_by": row["created_by"], "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _task_base(row) -> dict:
    return {
        "id": int(row["id"]), "project_id": int(row["project_id"]),
        "parent_id": int(row["parent_id"]) if row["parent_id"] is not None else None,
        "kind": row["kind"], "title": row["title"],
        "description": row["description"], "acceptance": row["acceptance"],
        "status": row["status"], "priority": int(row["priority"]),
        "stage": row["stage"] or "",
        "owner_profile_slug": row["owner_profile_slug"] or "",
        "assignee_agent": row["assignee_agent"] or "",
        "claimed_by": row["claimed_by"] or "",
        "claim_expires_at": row["claim_expires_at"],
        "progress_current": int(row["progress_current"]),
        "progress_total": int(row["progress_total"]),
        "created_by": row["created_by"], "created_at": row["created_at"],
        "updated_at": row["updated_at"], "archived_at": row["archived_at"],
        "version": int(row["version"]),
    }


def _session_dict(row) -> dict:
    return {
        "id": int(row["id"]), "episode_id": row["episode_id"],
        "agent_id": row["agent_id"] or "", "title": row["title"] or "",
        "status": row["status"], "started_at": row["started_at"],
        "last_seen_at": row["last_seen_at"], "ended_at": row["ended_at"],
        "created_by": row["created_by"] or "",
    }


def _event_dict(row) -> dict:
    return {
        "id": int(row["id"]),
        "project_id": int(row["project_id"]) if row["project_id"] is not None else None,
        "task_id": int(row["task_id"]) if row["task_id"] is not None else None,
        "episode_id": row["episode_id"] or "", "kind": row["kind"],
        "body": row["body"] or "", "data": _data_out(row["data"]),
        "actor_kind": row["actor_kind"], "actor_id": row["actor_id"],
        "actor_name": row["actor_name"], "created_at": row["created_at"],
    }


def _dep_dict(row) -> dict:
    return {
        "task_id": int(row["task_id"]),
        "depends_on_id": int(row["depends_on_id"]),
        "relation": row["relation"], "created_by": row["created_by"] or "",
        "created_at": row["created_at"],
    }


def _fact_link_fields(row) -> dict:
    return {
        "fact_id": int(row["fact_id"]), "topic": row["topic"],
        "kind": row["kind"], "text": row["text"],
        "archived": bool(row["archived_at"]),
    }


# --- проекты -----------------------------------------------------------------

def _project_by_key(con, key: str):
    return con.execute(
        "SELECT * FROM work_project WHERE key=?", (key,)).fetchone()


def _load_project(con, key: str):
    key = _project_key(key)
    row = _project_by_key(con, key)
    if row is None:
        raise WorkError(404, "project not found")
    return row


def create_project(con, data: dict, actor: dict) -> dict:
    """Создать проект; ключ уникален в пределах store."""
    actor = _actor(actor)
    key = _project_key(data.get("key"))
    name = _text(data.get("name"), "name", max_len=200)
    name = name or key
    description = _text(data.get("description"), "description", max_len=_TEXT_MAX,
                        strip=False)
    if _project_by_key(con, key) is not None:
        raise WorkError(409, "project already exists")
    now = now_iso()
    row = con.execute(
        "INSERT INTO work_project(key, name, description, status, created_by, "
        "created_at, updated_at) VALUES(?,?,?,'active',?,?,?) RETURNING id",
        (key, name, description, actor["id"], now, now)).fetchone()
    project_id = int(row["id"])
    _insert_event(con, project_id=project_id, task_id=None, episode_id="",
                  kind="created", body="",
                  data={"project_key": key, "name": name}, actor=actor, now=now)
    con.commit()
    return {"project": _project_dict(_project_by_key(con, key))}


def list_projects(con, *, status: str = "", include_archived: bool = False,
                  limit: int = 50, offset: int = 0) -> dict:
    where = []
    params: list = []
    if status:
        status = _enum(status, "status", PROJECT_STATUSES)
        where.append("status=?")
        params.append(status)
    elif not include_archived:
        where.append("status='active'")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total = int(con.execute(
        "SELECT count(*) AS c FROM work_project" + clause, tuple(params)
    ).fetchone()["c"])
    rows = con.execute(
        "SELECT * FROM work_project" + clause + " ORDER BY id LIMIT ? OFFSET ?",
        tuple(params) + (int(limit), int(offset))).fetchall()
    items = [_project_dict(r) for r in rows]
    return {"items": items, "total": total, "limit": int(limit),
            "offset": int(offset), "has_more": int(offset) + len(items) < total}


def get_project(con, key: str) -> dict:
    row = _load_project(con, key)
    out = _project_dict(row)
    counts = {s: 0 for s in TASK_STATUSES}
    for r in con.execute(
            "SELECT status, count(*) AS c FROM work_task "
            "WHERE project_id=? AND archived_at IS NULL GROUP BY status",
            (int(row["id"]),)).fetchall():
        counts[str(r["status"])] = int(r["c"])
    out["task_counts"] = counts
    out["open_tasks"] = sum(counts[s] for s in OPEN_STATUSES)
    return {"project": out}


def update_project(con, key: str, data: dict, actor: dict,
                   *, can_admin: bool = False) -> dict:
    actor = _actor(actor)
    row = _load_project(con, key)
    project_id = int(row["id"])
    allowed = {"name", "description", "status"}
    unknown = set(data) - allowed
    if unknown:
        raise WorkError(400, "unknown project field(s): " + ", ".join(sorted(unknown)))
    changes: dict = {}
    if "name" in data:
        name = _text(data.get("name"), "name", max_len=200, required=True)
        if name != row["name"]:
            changes["name"] = name
    if "description" in data:
        description = _text(data.get("description"), "description",
                             max_len=_TEXT_MAX, strip=False)
        if description != row["description"]:
            changes["description"] = description
    new_status = row["status"]
    if "status" in data:
        new_status = _enum(data.get("status"), "status", PROJECT_STATUSES)
    events = []
    now = now_iso()
    if new_status != row["status"]:
        if not can_admin and row["created_by"] != actor["id"]:
            raise WorkError(403, "only the project owner or an admin can change project status")
        if new_status == "archived":
            open_count = int(con.execute(
                "SELECT count(*) AS c FROM work_task WHERE project_id=? "
                "AND archived_at IS NULL AND status NOT IN ('done','cancelled')",
                (project_id,)).fetchone()["c"])
            if open_count:
                raise WorkError(
                    409, f"project has {open_count} open task(s); close or archive them first")
            events.append(("archived", {"project_key": row["key"]}))
        else:
            events.append(("restored", {"project_key": row["key"]}))
        changes["status"] = new_status
    if not changes and "status" not in data:
        # status указан, но не изменился — это не ошибка и не событие
        pass
    if not changes:
        return {"project": _project_dict(row)}
    updated_fields = [k for k in changes if k != "status"]
    if updated_fields and not events:
        events.append(("updated", {"fields": sorted(updated_fields)}))
    elif updated_fields and events:
        events.append(("updated", {"fields": sorted(updated_fields)}))
    sets = ", ".join(f"{k}=?" for k in changes)
    con.execute(
        f"UPDATE work_project SET {sets}, updated_at=? WHERE id=?",
        tuple(changes.values()) + (now, project_id))
    for kind, payload in events:
        _insert_event(con, project_id=project_id, task_id=None, episode_id="",
                      kind=kind, body="", data=payload, actor=actor, now=now)
    con.commit()
    return {"project": _project_dict(_project_by_key(con, row["key"]))}


def archive_project(con, key: str, actor: dict, *, can_admin: bool = False) -> dict:
    return update_project(con, key, {"status": "archived"}, actor, can_admin=can_admin)


# --- события -----------------------------------------------------------------

def _insert_event(con, *, project_id, task_id, episode_id: str, kind: str,
                  body: str, data: dict, actor: dict, now: str) -> int:
    raw = _data_json(data)
    row = con.execute(
        "INSERT INTO work_event(project_id, task_id, episode_id, kind, body, "
        "data, actor_kind, actor_id, actor_name, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) RETURNING id",
        (project_id, task_id, episode_id, kind, body, raw,
         actor["kind"], actor["id"], actor["name"], now)).fetchone()
    return int(row["id"])


def _event_by_id(con, event_id: int):
    return con.execute("SELECT * FROM work_event WHERE id=?", (int(event_id),)).fetchone()


# --- задачи: загрузка, декорирование, история ---------------------------------

def _load_task(con, task_id: int):
    task_id = _int(task_id, "task id", minimum=1, required=True)
    row = con.execute("SELECT * FROM work_task WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise WorkError(404, "task not found")
    return row


def _closed(status: str) -> bool:
    return str(status) in CLOSED_STATUSES


def _open_blocker_ids(con, task_id: int) -> list[int]:
    rows = con.execute(
        "SELECT d.depends_on_id, t.status, t.archived_at "
        "FROM work_dependency d JOIN work_task t ON t.id=d.depends_on_id "
        "WHERE d.task_id=? AND d.relation='blocks'", (int(task_id),)).fetchall()
    return sorted(int(r["depends_on_id"]) for r in rows
                  if not _closed(r["status"]) and r["archived_at"] is None)


def _claim_active(row, now: datetime | None = None) -> bool:
    if not row["claimed_by"]:
        return False
    expires = parse_ts(row["claim_expires_at"])
    return expires is not None and expires > (now or _utcnow())


def _decorate_tasks(con, rows) -> list[dict]:
    rows = list(rows)
    if not rows:
        return []
    now = _utcnow()
    ids = [int(r["id"]) for r in rows]
    ph = ",".join("?" * len(ids))
    projects = {}
    project_ids = sorted({int(r["project_id"]) for r in rows})
    pph = ",".join("?" * len(project_ids))
    for p in con.execute(
            f"SELECT id, key, status FROM work_project WHERE id IN ({pph})",
            tuple(project_ids)).fetchall():
        projects[int(p["id"])] = {"key": p["key"], "status": p["status"]}
    blockers: dict[int, list[int]] = {i: [] for i in ids}
    for d in con.execute(
            "SELECT d.task_id, d.depends_on_id, t.status, t.archived_at "
            "FROM work_dependency d JOIN work_task t ON t.id=d.depends_on_id "
            f"WHERE d.relation='blocks' AND d.task_id IN ({ph})", tuple(ids)).fetchall():
        if not _closed(d["status"]) and d["archived_at"] is None:
            blockers[int(d["task_id"])].append(int(d["depends_on_id"]))
    out = []
    for r in rows:
        tid = int(r["id"])
        out_row = _task_base(r)
        proj = projects.get(int(r["project_id"]), {"key": "", "status": ""})
        out_row["project_key"] = proj["key"]
        out_row["project_status"] = proj["status"]
        out_row["blocked_by"] = sorted(blockers[tid])
        out_row["blocked"] = bool(blockers[tid])
        active = _claim_active(r, now)
        out_row["claim_active"] = active
        out_row["claim_expired"] = bool(r["claimed_by"]) and not active
        out_row["ready"] = (
            r["archived_at"] is None and not _closed(r["status"])
            and r["status"] in ("pending", "active")
            and proj["status"] == "active"
            and not blockers[tid] and not active
        )
        out.append(out_row)
    return out


def _task_detail(con, task_id: int) -> dict:
    row = _load_task(con, task_id)
    out = _decorate_tasks(con, [row])[0]
    lid = int(row["id"])
    out["sessions"] = _task_sessions(con, lid)
    out["facts"] = _task_facts(con, lid)
    deps = _task_edges(con, lid)
    out["dependencies"] = deps["outgoing"]
    out["dependents"] = deps["incoming"]
    out["events_count"] = int(con.execute(
        "SELECT count(*) AS c FROM work_event WHERE task_id=?", (lid,)).fetchone()["c"])
    return out


def _task_edges(con, task_id: int) -> dict:
    outgoing = []
    for d in con.execute(
            "SELECT d.task_id, d.depends_on_id, d.relation, d.created_at, "
            "d.created_by, t.title, t.status, t.kind, t.archived_at "
            "FROM work_dependency d JOIN work_task t ON t.id=d.depends_on_id "
            "WHERE d.task_id=? ORDER BY d.relation, d.depends_on_id",
            (int(task_id),)).fetchall():
        item = _dep_dict(d)
        item["task"] = {"id": int(d["depends_on_id"]), "title": d["title"],
                        "status": d["status"], "kind": d["kind"],
                        "archived": d["archived_at"] is not None}
        outgoing.append(item)
    incoming = []
    for d in con.execute(
            "SELECT d.task_id, d.depends_on_id, d.relation, d.created_at, "
            "d.created_by, t.title, t.status, t.kind, t.archived_at "
            "FROM work_dependency d JOIN work_task t ON t.id=d.task_id "
            "WHERE d.depends_on_id=? ORDER BY d.relation, d.task_id",
            (int(task_id),)).fetchall():
        item = _dep_dict(d)
        item["task"] = {"id": int(d["task_id"]), "title": d["title"],
                        "status": d["status"], "kind": d["kind"],
                        "archived": d["archived_at"] is not None}
        incoming.append(item)
    return {"outgoing": outgoing, "incoming": incoming}


def _task_sessions(con, task_id: int) -> list[dict]:
    rows = con.execute(
        "SELECT s.*, ts.role AS link_role, ts.created_at AS linked_at, "
        "ts.created_by AS linked_by FROM work_task_session ts "
        "JOIN work_session s ON s.episode_id=ts.episode_id "
        "WHERE ts.task_id=? ORDER BY CASE ts.role WHEN 'primary' THEN 0 ELSE 1 END, "
        "s.id", (int(task_id),)).fetchall()
    out = []
    for r in rows:
        item = _session_dict(r)
        item["role"] = r["link_role"]
        item["linked_at"] = r["linked_at"]
        item["linked_by"] = r["linked_by"] or ""
        out.append(item)
    return out


def _task_facts(con, task_id: int) -> list[dict]:
    rows = con.execute(
        "SELECT l.fact_id, l.created_at, l.created_by, f.topic, f.kind, f.text, "
        "f.archived_at FROM work_fact_link l JOIN facts f ON f.id=l.fact_id "
        "WHERE l.task_id=? ORDER BY l.fact_id", (int(task_id),)).fetchall()
    out = []
    for r in rows:
        item = _fact_link_fields(r)
        item["created_at"] = r["created_at"]
        item["created_by"] = r["created_by"] or ""
        out.append(item)
    return out


def _version_check(task, expected_version) -> None:
    if expected_version is None:
        return
    exp = _int(expected_version, "version", minimum=1)
    if exp != int(task["version"]):
        raise WorkError(
            409, f"version conflict: expected {exp}, current {int(task['version'])}")


def _update_task_versioned(con, task_id: int, base_version: int, fields: dict,
                           now: str) -> None:
    """Обновить задачу с проверкой версии; fields не содержит version/updated_at."""
    sets = ["version = version + 1", "updated_at = ?"]
    params: list = [now]
    for k, v in fields.items():
        sets.append(f"{k} = ?")
        params.append(v)
    params.append(int(task_id))
    params.append(int(base_version))
    cur = con.execute(
        f"UPDATE work_task SET {', '.join(sets)} WHERE id = ? AND version = ?",
        tuple(params))
    if int(cur.rowcount or 0) != 1:
        raise WorkError(409, "version conflict: task was modified concurrently")


def _touch_task(con, task_id: int, now: str) -> None:
    con.execute("UPDATE work_task SET version = version + 1, updated_at = ? "
                "WHERE id = ?", (now, int(task_id)))


# --- зависимости и распространение блокировки ---------------------------------

def _edge_exists(con, task_id: int, depends_on_id: int, relation: str):
    return con.execute(
        "SELECT * FROM work_dependency WHERE task_id=? AND depends_on_id=? "
        "AND relation=?", (int(task_id), int(depends_on_id), relation)).fetchone()


def _relation_has_path(con, relation: str, start: int, goal: int) -> bool:
    """Есть ли путь start → … → goal по рёбрам task_id → depends_on_id."""
    if start == goal:
        return True
    rows = con.execute(
        "SELECT task_id, depends_on_id FROM work_dependency WHERE relation=?",
        (relation,)).fetchall()
    adjacency: dict[int, list[int]] = {}
    for r in rows:
        adjacency.setdefault(int(r["task_id"]), []).append(int(r["depends_on_id"]))
    seen = set()
    stack = [int(start)]
    while stack:
        cur = stack.pop()
        if cur == goal:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(adjacency.get(cur, ()))
    return False


def _propagate_dependents(con, changed_id: int, was_blocking: bool,
                          is_blocking: bool, actor: dict, now: str) -> None:
    """Записать unblocked/blocked зависимым задачам при смене блокировки."""
    if was_blocking == is_blocking:
        return
    dependents = con.execute(
        "SELECT d.task_id, t.project_id, t.status, t.archived_at "
        "FROM work_dependency d JOIN work_task t ON t.id=d.task_id "
        "WHERE d.depends_on_id=? AND d.relation='blocks'",
        (int(changed_id),)).fetchall()
    for d in dependents:
        if (d["archived_at"] is not None or _closed(d["status"])
                or d["status"] == "blocked"):
            continue
        tid = int(d["task_id"])
        blockers = _open_blocker_ids(con, tid)
        if not is_blocking:
            if blockers:
                continue
            _touch_task(con, tid, now)
            _insert_event(con, project_id=int(d["project_id"]), task_id=tid,
                          episode_id="", kind="unblocked", body="",
                          data={"dependency": True, "resolved_by": int(changed_id),
                                "blocked_by": blockers},
                          actor=actor, now=now)
        else:
            if blockers != [int(changed_id)]:
                continue
            _touch_task(con, tid, now)
            _insert_event(con, project_id=int(d["project_id"]), task_id=tid,
                          episode_id="", kind="blocked", body="",
                          data={"dependency": True, "blocked_by": blockers},
                          actor=actor, now=now)


# --- проекты → задачи: разрешение ссылок --------------------------------------

def _resolve_project_id(con, project_key="", project_id=None) -> int:
    if project_key != "" and project_key is not None:
        row = _project_by_key(con, _project_key(project_key))
        if row is None:
            raise WorkError(404, "project not found")
        if project_id is not None and int(project_id) != int(row["id"]):
            raise WorkError(400, "project and project_id refer to different projects")
        return int(row["id"])
    if project_id is None:
        raise WorkError(400, "project (key) or project_id is required")
    pid = _int(project_id, "project_id", minimum=1, required=True)
    row = con.execute("SELECT id FROM work_project WHERE id=?", (pid,)).fetchone()
    if row is None:
        raise WorkError(404, "project not found")
    return int(row["id"])


# --- задачи: создание и изменение ---------------------------------------------

def _validate_parent(con, project_id: int, parent_id, *, task_id: int | None = None):
    if parent_id is None:
        return None
    pid = _int(parent_id, "parent_id", minimum=1, required=True)
    if task_id is not None and pid == int(task_id):
        raise WorkError(400, "task cannot be its own parent")
    row = con.execute(
        "SELECT id, project_id, archived_at FROM work_task WHERE id=?", (pid,)).fetchone()
    if row is None:
        raise WorkError(404, "parent task not found")
    if int(row["project_id"]) != int(project_id):
        raise WorkError(400, "parent task must be in the same project")
    if row["archived_at"] is not None:
        raise WorkError(409, "parent task is archived")
    if task_id is not None:
        cur = pid
        seen = set()
        while cur is not None:
            if cur == int(task_id):
                raise WorkError(400, "parent cycle")
            if cur in seen:
                raise WorkError(400, "parent cycle")
            seen.add(cur)
            up = con.execute("SELECT parent_id FROM work_task WHERE id=?", (cur,)).fetchone()
            if up is None:
                break
            cur = int(up["parent_id"]) if up["parent_id"] is not None else None
    return pid


def create_task(con, data: dict, actor: dict) -> dict:
    actor = _actor(actor)
    project_id = _resolve_project_id(con, data.get("project", ""), data.get("project_id"))
    project = con.execute("SELECT * FROM work_project WHERE id=?", (project_id,)).fetchone()
    if project["status"] != "active":
        raise WorkError(409, "project is archived")
    kind = _enum(data.get("kind", "task"), "kind", TASK_KINDS)
    title = _text(data.get("title"), "title", max_len=_TITLE_MAX, required=True)
    description = _text(data.get("description"), "description", max_len=_TEXT_MAX,
                        strip=False)
    acceptance = _text(data.get("acceptance"), "acceptance", max_len=_TEXT_MAX,
                       strip=False)
    status = _enum(data.get("status", "pending"), "status", TASK_STATUSES)
    if status not in CREATABLE_STATUSES:
        raise WorkError(
            400, "new task status must be one of: " + ", ".join(CREATABLE_STATUSES))
    priority = _priority(data.get("priority", 0))
    stage = _text(data.get("stage"), "stage", max_len=_STAGE_MAX)
    owner = _profile_arg(data.get("owner_profile_slug", ""))
    assignee = _agent_arg(data.get("assignee_agent", ""), "assignee_agent")
    parent_id = _validate_parent(con, project_id, data.get("parent_id"))
    cur, tot = _progress(data.get("progress_current", 0),
                         data.get("progress_total", 0))
    now = now_iso()
    row = con.execute(
        "INSERT INTO work_task(project_id, parent_id, kind, title, description, "
        "acceptance, status, priority, stage, owner_profile_slug, assignee_agent, "
        "progress_current, progress_total, created_by, created_at, updated_at, "
        "version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1) RETURNING id",
        (project_id, parent_id, kind, title, description, acceptance, status,
         priority, stage, owner, assignee, cur, tot, actor["id"], now, now)
    ).fetchone()
    task_id = int(row["id"])
    _insert_event(con, project_id=project_id, task_id=task_id, episode_id="",
                  kind="created", body="",
                  data={"project_key": project["key"], "kind": kind,
                        "title": title, "status": status,
                        "parent_id": parent_id},
                  actor=actor, now=now)
    if status == "blocked":
        _insert_event(con, project_id=project_id, task_id=task_id, episode_id="",
                      kind="blocked", body="",
                      data={"explicit": True, "initial": True},
                      actor=actor, now=now)
    con.commit()
    return {"task": _task_detail(con, task_id)}


def get_task(con, task_id: int) -> dict:
    return {"task": _task_detail(con, int(task_id))}


def _base_task_query(*, include_archived: bool, project_id: int | None,
                     status: str, kind: str, assignee_agent: str,
                     owner_profile_slug: str, episode_id: str, agent_id: str,
                     parent_id: int | None):
    where = []
    params: list = []
    if not include_archived:
        where.append("t.archived_at IS NULL")
        where.append("p.status='active'")
    if project_id is not None:
        where.append("t.project_id=?")
        params.append(int(project_id))
    if status:
        where.append("t.status=?")
        params.append(status)
    if kind:
        where.append("t.kind=?")
        params.append(kind)
    if assignee_agent:
        where.append("t.assignee_agent=?")
        params.append(assignee_agent)
    if owner_profile_slug:
        where.append("t.owner_profile_slug=?")
        params.append(owner_profile_slug)
    if parent_id is not None:
        where.append("t.parent_id=?")
        params.append(int(parent_id))
    if episode_id:
        where.append(
            "EXISTS (SELECT 1 FROM work_task_session ts WHERE ts.task_id=t.id "
            "AND ts.episode_id=?)")
        params.append(episode_id)
    if agent_id:
        where.append(
            "(t.assignee_agent=? OR t.claimed_by=? OR EXISTS ("
            "SELECT 1 FROM work_task_session ts JOIN work_session s "
            "ON s.episode_id=ts.episode_id WHERE ts.task_id=t.id AND s.agent_id=?))")
        params.extend([agent_id, agent_id, agent_id])
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return clause, params


def list_tasks(con, *, project: str = "", project_id: int | None = None,
               status: str = "", kind: str = "", assignee_agent: str = "",
               agent_id: str = "", owner_profile_slug: str = "",
               episode_id: str = "", parent_id: int | None = None,
               ready: bool | None = None, blocked: bool | None = None,
               include_archived: bool = False, limit: int = 50,
               offset: int = 0, order: str = "id") -> dict:
    """Список задач с фильтрами; ready/blocked считаются по графу."""
    if project and project_id is None:
        row = _project_by_key(con, _project_key(project))
        if row is None:
            raise WorkError(404, "project not found")
        project_id = int(row["id"])
    elif project:
        project_id = _resolve_project_id(con, project, project_id)
    if status:
        status = _enum(status, "status", TASK_STATUSES)
    if kind:
        kind = _enum(kind, "kind", TASK_KINDS)
    if assignee_agent:
        assignee_agent = _agent_arg(assignee_agent, "assignee_agent")
    if agent_id:
        agent_id = _agent_arg(agent_id, "agent_id")
    if owner_profile_slug:
        owner_profile_slug = _profile_arg(owner_profile_slug, "owner_profile_slug")
    if episode_id:
        episode_id = _episode(episode_id)
    if parent_id is not None:
        parent_id = _int(parent_id, "parent_id", minimum=1)
    limit = int(limit)
    offset = int(offset)
    clause, params = _base_task_query(
        include_archived=include_archived, project_id=project_id, status=status,
        kind=kind, assignee_agent=assignee_agent,
        owner_profile_slug=owner_profile_slug, episode_id=episode_id,
        agent_id=agent_id, parent_id=parent_id)
    computed = ready is not None or blocked is not None
    if order == "ready":
        order_sql = " ORDER BY t.priority DESC, t.id ASC"
    else:
        order_sql = " ORDER BY t.id ASC"
    base = "FROM work_task t JOIN work_project p ON p.id=t.project_id" + clause
    if computed:
        rows = con.execute("SELECT t.* " + base + order_sql, tuple(params)).fetchall()
        decorated = _decorate_tasks(con, rows)
        if ready is not None:
            decorated = [t for t in decorated if bool(t["ready"]) == bool(ready)]
        if blocked is not None:
            decorated = [t for t in decorated if bool(t["blocked"]) == bool(blocked)]
        total = len(decorated)
        items = decorated[offset: offset + limit]
    else:
        total = int(con.execute("SELECT count(*) AS c " + base,
                                tuple(params)).fetchone()["c"])
        rows = con.execute(
            "SELECT t.* " + base + order_sql + " LIMIT ? OFFSET ?",
            tuple(params) + (limit, offset)).fetchall()
        items = _decorate_tasks(con, rows)
    return {"items": items, "total": total, "limit": limit, "offset": offset,
            "has_more": offset + len(items) < total}


def update_task(con, task_id: int, data: dict, actor: dict,
                expected_version=None) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    if task["archived_at"] is not None:
        raise WorkError(409, "task is archived")
    _version_check(task, expected_version)
    allowed = {"parent_id", "kind", "title", "description", "acceptance",
               "status", "priority", "stage", "owner_profile_slug",
               "assignee_agent", "progress_current", "progress_total"}
    unknown = set(data) - allowed
    if unknown:
        raise WorkError(400, "unknown task field(s): " + ", ".join(sorted(unknown)))
    old = _task_base(task)
    changes = {k: v for k, v in data.items()}
    # валидация полей
    if "parent_id" in changes:
        changes["parent_id"] = _validate_parent(
            con, int(task["project_id"]), changes["parent_id"], task_id=int(task["id"]))
    if "kind" in changes:
        changes["kind"] = _enum(changes["kind"], "kind", TASK_KINDS)
    for field, max_len, req, strip in (
            ("title", _TITLE_MAX, True, True),
            ("description", _TEXT_MAX, False, False),
            ("acceptance", _TEXT_MAX, False, False),
            ("stage", _STAGE_MAX, False, True)):
        if field in changes:
            changes[field] = _text(changes[field], field, max_len=max_len,
                                   required=req, strip=strip)
    if "priority" in changes:
        changes["priority"] = _priority(changes["priority"])
    if "owner_profile_slug" in changes:
        changes["owner_profile_slug"] = _profile_arg(changes["owner_profile_slug"])
    if "assignee_agent" in changes:
        changes["assignee_agent"] = _agent_arg(changes["assignee_agent"], "assignee_agent")
    if "status" in changes:
        changes["status"] = _enum(changes["status"], "status", TASK_STATUSES)
    new_cur, new_tot = _progress(
        changes.get("progress_current", old["progress_current"]),
        changes.get("progress_total", old["progress_total"]),
        old_current=old["progress_current"], old_total=old["progress_total"])
    if "progress_current" in changes:
        changes["progress_current"] = new_cur
    if "progress_total" in changes:
        changes["progress_total"] = new_tot
    # оставляем только реальные изменения
    real = {k: v for k, v in changes.items() if v != old.get(k)}
    if not real:
        return {"task": _task_detail(con, int(task["id"])), "changed": False}
    now = now_iso()
    events: list[tuple[str, str, dict]] = []  # (kind, body, data)
    old_status = old["status"]
    new_status = real.get("status", old_status)
    status_changed = new_status != old_status
    if status_changed and new_status == "done":
        blockers = _open_blocker_ids(con, int(task["id"]))
        if blockers:
            raise WorkError(
                409, "task is blocked by task(s): " + ", ".join(str(b) for b in blockers))
    if status_changed:
        if old_status == "done" and new_status == "cancelled":
            events.append(("cancelled", "", {"from": old_status}))
        elif old_status == "cancelled" and new_status == "done":
            events.append(("reopened", "", {"from": old_status, "status": "done"}))
            events.append(("completed", "", {"from": old_status}))
        elif _closed(old_status) and not _closed(new_status):
            events.append(("reopened", "", {"from": old_status, "status": new_status}))
            if new_status == "blocked":
                events.append(("blocked", "", {"explicit": True}))
        elif not _closed(old_status) and _closed(new_status):
            events.append(("completed" if new_status == "done" else "cancelled",
                           "", {"from": old_status}))
        elif old_status == "blocked" and new_status in ("pending", "active", "paused"):
            events.append(("unblocked", "", {"explicit": True, "status": new_status}))
        elif new_status == "blocked":
            events.append(("blocked", "", {"explicit": True}))
        else:
            events.append(("updated", "", {"fields": {"status": [old_status, new_status]}}))
    if ("progress_current" in real or "progress_total" in real):
        events.append(("progress", "", {
            "current": int(real.get("progress_current", old["progress_current"])),
            "total": int(real.get("progress_total", old["progress_total"]))}))
    if "stage" in real:
        events.append(("stage", "", {"stage": real["stage"]}))
    other_fields = sorted(set(real) - {"status", "progress_current",
                                       "progress_total", "stage"})
    if other_fields:
        events.append(("updated", "", {"fields": other_fields}))
    _update_task_versioned(con, int(task["id"]), int(task["version"]), real, now)
    for kind, body, payload in events:
        _insert_event(con, project_id=int(task["project_id"]), task_id=int(task["id"]),
                      episode_id="", kind=kind, body=body, data=payload,
                      actor=actor, now=now)
    was_blocking = not _closed(old_status) and task["archived_at"] is None
    is_blocking = not _closed(new_status) and task["archived_at"] is None
    if status_changed:
        _propagate_dependents(con, int(task["id"]), was_blocking, is_blocking, actor, now)
    con.commit()
    return {"task": _task_detail(con, int(task["id"])), "changed": True}


def archive_task(con, task_id: int, actor: dict, *, can_admin: bool = False,
                 expected_version=None) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    _version_check(task, expected_version)
    if task["archived_at"] is not None:
        return {"task": _task_detail(con, int(task["id"])), "archived": True,
                "changed": False}
    if not can_admin and task["created_by"] != actor["id"]:
        raise WorkError(403, "only the task owner or an admin can archive a task")
    now = now_iso()
    was_blocking = not _closed(task["status"])
    _update_task_versioned(con, int(task["id"]), int(task["version"]),
                           {"archived_at": now}, now)
    _insert_event(con, project_id=int(task["project_id"]), task_id=int(task["id"]),
                  episode_id="", kind="archived", body="", data={}, actor=actor, now=now)
    _propagate_dependents(con, int(task["id"]), was_blocking, False, actor, now)
    con.commit()
    return {"task": _task_detail(con, int(task["id"])), "archived": True,
            "changed": True}


def restore_task(con, task_id: int, actor: dict, *, can_admin: bool = False,
                 expected_version=None) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    _version_check(task, expected_version)
    if task["archived_at"] is None:
        return {"task": _task_detail(con, int(task["id"])), "archived": False,
                "changed": False}
    if not can_admin and task["created_by"] != actor["id"]:
        raise WorkError(403, "only the task owner or an admin can restore a task")
    now = now_iso()
    is_blocking = not _closed(task["status"])
    _update_task_versioned(con, int(task["id"]), int(task["version"]),
                           {"archived_at": None}, now)
    _insert_event(con, project_id=int(task["project_id"]), task_id=int(task["id"]),
                  episode_id="", kind="restored", body="", data={}, actor=actor, now=now)
    _propagate_dependents(con, int(task["id"]), False, is_blocking, actor, now)
    con.commit()
    return {"task": _task_detail(con, int(task["id"])), "archived": False,
            "changed": True}


# --- claim / release ----------------------------------------------------------

def _claim_ttl(value) -> int:
    if value is None:
        raw = os.environ.get("ANAMNESIS_WORK_CLAIM_TTL", "3600").strip() or "3600"
        try:
            value = int(raw)
        except ValueError:
            value = 3600
    if isinstance(value, bool) or not isinstance(value, int):
        raise WorkError(400, "ttl_seconds must be an integer")
    if value < _MIN_CLAIM_TTL or value > _MAX_CLAIM_TTL:
        raise WorkError(
            400, f"ttl_seconds must be between {_MIN_CLAIM_TTL} and {_MAX_CLAIM_TTL}")
    return int(value)


def claim_task(con, task_id: int, actor: dict, *, agent: str = "",
               ttl_seconds=None, force: bool = False, can_admin: bool = False,
               expected_version=None) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    if task["archived_at"] is not None:
        raise WorkError(409, "task is archived")
    _version_check(task, expected_version)
    claimant = _text(agent, "agent", max_len=128) or actor["id"]
    ttl = _claim_ttl(ttl_seconds)
    if _closed(task["status"]):
        raise WorkError(409, "task is closed")
    if task["status"] not in ("pending", "active"):
        raise WorkError(409, f"task is not claimable in status '{task['status']}'")
    blockers = _open_blocker_ids(con, int(task["id"]))
    if blockers:
        raise WorkError(
            409, "task is blocked by task(s): " + ", ".join(str(b) for b in blockers))
    now_dt = _utcnow()
    now = now_dt.isoformat(timespec="seconds")
    active = _claim_active(task, now_dt)
    existing = task["claimed_by"] or ""
    forced_from = ""
    renewed = False
    if active and existing and existing != claimant:
        if not force:
            raise WorkError(
                409, f"task is already claimed by {existing} until {task['claim_expires_at']}")
        if not can_admin:
            raise WorkError(403, "only an administrator can force a claim")
        forced_from = existing
    elif active and existing == claimant:
        renewed = True
    expires = _iso_after(ttl, now_dt)
    new_status = "active" if task["status"] == "pending" else task["status"]
    fields = {"claimed_by": claimant, "claim_expires_at": expires}
    if new_status != task["status"]:
        fields["status"] = new_status
    _update_task_versioned(con, int(task["id"]), int(task["version"]), fields, now)
    payload = {"agent": claimant, "ttl_seconds": ttl, "expires_at": expires}
    if renewed:
        payload["renewed"] = True
    if forced_from:
        payload["forced_from"] = forced_from
    if existing and not active and not renewed:
        payload["previous"] = existing
    if new_status != task["status"]:
        payload["status"] = new_status
    _insert_event(con, project_id=int(task["project_id"]), task_id=int(task["id"]),
                  episode_id="", kind="claimed", body="", data=payload,
                  actor=actor, now=now)
    con.commit()
    return {"task": _task_detail(con, int(task["id"])),
            "claim": {"claimed_by": claimant, "claim_expires_at": expires,
                      "ttl_seconds": ttl, "renewed": renewed,
                      "forced_from": forced_from}}


def release_task(con, task_id: int, actor: dict, *, agent: str = "",
                 force: bool = False, can_admin: bool = False,
                 expected_version=None) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    if task["archived_at"] is not None:
        raise WorkError(409, "task is archived")
    _version_check(task, expected_version)
    claimant = _text(agent, "agent", max_len=128) or actor["id"]
    existing = task["claimed_by"] or ""
    if not existing:
        return {"task": _task_detail(con, int(task["id"])), "released": False,
                "changed": False}
    now_dt = _utcnow()
    now = now_dt.isoformat(timespec="seconds")
    active = _claim_active(task, now_dt)
    if active and existing != claimant:
        if not force:
            raise WorkError(409, f"task is claimed by {existing}")
        if not can_admin:
            raise WorkError(403, "only an administrator can force a release")
    payload = {"agent": claimant, "previous": existing}
    if not active:
        payload["expired"] = True
    if active and existing != claimant:
        payload["forced"] = True
    _update_task_versioned(con, int(task["id"]), int(task["version"]),
                           {"claimed_by": "", "claim_expires_at": None}, now)
    _insert_event(con, project_id=int(task["project_id"]), task_id=int(task["id"]),
                  episode_id="", kind="released", body="", data=payload,
                  actor=actor, now=now)
    con.commit()
    return {"task": _task_detail(con, int(task["id"])), "released": True,
            "changed": True}


# --- события: явная запись ----------------------------------------------------

def add_event(con, task_id: int, data: dict, actor: dict,
              expected_version=None) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    if task["archived_at"] is not None:
        raise WorkError(409, "task is archived")
    _version_check(task, expected_version)
    kind = _enum(data.get("kind"), "kind", EXPLICIT_EVENT_KINDS)
    body = _text(data.get("body"), "body", max_len=_BODY_MAX, strip=False)
    episode_id = _episode(data["episode_id"]) if data.get("episode_id") else ""
    payload_in = data.get("data")
    payload_json = _data_json(payload_in)
    info: dict = json.loads(payload_json)
    if not body and not info and kind not in ("blocked", "unblocked", "completed",
                                               "reopened", "cancelled"):
        raise WorkError(400, "event needs body or data")
    now = now_iso()
    old_status = str(task["status"])
    new_status = old_status
    updates: dict = {}
    base_data = dict(info)
    # --- прогресс/чекпоинт ---
    if kind in ("progress", "checkpoint"):
        if _closed(old_status):
            raise WorkError(409, "task is closed")
        has_progress = ("current" in base_data or "total" in base_data
                        or "progress_current" in base_data or "progress_total" in base_data)
        if kind == "progress" and not has_progress:
            raise WorkError(400, "progress event needs data.current")
        if has_progress:
            cur_in = base_data.get("current", base_data.get("progress_current"))
            tot_in = base_data.get("total", base_data.get("progress_total"))
            cur, tot = _progress(cur_in, tot_in,
                                 old_current=int(task["progress_current"]),
                                 old_total=int(task["progress_total"]))
            if cur != int(task["progress_current"]):
                updates["progress_current"] = cur
            if tot != int(task["progress_total"]):
                updates["progress_total"] = tot
            base_data["current"] = cur
            base_data["total"] = tot
            base_data.pop("progress_current", None)
            base_data.pop("progress_total", None)
    # --- стадия ---
    if kind == "stage":
        if _closed(old_status):
            raise WorkError(409, "task is closed")
        stage_value = base_data.get("stage")
        if stage_value is None:
            stage_value = body
        stage = _text(stage_value, "stage", max_len=_STAGE_MAX, required=True)
        base_data["stage"] = stage
        if stage != (task["stage"] or ""):
            updates["stage"] = stage
    # --- статусные события ---
    duplicate = False
    if kind == "completed":
        if old_status == "done":
            duplicate = True
        elif old_status == "cancelled":
            raise WorkError(409, "task is cancelled; reopen it first")
        else:
            blockers = _open_blocker_ids(con, int(task["id"]))
            if blockers:
                raise WorkError(
                    409, "task is blocked by task(s): " + ", ".join(str(b) for b in blockers))
            new_status = "done"
            updates["status"] = "done"
    elif kind == "cancelled":
        if old_status == "cancelled":
            duplicate = True
        elif old_status == "done":
            raise WorkError(409, "task is already done; reopen it before cancelling")
        else:
            new_status = "cancelled"
            updates["status"] = "cancelled"
    elif kind == "reopened":
        if not _closed(old_status):
            raise WorkError(409, "task is not closed")
        new_status = "active"
        updates["status"] = "active"
    elif kind == "blocked":
        if _closed(old_status):
            raise WorkError(409, "task is closed; reopen it first")
        if old_status == "blocked":
            duplicate = True
        else:
            new_status = "blocked"
            updates["status"] = "blocked"
            base_data["explicit"] = True
    elif kind == "unblocked":
        if old_status != "blocked":
            raise WorkError(409, "task is not blocked")
        blockers = _open_blocker_ids(con, int(task["id"]))
        if blockers:
            raise WorkError(
                409, "task is still blocked by task(s): " + ", ".join(str(b) for b in blockers))
        new_status = "active"
        updates["status"] = "active"
        base_data["explicit"] = True
    if duplicate:
        return {"task": _task_detail(con, int(task["id"])), "event": None,
                "duplicate": True}
    if kind in ("progress", "checkpoint", "stage") and old_status in ("blocked",):
        # событие прогресса не снимает явный blocked-статус
        pass
    status_changed = new_status != old_status
    # События, меняющие только журнал, тоже увеличивают версию и updated_at.
    _update_task_versioned(con, int(task["id"]), int(task["version"]), updates, now)
    event_id = _insert_event(
        con, project_id=int(task["project_id"]), task_id=int(task["id"]),
        episode_id=episode_id, kind=kind, body=body, data=base_data,
        actor=actor, now=now)
    if status_changed:
        was_blocking = not _closed(old_status)
        is_blocking = not _closed(new_status)
        _propagate_dependents(con, int(task["id"]), was_blocking, is_blocking, actor, now)
    if episode_id:
        con.execute("UPDATE work_session SET last_seen_at=? WHERE episode_id=?",
                    (now, episode_id))
    con.commit()
    event_row = _event_by_id(con, event_id)
    return {"task": _task_detail(con, int(task["id"])),
            "event": _event_dict(event_row), "duplicate": False}


def list_events(con, *, task_id: int | None = None, project: str = "",
                project_id: int | None = None, episode_id: str = "",
                kind: str = "", actor_id: str = "", limit: int = 100,
                before_id: int | None = None, order: str = "desc") -> dict:
    where = []
    params: list = []
    if task_id is not None:
        where.append("task_id=?")
        params.append(int(task_id))
    if project_id is None and project:
        row = _project_by_key(con, _project_key(project))
        if row is None:
            raise WorkError(404, "project not found")
        project_id = int(row["id"])
    if project_id is not None:
        where.append("project_id=?")
        params.append(int(project_id))
    if episode_id:
        where.append("episode_id=?")
        params.append(_episode(episode_id))
    if kind:
        where.append("kind=?")
        params.append(_enum(kind, "kind", EVENT_KINDS))
    if actor_id:
        where.append("actor_id=?")
        params.append(_text(actor_id, "actor_id", max_len=128))
    if before_id is not None:
        where.append("id<?")
        params.append(int(before_id))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    order_sql = " DESC" if str(order).lower() != "asc" else " ASC"
    total = int(con.execute("SELECT count(*) AS c FROM work_event" + clause,
                            tuple(params)).fetchone()["c"])
    rows = con.execute(
        "SELECT * FROM work_event" + clause + " ORDER BY id" + order_sql
        + " LIMIT ?", tuple(params) + (int(limit),)).fetchall()
    items = [_event_dict(r) for r in rows]
    return {"items": items, "total": total, "limit": int(limit),
            "has_more": len(items) == int(limit) and len(items) < total}


def get_event(con, event_id: int) -> dict:
    row = _event_by_id(con, int(event_id))
    if row is None:
        raise WorkError(404, "event not found")
    out = _event_dict(row)
    out["facts"] = _event_facts(con, int(event_id))
    return {"event": out}


def list_task_events(con, task_id: int, *, limit: int = 100,
                     before_id: int | None = None, order: str = "desc",
                     kind: str = "", actor_id: str = "") -> dict:
    _load_task(con, int(task_id))
    return list_events(con, task_id=int(task_id), limit=limit,
                       before_id=before_id, order=order, kind=kind,
                       actor_id=actor_id)


# --- зависимости --------------------------------------------------------------

def add_dependency(con, task_id: int, data: dict, actor: dict) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    if task["archived_at"] is not None:
        raise WorkError(409, "task is archived")
    relation = _enum(data.get("relation", "blocks"), "relation", RELATIONS)
    dep_value = data.get("depends_on", data.get("depends_on_id"))
    dep_id = _int(dep_value, "depends_on", minimum=1, required=True)
    if dep_id == int(task["id"]):
        raise WorkError(400, "task cannot depend on itself")
    other = _load_task(con, dep_id)
    if other["archived_at"] is not None:
        raise WorkError(409, "dependency task is archived")
    if relation in ACYCLIC_RELATIONS and _relation_has_path(
            con, relation, dep_id, int(task["id"])):
        raise WorkError(400, "dependency cycle")
    existing = _edge_exists(con, int(task["id"]), dep_id, relation)
    if existing is not None:
        return {"task": _task_detail(con, int(task["id"])),
                "dependency": _dep_dict(existing), "created": False}
    now = now_iso()
    before = _open_blocker_ids(con, int(task["id"]))
    con.execute(
        "INSERT INTO work_dependency(task_id, depends_on_id, relation, created_by, "
        "created_at) VALUES(?,?,?,?,?)",
        (int(task["id"]), dep_id, relation, actor["id"], now))
    after = _open_blocker_ids(con, int(task["id"]))
    if (relation == "blocks" and task["status"] not in CLOSED_STATUSES
            and task["status"] != "blocked" and not before and after):
        _touch_task(con, int(task["id"]), now)
        _insert_event(con, project_id=int(task["project_id"]), task_id=int(task["id"]),
                      episode_id="", kind="blocked", body="",
                      data={"dependency": True, "blocked_by": after},
                      actor=actor, now=now)
    con.commit()
    existing = _edge_exists(con, int(task["id"]), dep_id, relation)
    return {"task": _task_detail(con, int(task["id"])),
            "dependency": _dep_dict(existing), "created": True}


def list_dependencies(con, task_id: int) -> dict:
    _load_task(con, int(task_id))
    edges = _task_edges(con, int(task_id))
    return {"items": edges["outgoing"], "incoming": edges["incoming"],
            "blocked_by": _open_blocker_ids(con, int(task_id))}


def remove_dependency(con, task_id: int, depends_on_id: int, relation: str,
                      actor: dict) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    if task["archived_at"] is not None:
        raise WorkError(409, "task is archived")
    relation = _enum(relation, "relation", RELATIONS)
    dep_id = _int(depends_on_id, "depends_on", minimum=1, required=True)
    existing = _edge_exists(con, int(task["id"]), dep_id, relation)
    if existing is None:
        raise WorkError(404, "dependency not found")
    now = now_iso()
    before = _open_blocker_ids(con, int(task["id"]))
    con.execute(
        "DELETE FROM work_dependency WHERE task_id=? AND depends_on_id=? AND relation=?",
        (int(task["id"]), dep_id, relation))
    after = _open_blocker_ids(con, int(task["id"]))
    unblocked = False
    if (relation == "blocks" and before and not after
            and task["status"] not in CLOSED_STATUSES
            and task["status"] != "blocked"):
        _touch_task(con, int(task["id"]), now)
        _insert_event(con, project_id=int(task["project_id"]), task_id=int(task["id"]),
                      episode_id="", kind="unblocked", body="",
                      data={"dependency": True, "removed": dep_id, "blocked_by": []},
                      actor=actor, now=now)
        unblocked = True
    con.commit()
    return {"task": _task_detail(con, int(task["id"])),
            "dependency": _dep_dict(existing), "unblocked": unblocked}


# --- сессии -------------------------------------------------------------------

def _session_by_episode(con, episode_id: str):
    return con.execute("SELECT * FROM work_session WHERE episode_id=?",
                       (episode_id,)).fetchone()


def _load_session(con, episode_id: str):
    episode_id = _session_episode(episode_id)
    row = _session_by_episode(con, episode_id)
    if row is None:
        raise WorkError(404, "session not found")
    return row


def _new_session(con, episode_id: str, agent_id: str, title: str, status: str,
                 actor: dict, now: str):
    ended_at = now if status == "ended" else None
    row = con.execute(
        "INSERT INTO work_session(episode_id, agent_id, title, status, started_at, "
        "last_seen_at, ended_at, created_by) VALUES(?,?,?,?,?,?,?,?) RETURNING id",
        (episode_id, agent_id, title, status, now, now, ended_at, actor["id"])).fetchone()
    return int(row["id"])


def create_session(con, data: dict, actor: dict) -> dict:
    actor = _actor(actor)
    episode_id = _session_episode(data.get("episode_id"))
    agent_id = _agent_arg(data.get("agent_id", ""))
    title = _text(data.get("title"), "title", max_len=_TITLE_MAX)
    status = _enum(data.get("status", "active"), "status", SESSION_STATUSES)
    now = now_iso()
    existing = _session_by_episode(con, episode_id)
    if existing is None:
        _new_session(con, episode_id, agent_id, title, status, actor, now)
        created = True
    else:
        updates: dict = {}
        if "agent_id" in data:
            updates["agent_id"] = agent_id
        if "title" in data:
            updates["title"] = title
        if "status" in data:
            updates["status"] = status
        updates["last_seen_at"] = now
        if status == "ended":
            if existing["ended_at"] is None:
                updates["ended_at"] = now
        elif existing["ended_at"] is not None:
            updates["ended_at"] = None
        sets = ", ".join(f"{k}=?" for k in updates)
        con.execute(f"UPDATE work_session SET {sets} WHERE episode_id=?",
                    tuple(updates.values()) + (episode_id,))
        created = False
    con.commit()
    row = _session_by_episode(con, episode_id)
    return {"session": _session_dict(row), "created": created}


def list_sessions(con, *, agent_id: str = "", status: str = "",
                  limit: int = 50, offset: int = 0) -> dict:
    where = []
    params: list = []
    if agent_id:
        where.append("agent_id=?")
        params.append(_agent_arg(agent_id, "agent_id"))
    if status:
        where.append("status=?")
        params.append(_enum(status, "status", SESSION_STATUSES))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total = int(con.execute("SELECT count(*) AS c FROM work_session" + clause,
                            tuple(params)).fetchone()["c"])
    rows = con.execute(
        "SELECT * FROM work_session" + clause
        + " ORDER BY last_seen_at DESC, id DESC LIMIT ? OFFSET ?",
        tuple(params) + (int(limit), int(offset))).fetchall()
    items = [_session_dict(r) for r in rows]
    return {"items": items, "total": total, "limit": int(limit),
            "offset": int(offset), "has_more": int(offset) + len(items) < total}


def get_session(con, episode_id: str) -> dict:
    row = _load_session(con, episode_id)
    out = _session_dict(row)
    links = con.execute(
        "SELECT ts.task_id, ts.role, ts.created_at AS linked_at, t.title, "
        "t.status, t.kind, t.project_id, t.archived_at, t.version "
        "FROM work_task_session ts JOIN work_task t ON t.id=ts.task_id "
        "WHERE ts.episode_id=? ORDER BY CASE ts.role WHEN 'primary' THEN 0 ELSE 1 END, "
        "t.id", (row["episode_id"],)).fetchall()
    tasks = []
    for r in links:
        tasks.append({"task_id": int(r["task_id"]), "role": r["role"],
                      "linked_at": r["linked_at"], "title": r["title"],
                      "status": r["status"], "kind": r["kind"],
                      "project_id": int(r["project_id"]),
                      "archived": r["archived_at"] is not None})
    out["tasks"] = tasks
    return {"session": out}


def list_task_sessions(con, task_id: int) -> dict:
    _load_task(con, int(task_id))
    items = _task_sessions(con, int(task_id))
    return {"items": items, "total": len(items)}


def update_session(con, episode_id: str, data: dict, actor: dict) -> dict:
    _actor(actor)
    row = _load_session(con, episode_id)
    allowed = {"agent_id", "title", "status"}
    unknown = set(data) - allowed
    if unknown:
        raise WorkError(400, "unknown session field(s): " + ", ".join(sorted(unknown)))
    updates: dict = {}
    if "agent_id" in data:
        updates["agent_id"] = _agent_arg(data.get("agent_id", ""))
    if "title" in data:
        updates["title"] = _text(data.get("title"), "title", max_len=_TITLE_MAX)
    new_status = row["status"]
    if "status" in data:
        new_status = _enum(data.get("status"), "status", SESSION_STATUSES)
        if new_status != row["status"]:
            updates["status"] = new_status
            if new_status == "ended":
                if row["ended_at"] is None:
                    updates["ended_at"] = now_iso()
            else:
                updates["ended_at"] = None
    if not updates:
        return {"session": _session_dict(row), "changed": False}
    now = now_iso()
    updates["last_seen_at"] = now
    sets = ", ".join(f"{k}=?" for k in updates)
    con.execute(f"UPDATE work_session SET {sets} WHERE episode_id=?",
                tuple(updates.values()) + (row["episode_id"],))
    con.commit()
    return {"session": _session_dict(_session_by_episode(con, row["episode_id"])),
            "changed": True}


def link_session(con, task_id: int, data: dict, actor: dict,
                 expected_version=None) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    if task["archived_at"] is not None:
        raise WorkError(409, "task is archived")
    _version_check(task, expected_version)
    episode_id = _session_episode(data.get("episode_id"))
    role = _enum(data.get("role", "primary"), "role", SESSION_ROLES)
    session = _session_by_episode(con, episode_id)
    created_session = False
    now = now_iso()
    if session is None:
        agent_id = _agent_arg(data.get("agent_id", "")) or (task["assignee_agent"] or "")
        title = _text(data.get("title"), "title", max_len=_TITLE_MAX)
        _new_session(con, episode_id, agent_id, title, "active", actor, now)
        session = _session_by_episode(con, episode_id)
        created_session = True
    link = con.execute(
        "SELECT role FROM work_task_session WHERE task_id=? AND episode_id=?",
        (int(task["id"]), episode_id)).fetchone()
    changed = False
    created = False
    if link is not None and link["role"] == role:
        if created_session:
            con.commit()
        return {"task": _task_detail(con, int(task["id"])),
                "session": _session_dict(session), "role": role,
                "created_session": created_session, "created": False,
                "changed": False}
    if link is None:
        if role == "primary":
            con.execute(
                "UPDATE work_task_session SET role='supporting' WHERE task_id=? "
                "AND role='primary'", (int(task["id"]),))
        con.execute(
            "INSERT INTO work_task_session(task_id, episode_id, role, created_by, "
            "created_at) VALUES(?,?,?,?,?)",
            (int(task["id"]), episode_id, role, actor["id"], now))
        created = True
        changed = True
        payload = {"episode_id": episode_id, "role": role,
                   "created_session": created_session}
    else:
        if role == "primary":
            con.execute(
                "UPDATE work_task_session SET role='supporting' WHERE task_id=? "
                "AND role='primary' AND episode_id<>?", (int(task["id"]), episode_id))
        con.execute(
            "UPDATE work_task_session SET role=? WHERE task_id=? AND episode_id=?",
            (role, int(task["id"]), episode_id))
        changed = True
        payload = {"episode_id": episode_id, "role": role, "changed": True}
    _update_task_versioned(con, int(task["id"]), int(task["version"]), {}, now)
    _insert_event(con, project_id=int(task["project_id"]), task_id=int(task["id"]),
                  episode_id=episode_id, kind="session_linked", body="",
                  data=payload, actor=actor, now=now)
    con.commit()
    session = _session_by_episode(con, episode_id)
    return {"task": _task_detail(con, int(task["id"])),
            "session": _session_dict(session), "role": role,
            "created_session": created_session, "created": created,
            "changed": changed}


def unlink_session(con, task_id: int, episode_id: str, actor: dict,
                   expected_version=None) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    if task["archived_at"] is not None:
        raise WorkError(409, "task is archived")
    _version_check(task, expected_version)
    episode_id = _session_episode(episode_id)
    link = con.execute(
        "SELECT role FROM work_task_session WHERE task_id=? AND episode_id=?",
        (int(task["id"]), episode_id)).fetchone()
    if link is None:
        raise WorkError(404, "session link not found")
    now = now_iso()
    con.execute("DELETE FROM work_task_session WHERE task_id=? AND episode_id=?",
                (int(task["id"]), episode_id))
    _update_task_versioned(con, int(task["id"]), int(task["version"]), {}, now)
    _insert_event(con, project_id=int(task["project_id"]), task_id=int(task["id"]),
                  episode_id=episode_id, kind="session_unlinked", body="",
                  data={"episode_id": episode_id, "role": link["role"]},
                  actor=actor, now=now)
    con.commit()
    return {"task": _task_detail(con, int(task["id"])), "deleted": True}


# --- связи с фактами ----------------------------------------------------------

def _fact_row(con, fact_id: int):
    return con.execute(
        "SELECT id, topic, kind, text, archived_at FROM facts WHERE id=?",
        (int(fact_id),)).fetchone()


def _fact_summary(row) -> dict:
    return {"id": int(row["id"]), "topic": row["topic"], "kind": row["kind"],
            "text": row["text"], "archived": bool(row["archived_at"])}


def _event_facts(con, event_id: int) -> list[dict]:
    rows = con.execute(
        "SELECT l.fact_id, l.created_at, l.created_by, f.topic, f.kind, f.text, "
        "f.archived_at FROM work_fact_link l JOIN facts f ON f.id=l.fact_id "
        "WHERE l.event_id=? ORDER BY l.fact_id", (int(event_id),)).fetchall()
    out = []
    for r in rows:
        item = _fact_link_fields(r)
        item["created_at"] = r["created_at"]
        item["created_by"] = r["created_by"] or ""
        out.append(item)
    return out


def link_task_fact(con, task_id: int, data: dict, actor: dict) -> dict:
    actor = _actor(actor)
    task = _load_task(con, int(task_id))
    if task["archived_at"] is not None:
        raise WorkError(409, "task is archived")
    fact_id = _int(data.get("fact_id"), "fact_id", minimum=1, required=True)
    fact = _fact_row(con, fact_id)
    if fact is None:
        raise WorkError(404, "fact not found")
    existing = con.execute(
        "SELECT id, created_at, created_by FROM work_fact_link "
        "WHERE task_id=? AND fact_id=?", (int(task["id"]), fact_id)).fetchone()
    if existing is not None:
        return {"fact": _fact_summary(fact), "created": False,
                "link": {"id": int(existing["id"]), "task_id": int(task["id"]),
                         "fact_id": fact_id, "created_at": existing["created_at"],
                         "created_by": existing["created_by"] or ""}}
    now = now_iso()
    row = con.execute(
        "INSERT INTO work_fact_link(task_id, event_id, fact_id, created_by, "
        "created_at) VALUES(?,NULL,?,?,?) RETURNING id",
        (int(task["id"]), fact_id, actor["id"], now)).fetchone()
    con.commit()
    return {"fact": _fact_summary(fact), "created": True,
            "link": {"id": int(row["id"]), "task_id": int(task["id"]),
                     "fact_id": fact_id, "created_at": now,
                     "created_by": actor["id"]}}


def unlink_task_fact(con, task_id: int, fact_id: int) -> dict:
    _load_task(con, int(task_id))
    fid = _int(fact_id, "fact_id", minimum=1, required=True)
    cur = con.execute("DELETE FROM work_fact_link WHERE task_id=? AND fact_id=?",
                      (int(task_id), fid))
    if int(cur.rowcount or 0) == 0:
        raise WorkError(404, "fact link not found")
    con.commit()
    return {"deleted": True, "fact_id": fid}


def list_task_facts(con, task_id: int) -> dict:
    _load_task(con, int(task_id))
    items = _task_facts(con, int(task_id))
    return {"items": items, "total": len(items)}


def link_event_fact(con, event_id: int, data: dict, actor: dict) -> dict:
    actor = _actor(actor)
    event = _event_by_id(con, int(event_id))
    if event is None:
        raise WorkError(404, "event not found")
    fact_id = _int(data.get("fact_id"), "fact_id", minimum=1, required=True)
    fact = _fact_row(con, fact_id)
    if fact is None:
        raise WorkError(404, "fact not found")
    existing = con.execute(
        "SELECT id, created_at, created_by FROM work_fact_link "
        "WHERE event_id=? AND fact_id=?", (int(event_id), fact_id)).fetchone()
    if existing is not None:
        return {"fact": _fact_summary(fact), "created": False,
                "link": {"id": int(existing["id"]), "event_id": int(event_id),
                         "fact_id": fact_id, "created_at": existing["created_at"],
                         "created_by": existing["created_by"] or ""}}
    now = now_iso()
    row = con.execute(
        "INSERT INTO work_fact_link(task_id, event_id, fact_id, created_by, "
        "created_at) VALUES(NULL,?,?,?,?) RETURNING id",
        (int(event_id), fact_id, actor["id"], now)).fetchone()
    con.commit()
    return {"fact": _fact_summary(fact), "created": True,
            "link": {"id": int(row["id"]), "event_id": int(event_id),
                     "fact_id": fact_id, "created_at": now,
                     "created_by": actor["id"]}}


def unlink_event_fact(con, event_id: int, fact_id: int) -> dict:
    if _event_by_id(con, int(event_id)) is None:
        raise WorkError(404, "event not found")
    fid = _int(fact_id, "fact_id", minimum=1, required=True)
    cur = con.execute("DELETE FROM work_fact_link WHERE event_id=? AND fact_id=?",
                      (int(event_id), fid))
    if int(cur.rowcount or 0) == 0:
        raise WorkError(404, "fact link not found")
    con.commit()
    return {"deleted": True, "fact_id": fid}


def list_event_facts(con, event_id: int) -> dict:
    if _event_by_id(con, int(event_id)) is None:
        raise WorkError(404, "event not found")
    items = _event_facts(con, int(event_id))
    return {"items": items, "total": len(items)}


# --- сводка -------------------------------------------------------------------

def stats(con) -> dict:
    tasks_by_status = {s: 0 for s in TASK_STATUSES}
    for r in con.execute(
            "SELECT status, count(*) AS c FROM work_task WHERE archived_at IS NULL "
            "GROUP BY status").fetchall():
        tasks_by_status[str(r["status"])] = int(r["c"])
    archived_tasks = int(con.execute(
        "SELECT count(*) AS c FROM work_task WHERE archived_at IS NOT NULL"
    ).fetchone()["c"])
    projects_by_status = {s: 0 for s in PROJECT_STATUSES}
    for r in con.execute(
            "SELECT status, count(*) AS c FROM work_project GROUP BY status").fetchall():
        projects_by_status[str(r["status"])] = int(r["c"])
    sessions_by_status = {s: 0 for s in SESSION_STATUSES}
    for r in con.execute(
            "SELECT status, count(*) AS c FROM work_session GROUP BY status").fetchall():
        sessions_by_status[str(r["status"])] = int(r["c"])
    events_total = int(con.execute("SELECT count(*) AS c FROM work_event").fetchone()["c"])
    ready_total = list_tasks(con, ready=True, limit=1)["total"]
    return {"tasks": {"by_status": tasks_by_status, "open": sum(
                tasks_by_status[s] for s in OPEN_STATUSES),
              "archived": archived_tasks, "ready": ready_total},
            "projects": {"by_status": projects_by_status},
            "sessions": {"by_status": sessions_by_status},
            "events": events_total,
            "fact_links": int(con.execute(
                "SELECT count(*) AS c FROM work_fact_link").fetchone()["c"])}
