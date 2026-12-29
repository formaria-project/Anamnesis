"""Командный режим: профили, личные/общие хранилища, роли и X-Context-Team."""
from __future__ import annotations

import os

import anamnesis


def _h(token: str = "", team: str = "") -> dict:
    headers: dict[str, str] = {}
    if token:
        headers["X-Context-Token"] = token
    if team:
        headers["X-Context-Team"] = team
    return headers


def _team(client, slug: str, name: str = ""):
    return client.post("/platform/teams", json={"slug": slug, "name": name or slug})


def _profile(client, slug: str, name: str = "", team: str = "",
             role: str = "editor"):
    body: dict = {"slug": slug, "name": name or slug}
    if team:
        body["team"] = team
        body["role"] = role
    return client.post("/platform/profiles", json=body)


def _ptoken(client, profile: str, role: str = "editor", name: str = ""):
    return client.post("/platform/tokens", json={
        "profile": profile, "role": role, "name": name or role})


def _facts(tenant: str) -> int:
    con = anamnesis._conn_for_tenant(tenant)
    try:
        return int(con.execute("SELECT count(*) AS c FROM facts").fetchone()["c"])
    finally:
        con.close()


def test_team_and_profile_registry(client):
    # Одиночный default-режим остаётся на месте и не требует команд.
    who = client.get("/platform/whoami").json()
    assert who["tenant"] == "default" and who["space"] == "personal"
    assert who["profile"] is None and who["team"] is None
    assert who["store"] == "default" and who["teams"] == []
    assert client.post("/remember", json={
        "text": "solo default note 1001", "topic": "solo"}).status_code == 200
    assert client.get("/recall", params={"q": "solo default note 1001"}).json()["items"]

    created = _team(client, "acme", "Acme")
    assert created.status_code == 200, created.text
    team = created.json()
    assert team["slug"] == "acme" and team["tenant"] == "t_acme"
    assert _team(client, "acme").status_code == 409
    assert _team(client, "Bad-Slug").status_code == 400
    assert _team(client, "default").status_code == 400
    # store-тенант команды уже занят обычным тенантом — не перетираем его.
    assert client.post("/platform/tenants", json={"slug": "t_taken"}).status_code == 200
    assert _team(client, "taken").status_code == 409

    alice = _profile(client, "alice", "Alice", team="acme", role="editor")
    assert alice.status_code == 200, alice.text
    assert alice.json()["tenant"] == "u_alice"
    assert alice.json()["membership"] == {"team": "acme", "role": "editor"}
    assert _profile(client, "alice").status_code == 409
    assert _profile(client, "bob", team="nope").status_code == 404
    assert _profile(client, "bob", team="acme", role="boss").status_code == 400
    bob = _profile(client, "bob", "Bob")
    assert bob.status_code == 200 and bob.json()["tenant"] == "u_bob"
    assert bob.json()["membership"] is None

    listed = client.get("/platform/profiles").json()["items"]
    assert {p["slug"] for p in listed} == {"alice", "bob"}
    # platform_tenant — физические store'ы; их видно в общем реестре.
    tenants = {t["slug"] for t in client.get("/platform/tenants").json()["items"]}
    assert {"default", "t_acme", "t_taken", "u_alice", "u_bob"} <= tenants

    tok = _ptoken(client, "alice", "editor", "alice-laptop")
    assert tok.status_code == 200, tok.text
    assert tok.json()["tenant"] == "u_alice"
    assert tok.json()["profile"] == "alice"
    raw = tok.json()["token"]
    who = client.get("/platform/whoami", headers=_h(raw)).json()
    assert who["tenant"] == "u_alice" and who["profile"] == "alice"
    assert who["team"] is None and who["space"] == "personal"
    assert who["store"] == "u_alice" and who["role"] == "editor"
    assert who["token_role"] == "editor"
    assert who["teams"] == [{
        "team": "acme", "name": "Acme", "role": "editor",
        "status": "active", "tenant": "t_acme"}]

    # Заголовок переключает только data-store; личность и тенант токена прежние.
    shared = client.get("/platform/whoami", headers=_h(raw, "acme")).json()
    assert shared["tenant"] == "u_alice" and shared["profile"] == "alice"
    assert shared["team"] == "acme" and shared["space"] == "team"
    assert shared["store"] == "t_acme" and shared["role"] == "editor"
    assert shared["scopes"] == ["read", "write"]
    assert shared["token_role"] == "editor"

    assert client.get("/stats", headers=_h(raw, "missing")).status_code == 404
    assert client.get("/stats", headers=_h(raw, "BAD!")).status_code == 400
    # bob не участник acme: team-header не даёт доступа к чужому store.
    bob_tok = _ptoken(client, "bob", "reader").json()["token"]
    assert client.get("/stats", headers=_h(bob_tok, "acme")).status_code == 403
    assert client.get("/stats", headers=_h(bob_tok)).status_code == 200

    # Токен можно выпустить только root'ом или для своего профиля.
    admin_default = client.post("/platform/tokens", json={
        "name": "default-admin", "role": "admin"}).json()["token"]
    assert client.post("/platform/tokens", headers=_h(admin_default), json={
        "profile": "alice", "role": "reader"}).status_code == 403
    assert client.post("/platform/tokens", json={
        "tenant": "u_alice", "profile": "alice", "role": "reader"}).status_code == 400
    assert client.post("/platform/tokens", json={
        "profile": "nope", "role": "reader"}).status_code == 404
    assert client.get("/platform/profiles", headers=_h(raw)).status_code == 403


def test_personal_and_team_stores_are_physically_separate(client):
    assert _team(client, "acme").status_code == 200
    assert _team(client, "globex").status_code == 200
    assert _profile(client, "alice", team="acme", role="editor").status_code == 200
    assert _profile(client, "bob", team="acme", role="reader").status_code == 200
    assert _profile(client, "carol", team="globex", role="editor").status_code == 200
    alice = _ptoken(client, "alice", "editor").json()["token"]
    bob_edit = _ptoken(client, "bob", "editor").json()["token"]
    carol = _ptoken(client, "carol", "editor").json()["token"]

    personal_text = "личная заметка alice про промпт 77101"
    team_text = ("общее решение команды acme 77102: используем единый "
                 "регламент обмена решениями и анализами")
    assert client.post("/remember", headers=_h(alice), json={
        "text": personal_text, "topic": "personal"}).status_code == 200
    assert client.get("/recall", headers=_h(alice), params={
        "q": "личная заметка alice про промпт 77101"}).json()["items"]
    # Личный факт не виден ни команде, ни коллеге в его личном пространстве.
    assert client.get("/recall", headers=_h(alice, "acme"), params={
        "q": "личная заметка alice про промпт 77101"}).json()["items"] == []
    assert client.get("/recall", headers=_h(bob_edit), params={
        "q": "личная заметка alice про промпт 77101"}).json()["items"] == []

    # editor в команде пишет в общий store через X-Context-Team.
    assert client.post("/remember", headers=_h(alice, "acme"), json={
        "text": team_text, "topic": "decisions", "kind": "decision"}
    ).status_code == 200
    found = client.get("/recall", headers=_h(bob_edit, "acme"), params={
        "q": "общее решение команды acme 77102"}).json()["items"]
    assert found and found[0]["text"] == team_text
    # Без заголовка bob остаётся в своём личном store; чужая команда закрыта.
    assert client.get("/recall", headers=_h(bob_edit), params={
        "q": "общее решение команды acme 77102"}).json()["items"] == []
    assert client.get("/stats", headers=_h(carol, "acme")).status_code == 403

    # Пересечение прав: токен bob'а — editor, membership — reader.
    who = client.get("/platform/whoami", headers=_h(bob_edit, "acme")).json()
    assert who["role"] == "reader" and who["scopes"] == ["read"]
    assert who["token_role"] == "editor"
    assert client.post("/remember", headers=_h(bob_edit, "acme"), json={
        "text": "reader cannot write 77103", "topic": "x"}).status_code == 403
    assert client.get("/stats", headers=_h(bob_edit, "acme")).status_code == 200

    # После повышения роли membership тот же editor-токен получает write.
    upd = client.patch("/platform/teams/acme/members/bob", json={"role": "editor"})
    assert upd.status_code == 200 and upd.json()["role"] == "editor"
    assert client.post("/remember", headers=_h(bob_edit, "acme"), json={
        "text": "bob writes shared 77104: коллеги видят общее решение "
                "и согласованный регламент", "topic": "decisions"}
    ).status_code == 200
    assert client.get("/recall", headers=_h(alice, "acme"), params={
        "q": "bob writes shared 77104"}).json()["items"]

    # Физическая изоляция: три разных store'а, а не поле в общей таблице.
    assert _facts("u_alice") == 1
    assert _facts("t_acme") == 2
    assert _facts("t_globex") == 0
    assert _facts("default") == 0
    if anamnesis.BACKEND == "sqlite":
        with open(anamnesis._tenant_db_path("u_alice"), "rb") as fh:
            alice_db = fh.read().decode("utf-8", "ignore")
        with open(anamnesis._tenant_db_path("t_acme"), "rb") as fh:
            team_db = fh.read().decode("utf-8", "ignore")
        with open(anamnesis.DB_PATH, "rb") as fh:
            default_db = fh.read().decode("utf-8", "ignore")
        assert personal_text in alice_db and team_text not in alice_db
        assert team_text in team_db and personal_text not in team_db
        assert personal_text not in default_db and team_text not in default_db
    else:
        # PostgreSQL: каждый store — отдельная схема.
        assert anamnesis._tenant_schema("u_alice") != anamnesis._tenant_schema("t_acme")

    # Root (legacy) без заголовка — по-прежнему только default.
    assert client.get("/stats").json()["facts"] == 0
    assert client.get("/recall", params={"q": team_text}).json()["items"] == []
    assert client.get("/stats", headers=_h("", "acme")).json()["facts"] == 2
    assert client.get("/recall", headers=_h("", "acme"), params={
        "q": team_text}).json()["items"]
    # Токен, выпущенный прямо на общий store, тоже видит его;
    # его роль ограничена ROLE_SCOPES, команда задаётся заголовком.
    team_tok = client.post("/platform/tokens", json={
        "tenant": "t_acme", "role": "reader", "name": "direct-team"}).json()["token"]
    assert client.get("/stats", headers=_h(team_tok, "acme")).status_code == 200
    assert client.post("/remember", headers=_h(team_tok, "acme"), json={
        "text": "direct token cannot write", "topic": "x"}).status_code == 403

    # Отключение команды закрывает только общий store; личный доступ жив.
    assert client.patch("/platform/teams/acme", json={"status": "disabled"}).status_code == 200
    assert client.get("/stats", headers=_h(alice, "acme")).status_code == 403
    assert client.get("/stats", headers=_h(alice)).status_code == 200
    assert client.patch("/platform/teams/acme", json={"status": "active"}).status_code == 200
    assert client.get("/stats", headers=_h(alice, "acme")).status_code == 200
    # Отключение профиля закрывает его личный токен целиком.
    assert client.patch("/platform/profiles/alice", json={"status": "disabled"}).status_code == 200
    assert client.get("/stats", headers=_h(alice)).status_code == 401
    assert client.get("/stats", headers=_h(alice, "acme")).status_code == 401
    assert client.patch("/platform/profiles/alice", json={"status": "active"}).status_code == 200
    assert client.get("/stats", headers=_h(alice)).status_code == 200


def test_team_admin_membership_and_root_only_management(client):
    assert _team(client, "acme").status_code == 200
    assert _team(client, "globex").status_code == 200
    assert _profile(client, "alice", team="acme", role="admin").status_code == 200
    assert _profile(client, "bob", team="acme", role="reader").status_code == 200
    assert _profile(client, "carol", team="globex", role="editor").status_code == 200
    alice_admin = _ptoken(client, "alice", "admin").json()["token"]
    bob_reader = _ptoken(client, "bob", "admin").json()["token"]
    carol = _ptoken(client, "carol", "editor").json()["token"]

    # team-admin без team-header может управлять своей командой личным
    # admin-токеном; reader с admin-токеном — нет (membership ограничивает).
    members = client.get("/platform/teams/acme/members", headers=_h(alice_admin))
    assert members.status_code == 200, members.text
    assert {m["profile"] for m in members.json()["items"]} == {"alice", "bob"}
    assert client.get("/platform/teams/acme/members", headers=_h(bob_reader)).status_code == 403
    assert client.get("/platform/teams/globex/members", headers=_h(alice_admin)).status_code == 403
    # Управление командой доступно и в team-контексте.
    assert client.get("/platform/teams/acme/members",
                      headers=_h(alice_admin, "acme")).status_code == 200

    # Добавление существующего профиля в команду.
    added = client.post("/platform/teams/acme/members",
                        headers=_h(alice_admin, "acme"),
                        json={"profile": "carol", "role": "reader"})
    assert added.status_code == 200, added.text
    assert added.json()["role"] == "reader"
    assert client.post("/platform/teams/acme/members",
                       headers=_h(alice_admin), json={
                           "profile": "carol", "role": "reader"}).status_code == 409
    assert client.post("/platform/teams/acme/members",
                       headers=_h(alice_admin), json={
                           "profile": "nope", "role": "reader"}).status_code == 404
    assert client.post("/platform/teams/acme/members",
                       headers=_h(alice_admin), json={
                           "profile": "carol", "role": "boss"}).status_code == 400
    who = client.get("/platform/whoami", headers=_h(carol)).json()
    assert {"team": "acme", "name": "acme", "role": "reader",
            "status": "active", "tenant": "t_acme"} in who["teams"]
    assert client.get("/recall", headers=_h(carol, "acme"), params={
        "q": "nothing"}).status_code == 200
    assert client.post("/remember", headers=_h(carol, "acme"), json={
        "text": "carol reader cannot write", "topic": "x"}).status_code == 403
    assert client.patch("/platform/teams/acme/members/carol",
                        headers=_h(alice_admin), json={"role": "editor"}).status_code == 200
    assert client.post("/remember", headers=_h(carol, "acme"), json={
        "text": "carol editor can write 77105: общий факт для команды",
        "topic": "x"}).status_code == 200

    # Удаление из команды убирает доступ, личное пространство остаётся.
    assert client.delete("/platform/teams/acme/members/carol",
                         headers=_h(alice_admin)).status_code == 200
    assert client.get("/stats", headers=_h(carol, "acme")).status_code == 403
    assert client.get("/stats", headers=_h(carol)).status_code == 200
    assert client.delete("/platform/teams/acme/members/carol",
                         headers=_h(alice_admin)).status_code == 404
    # Повторное добавление снова открывает общий store.
    assert client.post("/platform/teams/acme/members",
                       headers=_h(alice_admin), json={
                           "profile": "carol", "role": "reader"}).status_code == 200
    assert client.get("/stats", headers=_h(carol, "acme")).status_code == 200

    # Создание команд/профилей и смена статуса команды — только root.
    assert client.post("/platform/teams", headers=_h(alice_admin), json={
        "slug": "hack"}).status_code == 403
    assert client.post("/platform/profiles", headers=_h(alice_admin), json={
        "slug": "mallory"}).status_code == 403
    assert client.patch("/platform/teams/acme", headers=_h(alice_admin), json={
        "name": "Hacked"}).status_code == 403
    assert client.post("/platform/teams/acme/members",
                       headers=_h(bob_reader), json={
                           "profile": "carol", "role": "reader"}).status_code == 403
    # root-профиль (без membership) не получает team-доступ случайно.
    root_prof = _profile(client, "rootonly", team="", role="admin")
    assert root_prof.status_code == 200
    root_prof_tok = _ptoken(client, "rootonly", "admin").json()["token"]
    assert client.get("/stats", headers=_h(root_prof_tok, "acme")).status_code == 403
    assert client.post("/platform/teams/acme/members",
                       headers=_h(root_prof_tok), json={
                           "profile": "rootonly", "role": "reader"}).status_code == 403


def test_mcp_client_forwards_context_team(monkeypatch):
    import anamnesis_mcp as mcp

    seen = []

    class _Resp:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(req, timeout=0):
        seen.append({k.lower(): v for k, v in req.header_items()})
        return _Resp()

    monkeypatch.setattr(mcp, "TOKEN", "ana_test_token")
    monkeypatch.setattr(mcp, "TEAM", "acme")
    monkeypatch.setattr(mcp.urllib.request, "urlopen", fake_urlopen)
    assert mcp._call("GET", "/platform/whoami")["ok"] is True
    mcp._call_raw("GET", "/memfs/export")
    assert len(seen) == 2
    assert all(h.get("x-context-team") == "acme" for h in seen)
    assert all(h.get("x-context-token") == "ana_test_token" for h in seen)
