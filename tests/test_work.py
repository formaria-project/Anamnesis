"""Этап 4: проекты, задачи, зависимости, ready/claim, сессии и журнал."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import anamnesis as mod


def _h(token: str = "", team: str = "") -> dict:
    headers: dict[str, str] = {}
    if token:
        headers["X-Context-Token"] = token
    if team:
        headers["X-Context-Team"] = team
    return headers


def _project(client, key: str = "alpha", headers: dict | None = None,
             **extra) -> dict:
    body = {"key": key, "name": key.title(), **extra}
    r = client.post("/work/projects", json=body, headers=headers or {})
    assert r.status_code == 200, r.text
    return r.json()["project"]


def _task(client, project: str = "alpha", headers: dict | None = None,
          **extra) -> dict:
    body = {"project": project, "title": "Задача", **extra}
    r = client.post("/work/tasks", json=body, headers=headers or {})
    assert r.status_code == 200, r.text
    return r.json()["task"]


def _event(client, task_id: int, kind: str, headers: dict | None = None,
           **extra) -> dict:
    body = {"kind": kind, **extra}
    r = client.post(f"/work/tasks/{task_id}/events", json=body,
                    headers=headers or {})
    assert r.status_code == 200, r.text
    return r.json()


def _setup_team(client) -> dict:
    """Команда acme: ed/ed2 — editor, ro — reader, ad — admin; их токены."""
    assert client.post("/platform/teams", json={
        "slug": "acme", "name": "Acme"}).status_code == 200
    roles = {"ed": ("editor", "editor"), "ed2": ("editor", "editor"),
             "ro": ("reader", "reader"), "ad": ("admin", "admin")}
    for slug, (member_role, _) in roles.items():
        r = client.post("/platform/profiles", json={
            "slug": slug, "name": slug, "team": "acme",
            "role": member_role})
        assert r.status_code == 200, r.text
    tokens = {}
    for slug, (_, token_role) in roles.items():
        r = client.post("/platform/tokens", json={
            "profile": slug, "role": token_role, "name": f"{slug}-laptop"})
        assert r.status_code == 200, r.text
        tokens[slug] = r.json()["token"]
    return tokens


# --- проекты и задачи ---------------------------------------------------------


def test_legacy_actor_projects_tasks_and_events(client):
    assert client.get("/work/stats").json()["tasks"]["by_status"]["pending"] == 0
    assert client.get("/work/projects").json()["items"] == []
    assert client.get("/work/ready").json()["items"] == []

    project = _project(client, "alpha", name="")
    assert project["key"] == "alpha" and project["name"] == "alpha"
    assert project["status"] == "active"
    assert project["created_by"] == "legacy-token"
    assert project["created_at"].endswith("+00:00")

    detail = client.get("/work/projects/alpha").json()["project"]
    assert detail["task_counts"]["pending"] == 0
    assert detail["open_tasks"] == 0
    assert client.get("/work/projects/missing").status_code == 404
    assert client.get("/work/projects/bad!").status_code == 400

    ev = client.get("/work/projects/alpha/events").json()
    assert ev["total"] == 1 and ev["items"][0]["kind"] == "created"
    assert ev["items"][0]["actor_kind"] == "system"
    assert ev["items"][0]["actor_id"] == "legacy-token"
    assert ev["items"][0]["task_id"] is None
    assert ev["items"][0]["data"]["project_key"] == "alpha"

    task = _task(client, "alpha", title="Сделать этап", description="Текст",
                 acceptance="Критерий", kind="goal", priority=70,
                 owner_profile_slug="alice", assignee_agent="agent-1")
    assert task["project_id"] == project["id"]
    assert task["project_key"] == "alpha" and task["project_status"] == "active"
    assert task["kind"] == "goal" and task["status"] == "pending"
    assert task["priority"] == 70 and task["stage"] == ""
    assert task["owner_profile_slug"] == "alice"
    assert task["assignee_agent"] == "agent-1"
    assert task["created_by"] == "legacy-token"
    assert task["version"] == 1
    assert task["ready"] is True and task["blocked"] is False
    assert task["blocked_by"] == [] and task["claim_active"] is False
    assert task["sessions"] == [] and task["facts"] == []
    assert task["dependencies"] == [] and task["dependents"] == []
    assert task["events_count"] == 1

    listed = client.get("/work/tasks", params={"project": "alpha"}).json()
    assert listed["total"] == 1 and listed["items"][0]["id"] == task["id"]
    assert listed["has_more"] is False
    ready = client.get("/work/ready").json()
    assert [t["id"] for t in ready["items"]] == [task["id"]]
    assert client.get("/work/tasks/999999").status_code == 404

    stats = client.get("/work/stats").json()
    assert stats["tasks"]["by_status"]["pending"] == 1
    assert stats["tasks"]["open"] == 1 and stats["tasks"]["ready"] == 1
    assert stats["projects"]["by_status"]["active"] == 1
    assert stats["events"] == 2

    evs = client.get(f"/work/tasks/{task['id']}/events").json()
    assert evs["total"] == 1
    item = evs["items"][0]
    assert item["kind"] == "created" and item["task_id"] == task["id"]
    assert item["actor_kind"] == "system"
    assert item["actor_id"] == "legacy-token"
    assert item["data"]["project_key"] == "alpha"
    assert item["data"]["title"] == "Сделать этап"
    assert client.get(f"/work/events/{item['id']}").json()["event"]["id"] == item["id"]
    assert client.get("/work/events/999999").status_code == 404


def test_project_crud_archive_and_validation(client):
    project = _project(client, "alpha", name="Alpha", description="Описание")
    assert client.post("/work/projects", json={"key": "alpha"}).status_code == 409
    assert client.post("/work/projects", json={"key": "Bad Key"}).status_code == 400
    assert client.post("/work/projects", json={"key": "x" * 65}).status_code == 422
    assert client.post("/work/projects", json={"key": "beta"}).status_code == 200

    r = client.patch("/work/projects/alpha", json={
        "name": "Alpha 2", "description": "Новое"})
    assert r.status_code == 200, r.text
    upd = r.json()["project"]
    assert upd["name"] == "Alpha 2" and upd["description"] == "Новое"
    # no-op PATCH не добавляет событие
    before = client.get("/work/projects/alpha/events").json()["total"]
    assert client.patch("/work/projects/alpha", json={
        "name": "Alpha 2"}).status_code == 200
    assert client.get("/work/projects/alpha/events").json()["total"] == before
    assert client.patch("/work/projects/alpha", json={
        "status": "broken"}).status_code == 400
    assert client.patch("/work/projects/alpha", json={
        "status": "active"}).status_code == 200

    task = _task(client, "alpha", title="Открытая")
    r = client.delete("/work/projects/alpha")
    assert r.status_code == 409
    assert "open task" in r.json()["detail"]
    # Закрытая (не архивная) задача не мешает архивации проекта.
    assert client.patch(f"/work/tasks/{task['id']}", json={
        "status": "done"}).status_code == 200
    r = client.delete("/work/projects/alpha")
    assert r.status_code == 200, r.text
    assert r.json()["project"]["status"] == "archived"
    assert [p["key"] for p in client.get("/work/projects").json()["items"]] == ["beta"]
    allp = client.get("/work/projects", params={
        "include_archived": True}).json()["items"]
    assert {p["key"] for p in allp} == {"alpha", "beta"}
    arch = client.get("/work/projects", params={"status": "archived"}).json()
    assert [p["key"] for p in arch["items"]] == ["alpha"]
    assert client.get("/work/projects/alpha").json()["project"]["status"] == "archived"
    assert client.post("/work/tasks", json={
        "project": "alpha", "title": "Нельзя"}).status_code == 409
    # archived-проект не попадает в ready/список задач по умолчанию
    assert client.get("/work/ready").json()["total"] == 0
    assert client.get("/work/tasks").json()["total"] == 0

    r = client.patch("/work/projects/alpha", json={"status": "active"})
    assert r.status_code == 200 and r.json()["project"]["status"] == "active"
    kinds = [e["kind"] for e in client.get(
        "/work/projects/alpha/events", params={"order": "asc"}).json()["items"]]
    assert kinds == ["created", "updated", "created", "completed",
                     "archived", "restored"]


def test_task_crud_filters_ready_order_and_versioning(client):
    _project(client, "alpha")
    _project(client, "beta")
    parent = _task(client, "alpha", title="Родитель", kind="goal")
    first = _task(client, "alpha", title="Первая", priority=10,
                  assignee_agent="agent-a", stage="idea")
    second = _task(client, "alpha", title="Вторая", priority=90,
                   kind="bug", assignee_agent="agent-b")
    other = _task(client, "beta", title="Чужая")
    child = _task(client, "alpha", title="Дочерняя", parent_id=parent["id"])

    assert child["parent_id"] == parent["id"]
    assert [t["id"] for t in client.get("/work/tasks", params={
        "parent_id": parent["id"]}).json()["items"]] == [child["id"]]
    assert [t["id"] for t in client.get("/work/tasks", params={
        "project": "beta"}).json()["items"]] == [other["id"]]
    assert [t["id"] for t in client.get("/work/tasks", params={
        "kind": "bug"}).json()["items"]] == [second["id"]]
    assert [t["id"] for t in client.get("/work/tasks", params={
        "assignee_agent": "agent-a"}).json()["items"]] == [first["id"]]
    assert client.get("/work/tasks", params={"status": "nope"}).status_code == 400
    assert client.get("/work/tasks", params={"kind": "nope"}).status_code == 400
    assert client.get("/work/tasks", params={"project": "nope"}).status_code == 404
    assert client.get("/work/tasks", params={"order": "nope"}).status_code == 422
    # order=ready: по приоритету, затем по id
    ordered = client.get("/work/tasks", params={
        "order": "ready", "status": "pending"}).json()["items"]
    assert [t["id"] for t in ordered][:3] == [second["id"], first["id"], parent["id"]]
    assert client.get("/work/ready").json()["items"][0]["id"] == second["id"]

    # PATCH + версия
    r = client.patch(f"/work/tasks/{first['id']}", json={
        "title": "Первая (изм.)", "priority": 40, "stage": "build",
        "progress_current": 1, "progress_total": 4})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True
    updated = r.json()["task"]
    assert updated["title"] == "Первая (изм.)" and updated["priority"] == 40
    assert updated["stage"] == "build"
    assert updated["progress_current"] == 1 and updated["progress_total"] == 4
    assert updated["version"] == 2
    # устаревшая версия → 409, ничего не меняется
    r = client.patch(f"/work/tasks/{first['id']}", json={
        "title": "Не пройдёт", "version": 1})
    assert r.status_code == 409
    assert client.get(f"/work/tasks/{first['id']}").json()["task"]["title"] == "Первая (изм.)"
    # If-Match работает и в кавычках, и без
    r = client.patch(f"/work/tasks/{first['id']}", headers={"If-Match": '"2"'},
                     json={"title": "По If-Match"})
    assert r.status_code == 200, r.text
    assert r.json()["task"]["version"] == 3
    r = client.patch(f"/work/tasks/{first['id']}", headers={"If-Match": "W/2"},
                     json={"title": "Устарело"})
    assert r.status_code == 409
    assert client.patch(f"/work/tasks/{first['id']}", headers={
        "If-Match": "not-a-number"}, json={"title": "X"}).status_code == 400
    assert client.patch(f"/work/tasks/{first['id']}", headers={
        "If-Match": "3"}, json={"title": "X", "version": 2}).status_code == 400
    # no-op PATCH не меняет версию
    r = client.patch(f"/work/tasks/{first['id']}", json={
        "title": "По If-Match", "version": 3})
    assert r.status_code == 200 and r.json()["changed"] is False
    assert r.json()["task"]["version"] == 3
    # неверные значения
    assert client.patch(f"/work/tasks/{first['id']}", json={
        "priority": 101}).status_code == 422
    assert client.patch(f"/work/tasks/{first['id']}", json={
        "progress_total": 0, "progress_current": 5}).status_code == 400
    assert client.patch(f"/work/tasks/{first['id']}", json={
        "unknown": "x"}).status_code == 422
    assert client.post("/work/tasks", json={
        "project": "alpha", "title": "Плохой статус",
        "status": "done"}).status_code == 400
    assert client.post("/work/tasks", json={
        "project": "alpha", "title": ""}).status_code == 422
    assert client.post("/work/tasks", json={
        "project": "nope", "title": "X"}).status_code == 404
    assert client.delete(f"/work/tasks/{first['id']}", params={
        "version": 1}).status_code == 409
    kinds = [e["kind"] for e in client.get(
        f"/work/tasks/{first['id']}/events", params={"order": "asc"}).json()["items"]]
    assert kinds == ["created", "progress", "stage", "updated", "updated"]


def test_parent_tree_validation(client):
    _project(client, "alpha")
    _project(client, "beta")
    root = _task(client, "alpha", title="Корень", kind="goal")
    child = _task(client, "alpha", title="Ребёнок", parent_id=root["id"])
    grand = _task(client, "alpha", title="Внук", parent_id=child["id"])
    foreign = _task(client, "beta", title="Чужая")
    assert child["parent_id"] == root["id"]
    assert grand["parent_id"] == child["id"]
    # цикл parent и чужой проект
    r = client.patch(f"/work/tasks/{root['id']}", json={"parent_id": grand["id"]})
    assert r.status_code == 400 and "parent cycle" in r.json()["detail"]
    r = client.patch(f"/work/tasks/{root['id']}", json={"parent_id": root["id"]})
    assert r.status_code == 400
    r = client.patch(f"/work/tasks/{root['id']}", json={"parent_id": foreign["id"]})
    assert r.status_code == 400
    r = client.post("/work/tasks", json={
        "project": "alpha", "title": "X", "parent_id": 999999})
    assert r.status_code == 404
    # снять parent можно явным null
    r = client.patch(f"/work/tasks/{grand['id']}", json={"parent_id": None})
    assert r.status_code == 200 and r.json()["task"]["parent_id"] is None
    # архивный родитель запрещён
    assert client.delete(f"/work/tasks/{child['id']}").status_code == 200
    r = client.post("/work/tasks", json={
        "project": "alpha", "title": "Y", "parent_id": child["id"]})
    assert r.status_code == 409


def test_dependencies_blocking_cycles_and_auto_events(client):
    _project(client, "alpha")
    a = _task(client, "alpha", title="A")
    b = _task(client, "alpha", title="B")
    c = _task(client, "alpha", title="C")

    r = client.post(f"/work/tasks/{b['id']}/dependencies",
                    json={"depends_on": a["id"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] is True
    assert body["dependency"]["task_id"] == b["id"]
    assert body["dependency"]["depends_on_id"] == a["id"]
    assert body["dependency"]["relation"] == "blocks"
    bt = body["task"]
    assert bt["blocked"] is True and bt["blocked_by"] == [a["id"]]
    assert bt["ready"] is False
    # дубликат связи идемпотентен
    r = client.post(f"/work/tasks/{b['id']}/dependencies",
                    json={"depends_on_id": a["id"], "relation": "blocks"})
    assert r.status_code == 200 and r.json()["created"] is False
    # автоматическое событие blocked с зависимостью
    evs = client.get(f"/work/tasks/{b['id']}/events",
                     params={"order": "asc"}).json()["items"]
    auto = [e for e in evs if e["kind"] == "blocked"]
    assert len(auto) == 1 and auto[0]["data"]["dependency"] is True
    assert auto[0]["data"]["blocked_by"] == [a["id"]]
    # B недоступна для ready и claim, завершение блокируется
    assert [t["id"] for t in client.get("/work/ready").json()["items"]] == [
        a["id"], c["id"]]
    assert client.post(f"/work/tasks/{b['id']}/claim", json={}).status_code == 409
    r = client.patch(f"/work/tasks/{b['id']}", json={"status": "done"})
    assert r.status_code == 409 and str(a["id"]) in r.json()["detail"]
    r = client.post(f"/work/tasks/{b['id']}/events", json={"kind": "completed"})
    assert r.status_code == 409 and str(a["id"]) in r.json()["detail"]

    # цикл blocks запрещён
    r = client.post(f"/work/tasks/{a['id']}/dependencies",
                    json={"depends_on": b["id"]})
    assert r.status_code == 400 and "cycle" in r.json()["detail"]
    # self-зависимость и несуществующая задача
    assert client.post(f"/work/tasks/{a['id']}/dependencies",
                       json={"depends_on": a["id"]}).status_code == 400
    assert client.post(f"/work/tasks/{a['id']}/dependencies",
                       json={"depends_on": 999999}).status_code == 404
    assert client.post(f"/work/tasks/{a['id']}/dependencies",
                       json={"depends_on": b["id"], "relation": "nope"}).status_code == 400
    assert client.post(f"/work/tasks/{a['id']}/dependencies",
                       json={}).status_code == 422

    # relates допускает цикл
    assert client.post(f"/work/tasks/{a['id']}/dependencies",
                       json={"depends_on": b["id"], "relation": "relates"}).status_code == 200
    assert client.post(f"/work/tasks/{b['id']}/dependencies",
                       json={"depends_on": a["id"], "relation": "relates"}).status_code == 200

    # D зависима от B: цепочка A ← B ← D
    d = _task(client, "alpha", title="D")
    assert client.post(f"/work/tasks/{d['id']}/dependencies",
                       json={"depends_on": b["id"]}).status_code == 200
    assert client.get(f"/work/tasks/{d['id']}").json()["task"]["blocked"] is True

    # Закрытие A авторазблокирует B, но не D (B ещё открыта)
    r = client.patch(f"/work/tasks/{a['id']}", json={"status": "done"})
    assert r.status_code == 200 and r.json()["task"]["status"] == "done"
    bt = client.get(f"/work/tasks/{b['id']}").json()["task"]
    assert bt["blocked"] is False and bt["ready"] is True
    assert client.get(f"/work/tasks/{d['id']}").json()["task"]["blocked"] is True
    evs = client.get(f"/work/tasks/{b['id']}/events",
                     params={"order": "asc"}).json()["items"]
    assert [e["kind"] for e in evs][-1] == "unblocked"
    assert evs[-1]["data"]["dependency"] is True

    # Удаление связи снимает блокировку и пишет unblocked
    r = client.delete(f"/work/tasks/{d['id']}/dependencies/{b['id']}")
    assert r.status_code == 200 and r.json()["unblocked"] is True
    dt = client.get(f"/work/tasks/{d['id']}").json()["task"]
    assert dt["blocked"] is False and dt["blocked_by"] == []
    assert client.delete(f"/work/tasks/{d['id']}/dependencies/{b['id']}").status_code == 404
    # Список зависимостей: outgoing/incoming/blocked_by
    dep = client.get(f"/work/tasks/{b['id']}/dependencies").json()
    assert dep["blocked_by"] == []
    assert {(e["depends_on_id"], e["relation"]) for e in dep["items"]} == {
        (a["id"], "blocks"), (a["id"], "relates")}
    incoming = client.get(f"/work/tasks/{a['id']}/dependencies").json()["incoming"]
    assert {(e["task_id"], e["relation"]) for e in incoming} == {
        (b["id"], "blocks"), (b["id"], "relates")}
    assert client.get("/work/tasks/999999/dependencies").status_code == 404

    # Архивация блокера тоже разблокирует зависимого
    e = _task(client, "alpha", title="E")
    f = _task(client, "alpha", title="F")
    assert client.post(f"/work/tasks/{f['id']}/dependencies",
                       json={"depends_on": e["id"]}).status_code == 200
    assert client.delete(f"/work/tasks/{e['id']}").status_code == 200
    ft = client.get(f"/work/tasks/{f['id']}").json()["task"]
    assert ft["blocked"] is False and ft["ready"] is True
    # на архивную задачу нельзя сослаться
    assert client.post(f"/work/tasks/{f['id']}/dependencies",
                       json={"depends_on": e["id"]}).status_code == 409


def test_claim_release_ttl_expiry_and_force(client):
    tokens = _setup_team(client)
    ed = _h(tokens["ed"], "acme")
    ed2 = _h(tokens["ed2"], "acme")
    ad = _h(tokens["ad"], "acme")
    _project(client, "ops", headers=ed)
    task = _task(client, "ops", headers=ed, title="Захватить")
    tid = task["id"]

    r = client.post(f"/work/tasks/{tid}/claim", headers=ed,
                    json={"agent": "worker-a", "ttl_seconds": 60})
    assert r.status_code == 200, r.text
    claim = r.json()["claim"]
    assert claim["claimed_by"] == "worker-a" and claim["ttl_seconds"] == 60
    assert claim["renewed"] is False and claim["forced_from"] == ""
    t = r.json()["task"]
    assert t["status"] == "active" and t["claimed_by"] == "worker-a"
    assert t["claim_active"] is True and t["claim_expired"] is False
    assert t["claim_expires_at"] and t["version"] == 2
    assert t["ready"] is False
    assert tid not in [x["id"] for x in client.get(
        "/work/ready", headers=ed).json()["items"]]

    # повторный claim тем же агентом — продление
    r = client.post(f"/work/tasks/{tid}/claim", headers=ed,
                    json={"agent": "worker-a", "ttl_seconds": 60})
    assert r.status_code == 200 and r.json()["claim"]["renewed"] is True
    assert r.json()["task"]["version"] == 3
    # чужой claim → 409; force без admin → 403
    r = client.post(f"/work/tasks/{tid}/claim", headers=ed2,
                    json={"agent": "worker-z"})
    assert r.status_code == 409 and "worker-a" in r.json()["detail"]
    r = client.post(f"/work/tasks/{tid}/claim", headers=ed2,
                    json={"agent": "worker-z", "force": True})
    assert r.status_code == 403
    # тот же актор без agent — другое имя claimant → 409
    assert client.post(f"/work/tasks/{tid}/claim", headers=ed,
                       json={}).status_code == 409
    # админ может перехватить force
    r = client.post(f"/work/tasks/{tid}/claim", headers=ad,
                    json={"agent": "worker-b", "force": True})
    assert r.status_code == 200, r.text
    assert r.json()["claim"]["forced_from"] == "worker-a"
    assert r.json()["task"]["claimed_by"] == "worker-b"
    # чужой release → 409, force без admin → 403
    assert client.post(f"/work/tasks/{tid}/release", headers=ed2,
                       json={"agent": "worker-z"}).status_code == 409
    assert client.post(f"/work/tasks/{tid}/release", headers=ed2,
                       json={"agent": "worker-z", "force": True}).status_code == 403
    r = client.post(f"/work/tasks/{tid}/release", headers=ad,
                    json={"agent": "worker-b", "force": True})
    assert r.status_code == 200 and r.json()["released"] is True
    t = r.json()["task"]
    assert t["claimed_by"] == "" and t["claim_expires_at"] is None
    assert t["claim_active"] is False and t["ready"] is True
    r = client.post(f"/work/tasks/{tid}/release", headers=ad, json={})
    assert r.status_code == 200 and r.json()["released"] is False
    assert r.json()["changed"] is False

    # истечение TTL: истёкший claim не active, не мешает ready и перехвату
    assert client.post(f"/work/tasks/{tid}/claim", headers=ed,
                       json={"agent": "worker-c"}).status_code == 200
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(
        timespec="seconds")
    con = mod._conn_for_tenant(mod._team_store_tenant("acme"))
    try:
        con.execute("UPDATE work_task SET claim_expires_at=? WHERE id=?",
                    (past, tid))
        con.commit()
    finally:
        con.close()
    t = client.get(f"/work/tasks/{tid}", headers=ed).json()["task"]
    assert t["claim_active"] is False and t["claim_expired"] is True
    assert t["ready"] is True
    assert tid in [x["id"] for x in client.get(
        "/work/ready", headers=ed).json()["items"]]
    r = client.post(f"/work/tasks/{tid}/claim", headers=ed2,
                    json={"agent": "worker-d"})
    assert r.status_code == 200, r.text
    assert r.json()["claim"]["claimed_by"] == "worker-d"
    assert r.json()["claim"]["forced_from"] == ""

    # ошибки валидации TTL/force
    assert client.post(f"/work/tasks/{tid}/claim", headers=ed,
                       json={"ttl_seconds": 5}).status_code == 422
    assert client.post(f"/work/tasks/{tid}/claim", headers=ed,
                       json={"ttl_seconds": 700000}).status_code == 422
    assert client.post("/work/tasks/999999/claim", headers=ed,
                       json={}).status_code == 404

    # события claim/release идут в журнал с actor токена
    evs = client.get(f"/work/tasks/{tid}/events", headers=ed,
                     params={"order": "asc", "kind": "claimed"}).json()["items"]
    assert len(evs) >= 3
    assert evs[0]["actor_kind"] == "agent"
    assert evs[0]["actor_id"] == task["created_by"]
    assert evs[0]["actor_name"] == "ed-laptop"
    forced = [e for e in evs if e["data"].get("forced_from")]
    assert forced and forced[0]["data"]["forced_from"] == "worker-a"
    rel = client.get(f"/work/tasks/{tid}/events", headers=ed,
                     params={"order": "asc", "kind": "released"}).json()["items"]
    assert rel and rel[-1]["data"]["agent"] == "worker-b"


def test_status_events_journal_idempotency_and_pagination(client):
    _project(client, "journal")
    task = _task(client, "journal", title="Журнал")
    tid = task["id"]
    assert _event(client, tid, "progress", data={
        "current": 1, "total": 4})["task"]["progress_current"] == 1
    r = _event(client, tid, "checkpoint", body="Половина",
               data={"current": 2, "total": 4}, episode_id="ep-1")
    assert r["task"]["progress_current"] == 2
    assert r["event"]["kind"] == "checkpoint" and r["event"]["body"] == "Половина"
    assert r["event"]["episode_id"] == "ep-1"
    assert r["event"]["data"] == {"current": 2, "total": 4}
    r = _event(client, tid, "stage", data={"stage": "review"}, body="На ревью")
    assert r["task"]["stage"] == "review"
    r = _event(client, tid, "commented", body="Заметка")
    assert r["event"]["body"] == "Заметка"
    # ошибки явных событий
    assert client.post(f"/work/tasks/{tid}/events", json={
        "kind": "progress"}).status_code == 400
    assert client.post(f"/work/tasks/{tid}/events", json={
        "kind": "commented"}).status_code == 400
    assert client.post(f"/work/tasks/{tid}/events", json={
        "kind": "nope", "body": "x"}).status_code == 400
    assert client.post(f"/work/tasks/{tid}/events", json={
        "kind": "commented", "body": "x", "extra": 1}).status_code == 422
    # version conflict на событии
    v = client.get(f"/work/tasks/{tid}").json()["task"]["version"]
    assert client.post(f"/work/tasks/{tid}/events", json={
        "kind": "commented", "body": "Конфликт", "version": v - 1}).status_code == 409

    # completed идемпотентен
    before = client.get(f"/work/tasks/{tid}/events").json()["total"]
    r = _event(client, tid, "completed")
    assert r["task"]["status"] == "done" and r["duplicate"] is False
    assert r["event"]["kind"] == "completed"
    done_version = r["task"]["version"]
    r = _event(client, tid, "completed")
    assert r["duplicate"] is True and r["event"] is None
    assert r["task"]["version"] == done_version
    assert client.get(f"/work/tasks/{tid}/events").json()["total"] == before + 1
    # cancelled на done → 409; reopened возвращает в active
    assert client.post(f"/work/tasks/{tid}/events", json={
        "kind": "cancelled"}).status_code == 409
    r = _event(client, tid, "reopened")
    assert r["task"]["status"] == "active"
    assert client.post(f"/work/tasks/{tid}/events", json={
        "kind": "reopened"}).status_code == 409
    # blocked идемпотентен, прогресс не снимает явный blocked
    r = _event(client, tid, "blocked")
    assert r["task"]["status"] == "blocked"
    r = _event(client, tid, "blocked")
    assert r["duplicate"] is True and r["event"] is None
    r = _event(client, tid, "progress", data={"current": 3, "total": 4})
    assert r["task"]["status"] == "blocked"
    assert r["task"]["progress_current"] == 3
    r = _event(client, tid, "unblocked")
    assert r["task"]["status"] == "active"
    assert client.post(f"/work/tasks/{tid}/events", json={
        "kind": "unblocked"}).status_code == 409
    # PATCH-переходы тоже пишут события
    r = client.patch(f"/work/tasks/{tid}", json={"status": "paused"})
    assert r.status_code == 200
    r = client.patch(f"/work/tasks/{tid}", json={"status": "done"})
    assert r.status_code == 200
    r = client.patch(f"/work/tasks/{tid}", json={"status": "cancelled"})
    assert r.status_code == 200 and r.json()["task"]["status"] == "cancelled"
    r = client.patch(f"/work/tasks/{tid}", json={"status": "done"})
    assert r.status_code == 200 and r.json()["task"]["status"] == "done"

    # журнал — единая лента; сортировка и before_id
    all_ev = client.get(f"/work/tasks/{tid}/events", params={
        "order": "asc"}).json()
    kinds = [e["kind"] for e in all_ev["items"]]
    assert kinds == [
        "created", "progress", "checkpoint", "stage", "commented",
        "completed", "reopened", "blocked", "progress", "unblocked",
        "updated", "completed", "cancelled", "reopened", "completed"]
    assert all(e["actor_id"] == "legacy-token" for e in all_ev["items"])
    assert all(e["task_id"] == tid for e in all_ev["items"])
    assert client.get(f"/work/tasks/{tid}").json()["task"]["events_count"] == len(kinds)
    page1 = client.get(f"/work/tasks/{tid}/events", params={"limit": 3}).json()
    assert len(page1["items"]) == 3 and page1["has_more"] is True
    ids1 = [e["id"] for e in page1["items"]]
    assert ids1 == sorted(ids1, reverse=True)
    assert ids1[0] == all_ev["items"][-1]["id"]
    page2 = client.get(f"/work/tasks/{tid}/events", params={
        "limit": 3, "before_id": ids1[-1]}).json()
    assert page2["items"] and all(e["id"] < ids1[-1] for e in page2["items"])
    # общая лента /work/events и фильтры
    glob = client.get("/work/events", params={"project": "journal"}).json()
    assert glob["total"] == len(kinds) + 1  # + created проекта
    only_done = client.get("/work/events", params={
        "project": "journal", "kind": "completed"}).json()
    assert only_done["total"] == 3
    assert all(e["kind"] == "completed" for e in only_done["items"])
    by_episode = client.get("/work/events", params={
        "project": "journal", "episode_id": "ep-1"}).json()
    assert [e["kind"] for e in by_episode["items"]] == ["checkpoint"]
    assert client.get("/work/events", params={"kind": "nope"}).status_code == 400
    assert client.get("/work/events", params={"project": "nope"}).status_code == 404


def test_sessions_task_links_and_replacement(client):
    _project(client, "sessions")
    task = _task(client, "sessions", title="С сессиями")
    tid = task["id"]

    r = client.post("/work/sessions", json={
        "episode_id": "sess-1", "agent_id": "agent-a", "title": "Первая"})
    assert r.status_code == 200, r.text
    s = r.json()["session"]
    assert r.json()["created"] is True
    assert s["episode_id"] == "sess-1" and s["agent_id"] == "agent-a"
    assert s["title"] == "Первая" and s["status"] == "active"
    assert s["ended_at"] is None and s["started_at"] and s["last_seen_at"]
    # повторный POST — upsert: переданные поля обновляются, остальные нет
    r = client.post("/work/sessions", json={
        "episode_id": "sess-1", "title": "Вторая"})
    assert r.status_code == 200 and r.json()["created"] is False
    s = r.json()["session"]
    assert s["title"] == "Вторая" and s["agent_id"] == "agent-a"
    assert s["status"] == "active"
    # небезопасный episode_id для пути
    assert client.post("/work/sessions", json={
        "episode_id": "bad/id"}).status_code == 400
    assert client.post("/work/sessions", json={"episode_id": ""}).status_code == 422

    listed = client.get("/work/sessions").json()
    assert listed["total"] == 1 and listed["items"][0]["episode_id"] == "sess-1"
    assert client.get("/work/sessions", params={
        "agent_id": "agent-a"}).json()["total"] == 1
    assert client.get("/work/sessions", params={
        "agent_id": "agent-b"}).json()["total"] == 0
    assert client.get("/work/sessions", params={
        "status": "ended"}).json()["total"] == 0

    r = client.patch("/work/sessions/sess-1", json={"status": "ended"})
    assert r.status_code == 200 and r.json()["changed"] is True
    s = r.json()["session"]
    assert s["status"] == "ended" and s["ended_at"] is not None
    r = client.patch("/work/sessions/sess-1", json={"status": "ended"})
    assert r.status_code == 200 and r.json()["changed"] is False
    r = client.patch("/work/sessions/sess-1", json={
        "status": "active", "agent_id": "agent-b"})
    assert r.status_code == 200
    s = r.json()["session"]
    assert s["status"] == "active" and s["ended_at"] is None
    assert s["agent_id"] == "agent-b"
    assert client.patch("/work/sessions/sess-1", json={
        "status": "nope"}).status_code == 400
    assert client.patch("/work/sessions/sess-1", json={
        "title": "x", "bad": 1}).status_code == 422
    assert client.get("/work/sessions/nope").status_code == 404
    assert client.patch("/work/sessions/nope", json={}).status_code == 404
    assert client.get("/work/tasks/999999/sessions").status_code == 404
    assert client.get(f"/work/tasks/{tid}/sessions").json()["total"] == 0

    # link с автосозданием сессии
    r = client.post(f"/work/tasks/{tid}/sessions", json={
        "episode_id": "sess-2", "role": "primary",
        "agent_id": "agent-c", "title": "Авто"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created_session"] is True and body["created"] is True
    assert body["changed"] is True and body["role"] == "primary"
    assert body["session"]["agent_id"] == "agent-c"
    assert body["session"]["title"] == "Авто"
    assert body["session"]["created_by"] == "legacy-token"
    assert body["task"]["version"] == 2
    assert [x["episode_id"] for x in body["task"]["sessions"]] == ["sess-2"]
    # повторный тот же role — без изменений
    r = client.post(f"/work/tasks/{tid}/sessions", json={
        "episode_id": "sess-2", "role": "primary"})
    assert r.status_code == 200
    assert r.json()["created"] is False and r.json()["changed"] is False
    assert r.json()["task"]["version"] == 2
    # новая primary вытесняет прежнюю в supporting
    r = client.post(f"/work/tasks/{tid}/sessions", json={
        "episode_id": "sess-1", "role": "primary"})
    assert r.status_code == 200
    assert r.json()["created"] is True and r.json()["created_session"] is False
    roles = {x["episode_id"]: x["role"] for x in r.json()["task"]["sessions"]}
    assert roles == {"sess-1": "primary", "sess-2": "supporting"}
    # смена роли существующей связи
    r = client.post(f"/work/tasks/{tid}/sessions", json={
        "episode_id": "sess-2", "role": "primary"})
    assert r.status_code == 200
    assert r.json()["created"] is False and r.json()["changed"] is True
    roles = {x["episode_id"]: x["role"] for x in r.json()["task"]["sessions"]}
    assert roles == {"sess-2": "primary", "sess-1": "supporting"}
    assert r.json()["task"]["sessions"][0]["episode_id"] == "sess-2"
    assert r.json()["task"]["sessions"][0]["linked_by"] == "legacy-token"
    # сессия знает свои задачи
    sess = client.get("/work/sessions/sess-2").json()["session"]
    assert [(t["task_id"], t["role"]) for t in sess["tasks"]] == [(tid, "primary")]
    # связь видна в списке задач по episode_id и agent_id
    assert [t["id"] for t in client.get("/work/tasks", params={
        "episode_id": "sess-2"}).json()["items"]] == [tid]
    assert [t["id"] for t in client.get("/work/tasks", params={
        "agent_id": "agent-c"}).json()["items"]] == [tid]
    # версия в link/unlink и If-Match
    assert client.post(f"/work/tasks/{tid}/sessions", headers={
        "If-Match": "1"}, json={"episode_id": "sess-3"}).status_code == 409
    # unlink
    r = client.delete(f"/work/tasks/{tid}/sessions/sess-1")
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert [x["episode_id"] for x in r.json()["task"]["sessions"]] == ["sess-2"]
    assert client.delete(f"/work/tasks/{tid}/sessions/sess-1").status_code == 404
    assert client.delete(f"/work/tasks/{tid}/sessions/bad%2Fid").status_code in (400, 404)
    # журнал связей
    kinds = [e["kind"] for e in client.get(f"/work/tasks/{tid}/events", params={
        "order": "asc"}).json()["items"]]
    assert kinds.count("session_linked") == 3
    assert kinds.count("session_unlinked") == 1
    # в архивную задачу связь не добавить
    assert client.delete(f"/work/tasks/{tid}").status_code == 200
    assert client.post(f"/work/tasks/{tid}/sessions", json={
        "episode_id": "sess-4"}).status_code == 409
    assert client.delete(f"/work/tasks/{tid}/sessions/sess-2").status_code == 409


def test_fact_links_for_tasks_and_events(client):
    _project(client, "facts")
    task = _task(client, "facts", title="С фактами")
    tid = task["id"]
    r = client.post("/remember", json={
        "text": "Факт для задачи этапа 4", "topic": "work", "embed": False})
    assert r.status_code == 200, r.text
    fid = r.json()["id"]

    r = client.post(f"/work/tasks/{tid}/facts", json={"fact_id": fid})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] is True
    assert body["fact"]["id"] == fid and body["fact"]["topic"] == "work"
    assert "Факт для задачи" in body["fact"]["text"]
    assert body["fact"]["archived"] is False
    assert body["link"]["task_id"] == tid and body["link"]["created_by"] == "legacy-token"
    # дубликат идемпотентен
    r = client.post(f"/work/tasks/{tid}/facts", json={"fact_id": fid})
    assert r.status_code == 200 and r.json()["created"] is False
    listed = client.get(f"/work/tasks/{tid}/facts").json()
    assert listed["total"] == 1 and listed["items"][0]["fact_id"] == fid
    detail = client.get(f"/work/tasks/{tid}").json()["task"]
    assert [f["fact_id"] for f in detail["facts"]] == [fid]
    assert client.post(f"/work/tasks/{tid}/facts", json={
        "fact_id": 999999}).status_code == 404
    assert client.post("/work/tasks/999999/facts", json={
        "fact_id": fid}).status_code == 404
    assert client.post(f"/work/tasks/{tid}/facts", json={}).status_code == 422

    # событие и его факты
    ev = _event(client, tid, "checkpoint", body="Связать с фактом",
                data={"current": 1, "total": 2})
    eid = ev["event"]["id"]
    assert client.get(f"/work/events/{eid}").json()["event"]["facts"] == []
    r = client.post(f"/work/events/{eid}/facts", json={"fact_id": fid})
    assert r.status_code == 200 and r.json()["created"] is True
    assert r.json()["link"]["event_id"] == eid
    r = client.post(f"/work/events/{eid}/facts", json={"fact_id": fid})
    assert r.status_code == 200 and r.json()["created"] is False
    assert [f["fact_id"] for f in client.get(
        f"/work/events/{eid}/facts").json()["items"]] == [fid]
    assert [f["fact_id"] for f in client.get(
        f"/work/events/{eid}").json()["event"]["facts"]] == [fid]
    assert client.post(f"/work/events/{eid}/facts", json={
        "fact_id": 999999}).status_code == 404
    assert client.post("/work/events/999999/facts", json={
        "fact_id": fid}).status_code == 404
    r = client.delete(f"/work/events/{eid}/facts/{fid}")
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert client.delete(f"/work/events/{eid}/facts/{fid}").status_code == 404
    assert client.delete(f"/work/events/999999/facts/{fid}").status_code == 404

    # архивный факт разрешён, ссылка снимается и возвращает 404 на повтор
    assert client.post("/archive", json={"ids": [fid]}).status_code == 200
    r = client.post(f"/work/tasks/{tid}/facts", json={"fact_id": fid})
    assert r.status_code == 200 and r.json()["created"] is False
    assert r.json()["fact"]["archived"] is True
    r = client.delete(f"/work/tasks/{tid}/facts/{fid}")
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert client.get(f"/work/tasks/{tid}/facts").json()["total"] == 0
    assert client.delete(f"/work/tasks/{tid}/facts/{fid}").status_code == 404

    # физическое удаление факта убирает его связи с задачей и событием
    # (SQLite — триггером, PostgreSQL — ON DELETE CASCADE)
    r = client.post(f"/work/tasks/{tid}/facts", json={"fact_id": fid})
    assert r.status_code == 200 and r.json()["created"] is True
    r = client.post(f"/work/events/{eid}/facts", json={"fact_id": fid})
    assert r.status_code == 200 and r.json()["created"] is True
    assert client.get("/work/stats").json()["fact_links"] == 2
    r = client.delete("/forget", params={"id": fid})
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == 1
    assert client.get(f"/work/tasks/{tid}/facts").json()["total"] == 0
    assert client.get(f"/work/events/{eid}/facts").json()["total"] == 0
    assert client.get("/work/stats").json()["fact_links"] == 0


def test_archive_restore_ownership_roles_and_team_isolation(client):
    tokens = _setup_team(client)
    ed = _h(tokens["ed"], "acme")
    ed2 = _h(tokens["ed2"], "acme")
    ro = _h(tokens["ro"], "acme")
    ad = _h(tokens["ad"], "acme")

    # reader: чтение разрешено, любые мутации — 403
    assert client.get("/work/stats", headers=ro).status_code == 200
    assert client.get("/work/projects", headers=ro).status_code == 200
    assert client.get("/work/tasks", headers=ro).status_code == 200
    assert client.get("/work/ready", headers=ro).status_code == 200
    assert client.get("/work/sessions", headers=ro).status_code == 200
    assert client.get("/work/events", headers=ro).status_code == 200
    assert client.post("/work/projects", headers=ro, json={
        "key": "nope"}).status_code == 403
    assert client.post("/work/tasks", headers=ro, json={
        "project": "nope", "title": "X"}).status_code == 403
    assert client.post("/work/sessions", headers=ro, json={
        "episode_id": "ep"}).status_code == 403

    project = _project(client, "acme-work", headers=ed)
    assert project["created_by"].startswith("token:")
    task = _task(client, "acme-work", headers=ed, title="Открытая задача")
    tid = task["id"]
    assert task["created_by"] == project["created_by"]
    assert client.patch(f"/work/tasks/{tid}", headers=ro, json={
        "title": "X"}).status_code == 403
    assert client.post(f"/work/tasks/{tid}/events", headers=ro, json={
        "kind": "commented", "body": "x"}).status_code == 403
    assert client.post(f"/work/tasks/{tid}/claim", headers=ro, json={}).status_code == 403
    assert client.post(f"/work/tasks/{tid}/dependencies", headers=ro, json={
        "depends_on": tid}).status_code == 403
    assert client.post(f"/work/sessions", headers=ro, json={
        "episode_id": "ep"}).status_code == 403

    # editor2 (не владелец) не может архивировать/восстанавливать задачу,
    # но может её редактировать; admin может архивировать.
    assert client.patch(f"/work/tasks/{tid}", headers=ed2, json={
        "title": "Правка вторым"}).status_code == 200
    assert client.delete(f"/work/tasks/{tid}", headers=ed2).status_code == 403
    r = client.delete(f"/work/tasks/{tid}", headers=ad)
    assert r.status_code == 200, r.text
    assert r.json()["archived"] is True and r.json()["changed"] is True
    assert r.json()["task"]["archived_at"] is not None
    assert client.post(f"/work/tasks/{tid}/restore", headers=ed2).status_code == 403
    r = client.post(f"/work/tasks/{tid}/restore", headers=ed)
    assert r.status_code == 200 and r.json()["archived"] is False
    r = client.delete(f"/work/tasks/{tid}", headers=ed)
    assert r.status_code == 200 and r.json()["changed"] is True
    # archived-задача видна только с include_archived и не участвует в ready
    assert client.get("/work/tasks", headers=ed).json()["total"] == 0
    arch = client.get("/work/tasks", headers=ed, params={
        "include_archived": True}).json()
    assert [t["id"] for t in arch["items"]] == [tid]
    assert arch["items"][0]["archived_at"] is not None
    assert client.get(f"/work/tasks/{tid}", headers=ed).json()["task"]["ready"] is False
    assert client.get("/work/ready", headers=ed).json()["total"] == 0
    assert client.post(f"/work/tasks/{tid}/events", headers=ed, json={
        "kind": "commented", "body": "x"}).status_code == 409
    assert client.patch(f"/work/tasks/{tid}", headers=ed, json={
        "title": "X"}).status_code == 409
    # idempotent archive/restore
    r = client.delete(f"/work/tasks/{tid}", headers=ed)
    assert r.status_code == 200 and r.json()["changed"] is False
    r = client.post(f"/work/tasks/{tid}/restore", headers=ad)
    assert r.status_code == 200 and r.json()["archived"] is False

    # статус проекта меняет только владелец или admin
    assert client.patch("/work/projects/acme-work", headers=ed2,
                        json={"status": "archived"}).status_code == 403
    assert client.delete("/work/projects/acme-work", headers=ed2).status_code == 403
    # открытая задача мешает архивации проекта даже владельцу
    assert client.delete("/work/projects/acme-work", headers=ed).status_code == 409
    assert client.delete(f"/work/tasks/{tid}", headers=ed).status_code == 200
    # project patch (name) доступен editor'у, status archived — владельцу
    assert client.patch("/work/projects/acme-work", headers=ed2, json={
        "name": "Новое имя"}).status_code == 200
    assert client.patch("/work/projects/acme-work", headers=ed2,
                        json={"status": "archived"}).status_code == 403
    r = client.delete("/work/projects/acme-work", headers=ed)
    assert r.status_code == 200 and r.json()["project"]["status"] == "archived"
    # admin тоже может восстанавливать проект
    assert client.patch("/work/projects/acme-work", headers=ad,
                        json={"status": "active"}).status_code == 200


def test_store_isolation_personal_team_default_and_foreign_team(client):
    tokens = _setup_team(client)
    ed, ed2 = tokens["ed"], tokens["ed2"]
    ed_team = _h(ed, "acme")
    ed2_team = _h(ed2, "acme")
    # default store (legacy root)
    _project(client, "default-only", headers={})
    _task(client, "default-only", title="Только default")
    # личный store ed
    _project(client, "ed-personal", headers=_h(ed))
    personal_fact = client.post("/remember", headers=_h(ed), json={
        "text": "Личный факт ed", "embed": False}).json()["id"]
    ed_task = _task(client, "ed-personal", headers=_h(ed), title="Личная задача")
    ed_task2 = _task(client, "ed-personal", headers=_h(ed), title="Вторая личная")
    # общий store команды acme
    _project(client, "shared", headers=ed_team)
    team_task = _task(client, "shared", headers=ed_team, title="Общая задача")

    def keys(headers):
        return {p["key"] for p in client.get("/work/projects",
                                             headers=headers).json()["items"]}

    assert keys({}) == {"default-only"}
    assert keys(_h(ed)) == {"ed-personal"}
    assert keys(ed_team) == {"shared"}
    assert keys(_h(ed2)) == set()
    assert keys(ed2_team) == {"shared"}
    # Пространства id независимы: один и тот же id в разных store — разные
    # задачи, а лишний id из личного store в команде не существует.
    assert client.get(f"/work/tasks/{team_task['id']}",
                      headers=ed2_team).json()["task"]["title"] == "Общая задача"
    assert client.get(f"/work/tasks/{ed_task['id']}",
                      headers=_h(ed)).json()["task"]["title"] == "Личная задача"
    assert client.get(f"/work/tasks/{ed_task2['id']}",
                      headers=ed_team).status_code == 404
    assert client.get("/work/tasks", headers=_h(ed)).json()["total"] == 2
    assert client.get("/work/tasks", headers=ed2_team).json()["total"] == 1
    # фактически проект проекта ed-personal в team store не существует → 404
    assert client.get("/work/tasks", params={"project": "ed-personal"},
                      headers=ed_team).status_code == 404
    assert client.get("/work/tasks", params={"project": "shared"},
                      headers=_h(ed)).status_code == 404
    # факт личного store нельзя привязать к задаче общей команды
    assert client.post(f"/work/tasks/{team_task['id']}/facts",
                       headers=ed_team,
                       json={"fact_id": personal_fact}).status_code == 404
    # привязать к личной задаче можно
    assert client.post(f"/work/tasks/{ed_task['id']}/facts",
                       headers=_h(ed),
                       json={"fact_id": personal_fact}).status_code == 200
    # команда, в которой ed не состоит: заголовок даёт 403
    assert client.post("/platform/teams", json={
        "slug": "globex", "name": "Globex"}).status_code == 200
    assert client.post("/platform/profiles", json={
        "slug": "gus", "name": "Gus", "team": "globex",
        "role": "editor"}).status_code == 200
    gus = client.post("/platform/tokens", json={
        "profile": "gus", "role": "editor", "name": "gus-tok"}).json()["token"]
    gus_team = _h(gus, "globex")
    assert client.get("/work/projects", headers=gus_team).json()["items"] == []
    assert client.get("/work/stats", headers=gus_team).status_code == 200
    assert client.get("/work/projects", headers=_h(gus, "acme")).status_code == 403
    assert client.get("/work/tasks", headers=_h(gus, "acme")).status_code == 403
    assert client.get("/work/stats", headers=_h(gus, "missing")).status_code == 404
    # claim в личном store ed не смешивается с team
    assert client.post(f"/work/tasks/{ed_task['id']}/claim", headers=_h(ed),
                       json={"agent": "w"}).status_code == 200
    t_team = client.get(f"/work/tasks/{team_task['id']}",
                        headers=ed2_team).json()["task"]
    assert t_team["claimed_by"] == "" and t_team["ready"] is True
    # reader в команде не может писать, но видит общие задачи
    ro = _h(tokens["ro"], "acme")
    assert client.get("/work/tasks", headers=ro).json()["total"] == 1
    assert client.post("/work/tasks", headers=ro, json={
        "project": "shared", "title": "Нет"}).status_code == 403


def test_identity_actor_kind_for_platform_admin_and_bad_auth(client):
    tokens = _setup_team(client)
    ad = _h(tokens["ad"], "acme")
    _project(client, "admin-ops", headers=ad)
    t = _task(client, "admin-ops", headers=ad, title="Админская")
    assert t["created_by"].startswith("token:")
    e = client.get(f"/work/tasks/{t['id']}/events", headers=ad).json()["items"][0]
    assert e["actor_kind"] == "agent" and e["actor_name"] == "ad-laptop"
    assert e["actor_id"] == t["created_by"]
    # админ команды может архивировать чужую задачу (создадим editor'ом)
    ed = _h(tokens["ed"], "acme")
    t2 = _task(client, "admin-ops", headers=ed, title="Чужая для админа")
    assert client.delete(f"/work/tasks/{t2['id']}", headers=ad).status_code == 200
    # неверный токен → 401
    bad = {"X-Context-Token": "ana_invalid"}
    assert client.get("/work/projects", headers=bad).status_code == 401
    assert client.post("/work/projects", headers=bad, json={
        "key": "x"}).status_code == 401


def test_work_schema_tables_constraints_and_sqlite_migration(client, mod,
                                                              tmp_path,
                                                              monkeypatch):
    if mod.BACKEND != "sqlite":
        pytest.skip("SQLite-only schema migration test")
    tables = {"work_project", "work_task", "work_dependency", "work_session",
              "work_task_session", "work_event", "work_fact_link"}
    con = mod._conn()
    try:
        names = {r["name"] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert tables <= names
        cols = {r[1] for r in con.execute("PRAGMA table_info(work_task)")}
        assert {"version", "claim_expires_at", "claimed_by", "progress_current",
                "progress_total", "owner_profile_slug", "assignee_agent"} <= cols
        ecols = {r[1] for r in con.execute("PRAGMA table_info(work_event)")}
        assert {"actor_kind", "actor_id", "actor_name", "data", "kind"} <= ecols
        idx = {r["name"] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert {"ux_work_task_session_primary", "ux_work_fact_link_task",
                "ix_work_dependency_depends", "ix_work_event_task"} <= idx
        # CHECK и UNIQUE соблюдаются
        con.execute("INSERT INTO work_project(key, name, created_at, updated_at) "
                    "VALUES('c1','C1','2026-01-01T00:00:00+00:00',"
                    "'2026-01-01T00:00:00+00:00')")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO work_project(key, name, created_at, "
                        "updated_at) VALUES('c1','C1','2026-01-01',"
                        "'2026-01-01')")
        pid = con.execute("SELECT id FROM work_project WHERE key='c1'").fetchone()["id"]
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO work_task(project_id, title, status, "
                        "created_at, updated_at) VALUES(?, 'x', 'bad', "
                        "'2026-01-01', '2026-01-01')", (pid,))
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO work_task(project_id, title, priority, "
                        "created_at, updated_at) VALUES(?, 'x', 101, "
                        "'2026-01-01', '2026-01-01')", (pid,))
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO work_task(project_id, title, "
                        "progress_current, progress_total, created_at, "
                        "updated_at) VALUES(?, 'x', 5, 2, '2026-01-01', "
                        "'2026-01-01')", (pid,))
        con.rollback()
    finally:
        con.close()

    # Старая база (схема до этапа 4): init_db пересоздаёт work_* и не теряет meta
    old = sqlite3.connect(str(tmp_path / "old4.db"))
    old.row_factory = sqlite3.Row
    old.executescript(mod.SCHEMA)
    old.execute("INSERT INTO meta(key, value) VALUES('stage4_keep', 'yes')")
    for name in ("work_fact_link", "work_event", "work_task_session",
                 "work_dependency", "work_task", "work_session", "work_project"):
        old.execute(f"DROP TABLE {name}")
    old.commit()
    before = {r["name"] for r in old.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert not (tables & before)
    old.close()

    monkeypatch.setattr(mod, "DB_PATH", str(tmp_path / "old4.db"))
    mod.init_db()
    new = sqlite3.connect(str(tmp_path / "old4.db"))
    new.row_factory = sqlite3.Row
    try:
        after = {r["name"] for r in new.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert tables <= after
        row = new.execute("SELECT value FROM meta WHERE key='stage4_keep'").fetchone()
        assert row["value"] == "yes"
        # повторный init идемпотентен
        new.close()
        mod.init_db()
        new = sqlite3.connect(str(tmp_path / "old4.db"))
        new.row_factory = sqlite3.Row
        assert tables <= {r["name"] for r in new.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    finally:
        new.close()
