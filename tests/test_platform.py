"""Мультитенантность, токены платформы и роли/скоупы."""
from __future__ import annotations

import os
import time

import anamnesis


def _h(token: str) -> dict:
    return {"X-Context-Token": token}


def _tenant(client, slug: str, name: str = ""):
    return client.post("/platform/tenants", json={"slug": slug, "name": name or slug})


def _token(client, tenant: str, role: str = "editor", name: str = "",
           scopes=None, expires_at: str = ""):
    body = {"tenant": tenant, "role": role, "name": name or role}
    if scopes is not None:
        body["scopes"] = scopes
    if expires_at:
        body["expires_at"] = expires_at
    return client.post("/platform/tokens", json=body)


def test_whoami_and_tenant_management_root_only(client):
    who = client.get("/platform/whoami")
    assert who.status_code == 200
    j = who.json()
    assert j["tenant"] == "default" and j["role"] == "admin"
    assert j["is_root"] is True and j["legacy"] is True

    assert client.get("/platform/tenants").status_code == 200
    assert _tenant(client, "acme", "Acme Corp").status_code == 200
    assert _tenant(client, "acme").status_code == 409
    assert _tenant(client, "default").status_code == 400
    assert _tenant(client, "Bad-Slug").status_code == 400
    assert _tenant(client, "x").status_code == 400

    rows = client.get("/platform/tenants").json()["items"]
    assert {r["slug"] for r in rows} >= {"default", "acme"}
    upd = client.patch("/platform/tenants/acme", json={"name": "ACME"})
    assert upd.status_code == 200 and upd.json()["name"] == "ACME"
    assert client.patch("/platform/tenants/default",
                        json={"status": "disabled"}).status_code == 400
    assert client.patch("/platform/tenants/nope", json={"name": "x"}).status_code == 404


def test_tenant_isolation_and_roles(client):
    assert _tenant(client, "acme", "Acme").status_code == 200
    assert _tenant(client, "globex", "Globex").status_code == 200
    t_acme = _token(client, "acme", "editor", "acme-editor")
    assert t_acme.status_code == 200
    tok = t_acme.json()["token"]
    assert tok.startswith("ana_") and t_acme.json()["prefix"] == tok[:12]
    assert t_acme.json()["tenant"] == "acme"
    # Сырой токен не хранится и не отдаётся в списке.
    raw_rows = client.get("/platform/tokens", params={"tenant": "acme"}).json()["items"]
    assert raw_rows and "token" not in raw_rows[0] and "token_hash" not in raw_rows[0]

    r = client.post("/remember", headers=_h(tok),
                    json={"text": "acme private fact alpha", "topic": "secret", "kind": "fact"})
    assert r.status_code == 200, r.text
    assert client.get("/recall", headers=_h(tok),
                      params={"q": "acme private fact alpha"}).json()["items"]
    # default и другой тенант не видят факт
    assert client.get("/recall", params={"q": "acme private fact alpha"}).json()["items"] == []
    t_globex = _token(client, "globex", "reader", "globex-reader").json()["token"]
    assert client.get("/recall", headers=_h(t_globex),
                      params={"q": "acme private fact alpha"}).json()["items"] == []
    assert client.get("/stats").json()["facts"] == 0
    assert client.get("/stats", headers=_h(tok)).json()["facts"] == 1

    who = client.get("/platform/whoami", headers=_h(tok)).json()
    assert who["tenant"] == "acme" and who["role"] == "editor" and who["is_root"] is False

    # reader только читает
    assert client.post("/remember", headers=_h(t_globex),
                       json={"text": "reader cannot write", "topic": "x"}).status_code == 403
    assert client.get("/stats", headers=_h(t_globex)).status_code == 200

    # editor не может вызывать admin-эндпоинт
    assert client.post("/reindex", headers=_h(tok)).status_code == 403
    # tenant admin не root: не создаёт тенанты и не видит чужой токен
    t_admin = _token(client, "acme", "admin", "acme-admin").json()["token"]
    assert client.post("/platform/tenants", headers=_h(t_admin),
                       json={"slug": "hack"}).status_code == 403
    assert _token(client, "globex", "editor", "bad").status_code == 200
    assert client.get("/platform/tenants", headers=_h(t_admin)).status_code == 403
    assert client.get("/platform/tokens", headers=_h(t_admin),
                      params={"tenant": "globex"}).status_code == 403
    # tenant admin может выпускать токены своей команде
    own = client.post("/platform/tokens", headers=_h(t_admin),
                      json={"name": "team", "role": "reader"})
    assert own.status_code == 200 and own.json()["tenant"] == "acme"
    assert client.post("/platform/tokens", headers=_h(t_admin),
                       json={"tenant": "globex", "role": "reader"}).status_code == 403

    # физическая изоляция SQLite
    if anamnesis.BACKEND == "sqlite":
        path = anamnesis._tenant_db_path("acme")
        assert os.path.isfile(path)
        assert "acme private fact alpha" in open(path, "rb").read().decode("utf-8", "ignore")
        assert "acme private fact alpha" not in open(
            anamnesis.DB_PATH, "rb").read().decode("utf-8", "ignore")
        con = anamnesis._conn_for_tenant("acme")
        try:
            assert con.execute("SELECT count(*) c FROM facts").fetchone()["c"] == 1
        finally:
            con.close()
        con = anamnesis._control_conn()
        try:
            assert con.execute(
                "SELECT count(*) c FROM facts WHERE text LIKE '%acme private%'"
            ).fetchone()["c"] == 0
        finally:
            con.close()


def test_token_scopes_revoke_expiry_and_disable(client):
    _tenant(client, "acme")
    narrow = _token(client, "acme", "editor", "narrow", scopes=["read"])
    assert narrow.status_code == 200
    narrow_tok = narrow.json()["token"]
    assert narrow.json()["scopes"] == ["read"]
    assert client.post("/remember", headers=_h(narrow_tok),
                       json={"text": "no write", "topic": "x"}).status_code == 403
    assert client.get("/stats", headers=_h(narrow_tok)).status_code == 200

    # скоуп выше роли запрещён
    bad = _token(client, "acme", "reader", "bad", scopes=["admin"])
    assert bad.status_code == 400
    assert _token(client, "acme", "reader", expires_at="2000-01-01T00:00:00Z").status_code == 400
    assert _token(client, "acme", "boss").status_code == 400

    token_row = _token(client, "acme", "reader", "expiring")
    tok = token_row.json()["token"]
    tid = token_row.json()["id"]
    assert client.get("/stats", headers=_h(tok)).status_code == 200
    # Просрочка проверяется на каждом запросе, даже если срок изменили в БД.
    con = anamnesis._control_conn()
    try:
        con.execute("UPDATE platform_token SET expires_at=? WHERE id=?",
                    ("2001-01-01T00:00:00+00:00", tid))
        con.commit()
    finally:
        con.close()
    assert client.get("/stats", headers=_h(tok)).status_code == 401

    rev = _token(client, "acme", "editor", "to-revoke")
    rtok = rev.json()["token"]
    rid = rev.json()["id"]
    assert client.delete(f"/platform/tokens/{rid}").status_code == 200
    assert client.get("/stats", headers=_h(rtok)).status_code == 401
    # повторное удаление идемпотентно, запись остаётся в истории
    assert client.delete(f"/platform/tokens/{rid}").status_code == 200
    hist = client.get("/platform/tokens", params={"tenant": "acme", "include_revoked": "true"}).json()["items"]
    assert any(r["id"] == rid and r["revoked_at"] for r in hist)

    # отключение тенанта блокирует его токены, включение возвращает
    live = _token(client, "acme", "admin", "live").json()["token"]
    assert client.patch("/platform/tenants/acme", json={"status": "disabled"}).status_code == 200
    assert client.get("/stats", headers=_h(live)).status_code == 401
    assert _token(client, "acme", "reader", "while-disabled").status_code == 400
    assert client.patch("/platform/tenants/acme", json={"status": "active"}).status_code == 200
    assert client.get("/stats", headers=_h(live)).status_code == 200

    # мусорный/просроченный/неизвестный токен не превращается в legacy-доступ
    assert client.get("/stats", headers=_h("ana_not-a-real-token")).status_code == 401
    assert client.get("/stats", headers=_h("wrong-token")).status_code == 200  # legacy mode TOKEN=""


def test_platform_admin_token_is_not_root(client):
    created = client.post("/platform/tokens",
                          json={"name": "ops", "role": "admin"}).json()
    tok = created["token"]
    assert created["tenant"] == "default" and tok.startswith("ana_")
    who = client.get("/platform/whoami", headers=_h(tok)).json()
    assert who["role"] == "admin" and who["is_root"] is False and who["auth"] == "token"
    assert client.get("/platform/tenants", headers=_h(tok)).status_code == 403
    assert client.post("/platform/tenants", headers=_h(tok),
                       json={"slug": "other"}).status_code == 403
    assert client.get("/platform/tokens", headers=_h(tok)).status_code == 200
    # own token cannot escape to another tenant
    _tenant(client, "acme")
    assert client.post("/platform/tokens", headers=_h(tok),
                       json={"tenant": "acme", "role": "reader"}).status_code == 403


def test_read_like_recall_hook_allowed_for_reader(client):
    _tenant(client, "acme")
    tok = _token(client, "acme", "reader", "ro").json()["token"]
    hook = client.post("/recall_hook", headers=_h(tok), json={"q": "short"})
    assert hook.status_code == 200 and hook.json()["n"] == 0
    assert client.get("/recall", headers=_h(tok), params={"q": "x"}).status_code == 200
    assert client.post("/remember", headers=_h(tok),
                       json={"text": "x", "topic": "t"}).status_code == 403


def test_tenant_ingest_worker_processes_queue(client):
    _tenant(client, "acme")
    tok = _token(client, "acme", "editor", "ingest").json()["token"]
    r = client.post("/ingest", headers=_h(tok), json={"items": [{
        "text": "acme queued fact 559901", "topic": "queue", "kind": "fact",
        "embed": False, "sha": "acme-queued-559901"}]})
    assert r.status_code == 200 and r.json()["queued"] == 1
    found = []
    for _ in range(40):
        time.sleep(0.1)
        found = client.get("/recall", headers=_h(tok), params={
            "q": "acme queued fact 559901"}).json()["items"]
        if found:
            break
    assert found, "tenant ingest queue was not processed by background worker"
    assert found[0]["text"] == "acme queued fact 559901"
    assert client.get("/recall", params={
        "q": "acme queued fact 559901"}).json()["items"] == []
    assert client.get("/ingest/stats", headers=_h(tok)).json()["queue"] == {}
