"""Этап 3: локальные аккаунты, сессии, CSRF, админ-API и CLI (SQLite).

OIDC-клиент проверяется отдельно в test_auth_oidc.py, сквозные OIDC-маршруты
и группы Authentik — в test_auth_oidc_flow.py.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

import anamnesis
import auth

ORIGIN = "http://testserver"
PASSWORD = "CorrectHorseBattery9!"
PASSWORD2 = "AnotherCorrectHorse9!"
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture()
def ui(client, monkeypatch):
    """UI включён уже после старта приложения (как динамическая настройка)."""
    monkeypatch.setenv("ANAMNESIS_UI", "1")
    monkeypatch.setenv("ANAMNESIS_AUTH_COOKIE_SECURE", "0")
    monkeypatch.delenv("ANAMNESIS_AUTH_MAX_FAILS", raising=False)
    monkeypatch.delenv("ANAMNESIS_AUTH_FAIL_WINDOW", raising=False)
    monkeypatch.delenv("ANAMNESIS_AUTH_SESSION_TTL", raising=False)
    monkeypatch.delenv("ANAMNESIS_AUTH_SESSION_IDLE", raising=False)
    monkeypatch.delenv("ANAMNESIS_TRUSTED_PROXY", raising=False)
    return client


def _make_account(mod=anamnesis, username="alice", password=PASSWORD,
                  is_root=False, email="", display_name="", ensure=True):
    con = mod._control_conn()
    try:
        account = auth.create_account(
            con, username, password, email=email,
            display_name=display_name, is_root=is_root, root_source="local")
    finally:
        con.close()
    if ensure:
        mod._ensure_tenant_store(account["profile_tenant"])
    return account


def _login(client, username="alice", password=PASSWORD, origin=ORIGIN):
    headers = {"Origin": origin} if origin else {}
    return client.post("/ui/auth/local", headers=headers,
                       json={"username": username, "password": password})


def _csrf(client) -> str:
    return client.cookies.get("anamnesis_csrf") or ""


def _mutation_headers(client, *, origin: bool = True, csrf: str | None = None):
    headers = {"Origin": ORIGIN} if origin else {}
    headers["X-CSRF-Token"] = _csrf(client) if csrf is None else csrf
    return headers


def _db_count(con, table: str) -> int:
    return int(con.execute(f"SELECT count(*) AS c FROM {table}").fetchone()["c"])


def _load_cli():
    path = REPO / "scripts" / "auth_admin.py"
    spec = importlib.util.spec_from_file_location("auth_admin_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# --- выключенная консоль и конфигурация ---------------------------------------

def test_ui_disabled_returns_404_and_api_unchanged(client, monkeypatch):
    monkeypatch.setenv("ANAMNESIS_UI", "0")
    for method, path in (
            ("GET", "/ui"), ("GET", "/ui/"), ("GET", "/ui/auth/methods"),
            ("GET", "/ui/auth/session"), ("POST", "/ui/auth/local"),
            ("GET", "/ui/auth/oidc/start"), ("GET", "/ui/api/stats"),
            ("GET", "/ui/static/app.js")):
        r = client.request(method, path, json={})
        assert r.status_code == 404, (method, path, r.status_code)
    h = client.get("/health").json()
    assert h["ui_enabled"] is False
    assert h["auth"]["local"] is False and h["auth"]["oidc"] is False
    # Публичный API в insecure-режиме тестов работает как раньше.
    r = client.post("/remember", json={"text": "ui off keeps api", "topic": "t"})
    assert r.status_code == 200 and r.json()["id"] > 0


def test_ui_startup_validation(client, monkeypatch):
    con = anamnesis._control_conn()
    try:
        monkeypatch.setenv("ANAMNESIS_UI", "1")
        for name in ("ANAMNESIS_OIDC_ISSUER", "ANAMNESIS_OIDC_CLIENT_ID",
                     "ANAMNESIS_OIDC_CLIENT_SECRET",
                     "ANAMNESIS_OIDC_REDIRECT_URI",
                     "ANAMNESIS_OIDC_AUTO_CREATE",
                     "ANAMNESIS_OIDC_ALLOWED_DOMAINS",
                     "ANAMNESIS_OIDC_ALLOWED_GROUPS"):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(RuntimeError, match="не настроен ни один способ входа"):
            auth.validate_ui_config(con, break_glass=False)
        # Legacy-токен — допустимый break-glass.
        auth.validate_ui_config(con, break_glass=True)

        # Частично заданный OIDC — ошибка, а не тихое отключение.
        monkeypatch.setenv("ANAMNESIS_OIDC_ISSUER", "https://idp.example")
        monkeypatch.setenv("ANAMNESIS_OIDC_CLIENT_ID", "cid")
        with pytest.raises(RuntimeError, match="OIDC"):
            auth.validate_ui_config(con, break_glass=True)
        monkeypatch.setenv("ANAMNESIS_OIDC_CLIENT_SECRET", "secret")
        monkeypatch.setenv("ANAMNESIS_OIDC_REDIRECT_URI",
                           "https://app.example/ui/auth/oidc/callback")
        auth.validate_ui_config(con, break_glass=False)

        # auto_create без ограничений доменами/группами запрещён.
        monkeypatch.setenv("ANAMNESIS_OIDC_AUTO_CREATE", "1")
        with pytest.raises(RuntimeError, match="ALLOWED_DOMAINS"):
            auth.validate_ui_config(con, break_glass=False)
        monkeypatch.setenv("ANAMNESIS_OIDC_ALLOWED_DOMAINS", "example.com")
        auth.validate_ui_config(con, break_glass=False)

        # http-issuer вне loopback запрещён.
        monkeypatch.setenv("ANAMNESIS_OIDC_ISSUER", "http://idp.example")
        with pytest.raises(RuntimeError):
            auth.validate_ui_config(con, break_glass=False)

        # UI=0 — проверка не применяется.
        monkeypatch.setenv("ANAMNESIS_UI", "0")
        for name in ("ANAMNESIS_OIDC_ISSUER", "ANAMNESIS_OIDC_CLIENT_ID",
                     "ANAMNESIS_OIDC_CLIENT_SECRET",
                     "ANAMNESIS_OIDC_REDIRECT_URI"):
            monkeypatch.delenv(name, raising=False)
        auth.validate_ui_config(con, break_glass=False)
    finally:
        con.close()


def test_schema_tables_and_sqlite_source_migration(client, mod, tmp_path):
    con = mod._control_conn()
    try:
        expected = {"platform_account", "platform_identity", "platform_session",
                    "platform_auth_event", "platform_auth_flow",
                    "platform_group_map"}
        if mod.BACKEND == "sqlite":
            tables = {r["name"] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            assert expected <= tables
            cols = {r[1] for r in con.execute("PRAGMA table_info(platform_member)")}
            assert "source" in cols
        else:
            tables = {r["table_name"] for r in con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema=current_schema()").fetchall()}
            assert expected <= tables
            cols = {r["column_name"] for r in con.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name='platform_member'"
            ).fetchall()}
            assert "source" in cols
    finally:
        con.close()

    # Старая platform_member без source: _migrate добавляет колонку, старые
    # назначения становятся manual и не теряются.
    old = sqlite3.connect(str(tmp_path / "old.db"))
    old.row_factory = sqlite3.Row
    old.executescript(mod.SCHEMA)
    old.execute("DROP TABLE platform_member")
    old.execute(
        "CREATE TABLE platform_member(id INTEGER PRIMARY KEY, "
        "team_slug TEXT NOT NULL, profile_slug TEXT NOT NULL, "
        "role TEXT NOT NULL DEFAULT 'reader', created_at TEXT NOT NULL, "
        "updated_at TEXT NOT NULL, UNIQUE(team_slug, profile_slug))")
    old.execute(
        "INSERT INTO platform_member(team_slug, profile_slug, role, created_at, "
        "updated_at) VALUES('acme','alice','editor','2026-01-01','2026-01-01')")
    old.commit()
    mod._migrate(old)
    cols = {r[1] for r in old.execute("PRAGMA table_info(platform_member)")}
    assert "source" in cols
    row = old.execute("SELECT role, source FROM platform_member").fetchone()
    assert row["role"] == "editor" and row["source"] == "manual"
    mod._migrate(old)  # идемпотентно
    old.close()


# --- Argon2 и вход ------------------------------------------------------------

def test_argon2_password_hash_and_rehash_at_login(ui, mod):
    import argon2

    assert auth.argon2_available()
    phc = auth.hash_password(PASSWORD)
    assert phc.startswith("$argon2id$")
    assert phc != PASSWORD and PASSWORD not in phc
    assert auth.verify_password(PASSWORD, phc) == (True, False)
    assert auth.verify_password("wrong-password", phc) == (False, False)
    with pytest.raises(auth.AuthError):
        auth.hash_password("short")
    with pytest.raises(auth.AuthError):
        auth.normalize_username("BAD NAME")
    with pytest.raises(auth.AuthError):
        auth.normalize_email("not-an-email")

    # Слабый по параметрам хеш перехешируется при успешном входе.
    account = _make_account(mod, "weak", None)
    weak = argon2.PasswordHasher(
        time_cost=1, memory_cost=8192, parallelism=1).hash(PASSWORD)
    con = mod._control_conn()
    try:
        con.execute("UPDATE platform_account SET password_hash=? WHERE id=?",
                    (weak, account["id"]))
        con.commit()
    finally:
        con.close()
    r = _login(ui, "weak", PASSWORD)
    assert r.status_code == 200
    con = mod._control_conn()
    try:
        row = con.execute("SELECT password_hash FROM platform_account WHERE id=?",
                          (account["id"],)).fetchone()
        assert row["password_hash"] != weak
        assert row["password_hash"].startswith("$argon2id$")
        assert auth.verify_password(PASSWORD, row["password_hash"])[0]
        events = con.execute(
            "SELECT kind FROM platform_auth_event WHERE account_id=? ORDER BY id",
            (account["id"],)).fetchall()
        assert [e["kind"] for e in events] == ["login_ok"]
    finally:
        con.close()


def test_local_login_session_and_cookie_flags(ui, mod, monkeypatch):
    _make_account(mod, "alice", email="alice@example.com")
    r = _login(ui, "alice")
    assert r.status_code == 200
    body = r.json()
    assert body["authenticated"] is True and body["account"]["username"] == "alice"
    assert body["account"]["email"] == "alice@example.com"
    assert body["role"] == "admin" and body["space"] == "personal"
    assert body["is_root"] is False
    csrf = body["csrf_token"]
    assert csrf == _csrf(ui) and len(csrf) >= 32
    session_cookie = ui.cookies.get("anamnesis_session")
    assert session_cookie and session_cookie != csrf
    set_cookies = r.headers.get_list("set-cookie")
    sess_header = next(h for h in set_cookies
                       if h.startswith("anamnesis_session="))
    csrf_header = next(h for h in set_cookies if h.startswith("anamnesis_csrf="))
    assert "HttpOnly" in sess_header and "SameSite=lax" in sess_header
    assert "Path=/" in sess_header and "Max-Age=43200" in sess_header
    assert "HttpOnly" not in csrf_header
    assert r.headers.get("cache-control") == "no-store"

    con = mod._control_conn()
    try:
        row = con.execute(
            "SELECT token_hash, csrf_hash, user_agent, ip_hash FROM platform_session"
        ).fetchone()
        # В БД только хеши, а не значения cookie.
        assert row["token_hash"] == auth.hash_token(session_cookie)
        assert session_cookie not in row["token_hash"]
        assert row["csrf_hash"] == auth.hash_token(csrf)
        assert csrf not in row["csrf_hash"]
        assert row["ip_hash"] and "testclient" not in row["ip_hash"]
        # Сырой IP не сохраняется в аудите.
        for ev in con.execute(
                "SELECT ip_hash, detail, subject, actor_name FROM platform_auth_event"):
            assert ev["ip_hash"] != "testclient"
            assert session_cookie not in (ev["detail"] or "")
            assert PASSWORD not in (ev["detail"] or "")
    finally:
        con.close()

    r = ui.get("/ui/auth/session")
    assert r.status_code == 200
    s = r.json()
    assert s["authenticated"] is True and s["csrf_token"] == csrf
    assert s["session"]["id"] > 0 and s["session"]["expires_at"]
    assert r.headers.get("cache-control") == "no-store"

    h = ui.get("/health").json()
    assert h["ui_enabled"] is True
    assert h["auth"]["local"] is True and h["auth"]["break_glass"] is False

    # Secure/__Host- cookie при ANAMNESIS_AUTH_COOKIE_SECURE=1 (по умолчанию).
    monkeypatch.setenv("ANAMNESIS_AUTH_COOKIE_SECURE", "1")
    r2 = _login(ui, "alice")
    assert r2.status_code == 200
    headers = r2.headers.get_list("set-cookie")
    sess = next(h for h in headers if h.startswith("__Host-anamnesis_session="))
    csrf_h = next(h for h in headers if h.startswith("__Host-anamnesis_csrf="))
    assert "Secure" in sess and "HttpOnly" in sess
    assert "Secure" in csrf_h and "HttpOnly" not in csrf_h
    assert "Domain=" not in sess


def test_login_requires_origin_and_logout_requires_csrf(ui, mod):
    _make_account(mod, "alice")
    assert _login(ui, "alice", origin=None).status_code == 403
    assert _login(ui, "alice", origin="http://evil.example").status_code == 403
    assert _login(ui, "alice", origin="null").status_code == 403
    assert _login(ui, "alice").status_code == 200

    # logout без CSRF/Origin запрещён
    assert ui.post("/ui/auth/logout", headers={"Origin": ORIGIN}).status_code == 403
    assert ui.post("/ui/auth/logout", headers={
        "Origin": ORIGIN, "X-CSRF-Token": "wrong"}).status_code == 403
    assert ui.post("/ui/auth/logout", headers={
        "X-CSRF-Token": _csrf(ui)}).status_code == 403
    assert ui.post("/ui/auth/logout", headers={
        "Origin": "http://evil.example",
        "X-CSRF-Token": _csrf(ui)}).status_code == 403
    # сессия при этом жива
    assert ui.get("/ui/auth/session").json()["authenticated"] is True
    r = ui.post("/ui/auth/logout", headers=_mutation_headers(ui))
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert ui.get("/ui/auth/session").json()["authenticated"] is False
    # Повторный logout без сессии — 401.
    assert ui.post("/ui/auth/logout", headers=_mutation_headers(ui)).status_code == 401


def test_uniform_login_errors_and_disabled_account(ui, mod):
    _make_account(mod, "alice")
    disabled = _make_account(mod, "bob")
    con = mod._control_conn()
    try:
        auth.update_account(con, disabled["id"], status="disabled")
    finally:
        con.close()
    responses = [
        ui.post("/ui/auth/local", headers={"Origin": ORIGIN}, json={
            "username": "nobody", "password": PASSWORD}),
        ui.post("/ui/auth/local", headers={"Origin": ORIGIN}, json={
            "username": "alice", "password": "wrong-password"}),
        ui.post("/ui/auth/local", headers={"Origin": ORIGIN}, json={
            "username": "alice", "password": "short"}),
        ui.post("/ui/auth/local", headers={"Origin": ORIGIN}, json={
            "username": "bob", "password": PASSWORD}),
        ui.post("/ui/auth/local", headers={"Origin": ORIGIN}, json={
            "username": "bob", "password": "wrong-password"}),
    ]
    for r in responses:
        assert r.status_code == 401
        assert r.json() == {"detail": "invalid username or password"}
        assert r.headers.get("cache-control") == "no-store"
    con = mod._control_conn()
    try:
        details = [r["detail"] for r in con.execute(
            "SELECT detail FROM platform_auth_event WHERE kind='login_fail' "
            "ORDER BY id").fetchall()]
        assert "disabled" in details
        assert details.count("invalid") == 4
    finally:
        con.close()


def test_login_lockout_by_username_and_ip(ui, mod, monkeypatch):
    monkeypatch.setenv("ANAMNESIS_AUTH_MAX_FAILS", "2")
    monkeypatch.setenv("ANAMNESIS_AUTH_FAIL_WINDOW", "60")
    _make_account(mod, "alice")
    _make_account(mod, "carol")
    for _ in range(2):
        r = _login(ui, "alice", "wrong-password")
        assert r.status_code == 401
    r = _login(ui, "alice", PASSWORD)  # даже верный пароль заблокирован
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) >= 1
    assert r.headers.get("cache-control") == "no-store"
    assert "password" not in r.text.lower()
    # Другой логин с того же IP не заблокирован.
    assert _login(ui, "carol", PASSWORD).status_code == 200
    con = mod._control_conn()
    try:
        kinds = [x["kind"] for x in con.execute(
            "SELECT kind FROM platform_auth_event ORDER BY id").fetchall()]
        assert kinds.count("login_fail") == 2
        assert kinds.count("login_locked") == 1
        row = con.execute(
            "SELECT rate_key FROM platform_auth_event WHERE kind='login_fail' "
            "LIMIT 1").fetchone()
        assert row["rate_key"] and "alice" not in row["rate_key"]
    finally:
        con.close()


def test_password_change_rotates_and_revokes_other_sessions(ui, mod):
    account = _make_account(mod, "alice")
    assert _login(ui, "alice").status_code == 200
    old_session = ui.cookies.get("anamnesis_session")
    old_csrf = _csrf(ui)
    con = mod._control_conn()
    try:
        extra = auth.create_session(con, account["id"], user_agent="other-browser")
    finally:
        con.close()

    # неверный текущий пароль
    r = ui.post("/ui/auth/password", headers=_mutation_headers(ui), json={
        "current_password": "not-the-password", "new_password": PASSWORD2})
    assert r.status_code == 403
    # политика и совпадение с текущим
    r = ui.post("/ui/auth/password", headers=_mutation_headers(ui), json={
        "current_password": PASSWORD, "new_password": "short"})
    assert r.status_code == 400
    r = ui.post("/ui/auth/password", headers=_mutation_headers(ui), json={
        "current_password": PASSWORD, "new_password": PASSWORD})
    assert r.status_code == 400
    # без CSRF нельзя
    assert ui.post("/ui/auth/password", headers={"Origin": ORIGIN}, json={
        "current_password": PASSWORD, "new_password": PASSWORD2}).status_code == 403

    r = ui.post("/ui/auth/password", headers=_mutation_headers(ui), json={
        "current_password": PASSWORD, "new_password": PASSWORD2})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["sessions_revoked"] is True
    new_session = ui.cookies.get("anamnesis_session")
    new_csrf = _csrf(ui)
    assert new_session and new_session != old_session
    assert new_csrf and new_csrf != old_csrf and body["csrf_token"] == new_csrf

    con = mod._control_conn()
    try:
        rows = con.execute(
            "SELECT id, token_hash, revoked_at FROM platform_session "
            "WHERE account_id=? ORDER BY id", (account["id"],)).fetchall()
        by_hash = {r["token_hash"]: r for r in rows}
        assert by_hash[auth.hash_token(old_session)]["revoked_at"]
        assert by_hash[auth.hash_token(extra["token"])]["revoked_at"]
        assert by_hash[auth.hash_token(new_session)]["revoked_at"] is None
        accounts = con.execute(
            "SELECT password_hash FROM platform_account WHERE id=?",
            (account["id"],)).fetchone()
        assert auth.verify_password(PASSWORD2, accounts["password_hash"])[0]
        assert not auth.verify_password(PASSWORD, accounts["password_hash"])[0]
        kinds = [x["kind"] for x in con.execute(
            "SELECT kind FROM platform_auth_event ORDER BY id").fetchall()]
        # неверный текущий пароль и отказ политики нового пароля
        assert kinds.count("password_change_fail") == 2
        assert kinds.count("password_change_ok") == 1
    finally:
        con.close()

    # Старый пароль больше не подходит, новый — работает в новой сессии.
    assert _login(ui, "alice", PASSWORD).status_code == 401
    # текущая (новая) сессия действительна
    assert ui.get("/ui/auth/session").json()["authenticated"] is True


def test_sessions_list_revoke_and_logout_all(ui, mod):
    account = _make_account(mod, "alice")
    assert _login(ui, "alice").status_code == 200
    con = mod._control_conn()
    try:
        extra = auth.create_session(con, account["id"], user_agent="second-device")
    finally:
        con.close()
    r = ui.get("/ui/auth/sessions")
    items = r.json()["items"]
    assert len(items) == 2
    current = [i for i in items if i["current"]]
    assert len(current) == 1
    other = next(i for i in items if not i["current"])
    assert other["user_agent"] == "second-device"
    assert all("token_hash" not in i and "csrf_hash" not in i for i in items)

    # Отзыв чужой для этого аккаунта сессии — 404 (нужен новый аккаунт).
    bob = _make_account(mod, "bob")
    con = mod._control_conn()
    try:
        bob_session = auth.create_session(con, bob["id"])
    finally:
        con.close()
    assert ui.delete(f"/ui/auth/sessions/{bob_session['id']}",
                     headers=_mutation_headers(ui)).status_code == 404

    r = ui.delete(f"/ui/auth/sessions/{other['id']}",
                  headers=_mutation_headers(ui))
    assert r.status_code == 200 and r.json()["current"] is False
    assert [i["id"] for i in ui.get("/ui/auth/sessions").json()["items"]] == [
        current[0]["id"]]
    con = mod._control_conn()
    try:
        assert auth.resolve_session(con, extra["token"]) is None
        assert auth.resolve_session(con, bob_session["token"]) is not None
    finally:
        con.close()

    # Отзыв текущей сессии очищает cookies.
    r = ui.delete(f"/ui/auth/sessions/{current[0]['id']}",
                  headers=_mutation_headers(ui))
    assert r.status_code == 200 and r.json()["current"] is True
    assert ui.get("/ui/auth/session").json()["authenticated"] is False

    # logout-all отзывает все сессии аккаунта.
    assert _login(ui, "alice").status_code == 200
    con = mod._control_conn()
    try:
        auth.create_session(con, account["id"])
    finally:
        con.close()
    r = ui.post("/ui/auth/logout-all", headers=_mutation_headers(ui))
    assert r.status_code == 200 and r.json()["revoked"] >= 2
    assert ui.get("/ui/auth/session").json()["authenticated"] is False
    con = mod._control_conn()
    try:
        assert con.execute(
            "SELECT count(*) AS c FROM platform_session WHERE account_id=? "
            "AND revoked_at IS NULL", (account["id"],)).fetchone()["c"] == 0
    finally:
        con.close()


def test_session_expiry_idle_and_revocation(ui, mod, monkeypatch):
    account = _make_account(mod, "alice")
    assert _login(ui, "alice").status_code == 200
    con = mod._control_conn()
    try:
        row = con.execute(
            "SELECT id FROM platform_session WHERE account_id=? AND revoked_at IS NULL",
            (account["id"],)).fetchone()
        con.execute("UPDATE platform_session SET expires_at=? WHERE id=?",
                    ("2020-01-01T00:00:00+00:00", row["id"]))
        con.commit()
    finally:
        con.close()
    assert ui.get("/ui/auth/session").json()["authenticated"] is False
    con = mod._control_conn()
    try:
        assert con.execute("SELECT revoked_at FROM platform_session WHERE id=?",
                           (row["id"],)).fetchone()["revoked_at"]
    finally:
        con.close()

    monkeypatch.setenv("ANAMNESIS_AUTH_SESSION_IDLE", "5")
    assert _login(ui, "alice").status_code == 200
    con = mod._control_conn()
    try:
        row = con.execute(
            "SELECT id FROM platform_session WHERE account_id=? AND revoked_at IS NULL",
            (account["id"],)).fetchone()
        con.execute("UPDATE platform_session SET last_seen_at=? WHERE id=?",
                    ("2020-01-01T00:00:00+00:00", row["id"]))
        con.commit()
    finally:
        con.close()
    assert ui.get("/ui/auth/session").json()["authenticated"] is False
    con = mod._control_conn()
    try:
        assert con.execute("SELECT revoked_at FROM platform_session WHERE id=?",
                           (row["id"],)).fetchone()["revoked_at"]
    finally:
        con.close()

    # Неизвестный/подделанный токен в cookie не даёт сессии.
    ui.cookies.set("anamnesis_session", "forged-session-token")
    assert ui.get("/ui/auth/session").json()["authenticated"] is False


# --- границы: сессия не ходит в API, токен не ходит в UI ---------------------

def test_browser_session_does_not_authorize_api(ui, mod, monkeypatch):
    account = _make_account(mod, "alice")
    assert _login(ui, "alice").status_code == 200
    # В реальном защищённом режиме без ANAMNESIS_TOKEN cookie-сессия не
    # должна открывать ни /platform, ни /remember.
    monkeypatch.setattr(mod, "ALLOW_INSECURE", False)
    monkeypatch.setattr(mod, "TOKEN", "")
    assert ui.get("/ui/auth/session").json()["authenticated"] is True
    assert ui.get("/platform/accounts").status_code == 401
    assert ui.get("/platform/whoami").status_code == 401
    assert ui.post("/remember", json={"text": "cookie only"}).status_code == 401
    assert ui.get("/stats").status_code == 401

    # Платформенный ana_-токен по-прежнему работает и видит только свой store.
    raw = "ana_" + "test-platform-token-1234567890"
    con = mod._control_conn()
    try:
        con.execute(
            "INSERT INTO platform_token(tenant_slug, name, token_hash, "
            "token_prefix, role, scopes, created_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (account["profile_tenant"], "test", auth.hash_token(raw), raw[:8],
             "editor", "", "2026-12-30T00:00:00+00:00"))
        con.commit()
    finally:
        con.close()
    h = {"Authorization": "Bearer " + raw}
    who = ui.get("/platform/whoami", headers=h)
    assert who.status_code == 200
    assert who.json()["auth"] == "token"
    assert who.json()["tenant"] == account["profile_tenant"]
    assert who.json()["profile"] == account["profile"]
    assert ui.post("/remember", headers=h, json={
        "text": "api token still works", "topic": "t"}).status_code == 200
    # Это не root — админ-API аккаунтов ему закрыт.
    assert ui.get("/platform/accounts", headers=h).status_code == 403

    # С другой стороны, API-токен в заголовке не создаёт UI-сессию.
    assert ui.get("/ui/auth/session", headers=h).json()["authenticated"] is True
    assert ui.get("/ui/auth/session", headers=h).json()["account"]["username"] == "alice"
    ui.cookies.clear()
    r = ui.get("/ui/auth/session", headers=h)
    assert r.status_code == 200 and r.json()["authenticated"] is False
    # А logout без cookie-сессии — 401, даже с токеном.
    assert ui.post("/ui/auth/logout", headers={
        **h, "Origin": ORIGIN, "X-CSRF-Token": "x"}).status_code == 401


def test_admin_api_requires_root_and_token(tmp_path, monkeypatch, client, mod):
    # Включаем защищённый режим: статический root-токен как break-glass.
    monkeypatch.setenv("ANAMNESIS_UI", "1")
    monkeypatch.setenv("ANAMNESIS_AUTH_COOKIE_SECURE", "0")
    monkeypatch.setattr(mod, "ALLOW_INSECURE", False)
    monkeypatch.setattr(mod, "TOKEN", "root-secret-token")
    _make_account(mod, "alice")
    root = {"Authorization": "Bearer root-secret-token"}
    # Без токена и с cookie-сессией админ-API закрыт.
    assert _login(client, "alice").status_code == 200
    assert client.get("/platform/accounts").status_code == 401
    assert client.get("/platform/accounts", headers=root).status_code == 200
    r = client.post("/platform/accounts", headers=root, json={
        "username": "bob", "password": PASSWORD, "email": "bob@example.com",
        "display_name": "Bob"})
    assert r.status_code == 200
    bob = r.json()["account"]
    assert bob["username"] == "bob" and bob["profile"] == "bob"
    assert bob["has_password"] is True
    assert "password_hash" not in bob and PASSWORD not in r.text
    # Пароль в БД — Argon2id, не открытый текст.
    con = mod._control_conn()
    try:
        phc = con.execute("SELECT password_hash FROM platform_account WHERE id=?",
                          (bob["id"],)).fetchone()["password_hash"]
        assert phc.startswith("$argon2id$") and PASSWORD not in phc
        assert con.execute("SELECT 1 FROM platform_tenant WHERE slug=?",
                           ("u_bob",)).fetchone()
        assert con.execute("SELECT 1 FROM platform_profile WHERE slug=?",
                           ("bob",)).fetchone()
    finally:
        con.close()
    # Неверный токен и обычный платформенный токен — не root.
    assert client.get("/platform/accounts", headers={
        "Authorization": "Bearer wrong"}).status_code == 401
    r = client.post("/platform/tokens", headers=root, json={
        "profile": "bob", "role": "admin", "name": "bob-admin"})
    assert r.status_code == 200
    bob_token = r.json()["token"]
    r = client.get("/platform/accounts", headers={
        "Authorization": "Bearer " + bob_token})
    assert r.status_code == 403


# --- админ-API аккаунтов ------------------------------------------------------

def test_admin_accounts_crud_password_sessions_and_audit(ui, mod):
    # В insecure-режиме тестов legacy-root доступен без заголовка.
    r = ui.post("/platform/accounts", json={
        "username": "alice", "password": PASSWORD, "email": "Alice@Example.com",
        "display_name": "Alice A"})
    assert r.status_code == 200
    alice = r.json()["account"]
    assert alice["username"] == "alice"
    assert alice["email"] == "alice@example.com"
    assert alice["display_name"] == "Alice A"
    assert alice["is_root"] is False and alice["status"] == "active"
    assert alice["has_password"] is True and alice["profile"] == "alice"
    assert alice["root_source"] == "" and alice["last_login_at"] is None

    # дубликаты и невалидные данные
    assert ui.post("/platform/accounts", json={
        "username": "alice", "password": PASSWORD}).status_code == 409
    assert ui.post("/platform/accounts", json={
        "username": "bob", "password": "short"}).status_code == 400
    assert ui.post("/platform/accounts", json={
        "username": "bob", "password": PASSWORD,
        "email": "bad-email"}).status_code == 400
    # OIDC-аккаунт без локального пароля создать можно.
    r = ui.post("/platform/accounts", json={
        "username": "oidcuser", "email": "oidc@example.com"})
    assert r.status_code == 200
    oidc_acc = r.json()["account"]
    assert oidc_acc["has_password"] is False

    r = ui.get("/platform/accounts")
    items = r.json()["items"]
    assert {i["username"] for i in items} >= {"alice", "oidcuser"}
    assert all("password_hash" not in i for i in items)
    assert ui.get("/platform/accounts?query=ALI").json()["items"][0]["username"] == "alice"
    assert {i["username"] for i in ui.get(
        "/platform/accounts?status=disabled").json()["items"]} == set()

    one = ui.get(f"/platform/accounts/{alice['id']}").json()["account"]
    assert one["username"] == "alice" and one["identities"] == []
    assert ui.get("/platform/accounts/99999").status_code == 404

    # PATCH: имя, email, статус, root.
    r = ui.patch(f"/platform/accounts/{alice['id']}", json={
        "display_name": "Alice B", "email": "new@example.com"})
    assert r.status_code == 200
    a = r.json()["account"]
    assert a["display_name"] == "Alice B" and a["email"] == "new@example.com"
    assert ui.patch(f"/platform/accounts/{alice['id']}", json={}).status_code == 400
    assert ui.patch(f"/platform/accounts/{alice['id']}", json={
        "status": "weird"}).status_code == 400
    assert ui.patch("/platform/accounts/99999", json={
        "display_name": "X"}).status_code == 404
    # второй аккаунт с тем же email — 409
    bob = ui.post("/platform/accounts", json={
        "username": "bob", "password": PASSWORD, "email": "bob@example.com"}).json()["account"]
    assert ui.patch(f"/platform/accounts/{bob['id']}", json={
        "email": "new@example.com"}).status_code == 409

    # root: выдать; это первый root-аккаунт, поэтому снять его нельзя.
    r = ui.patch(f"/platform/accounts/{alice['id']}", json={"is_root": True})
    assert r.status_code == 200 and r.json()["account"]["is_root"] is True
    assert r.json()["account"]["root_source"] == "local"
    r = ui.patch(f"/platform/accounts/{alice['id']}", json={"is_root": False})
    assert r.status_code == 409
    # Второй root-аккаунт позволяет снять root с Алисы.
    root2 = ui.post("/platform/accounts", json={
        "username": "root2", "password": PASSWORD, "is_root": True}).json()["account"]
    assert root2["is_root"] is True and root2["root_source"] == "local"
    r = ui.patch(f"/platform/accounts/{alice['id']}", json={"is_root": False})
    assert r.status_code == 200 and r.json()["account"]["is_root"] is False
    assert r.json()["account"]["root_source"] == ""

    # сессии alice: логин + вторая сессия
    assert _login(ui, "alice").status_code == 200
    con = mod._control_conn()
    try:
        auth.create_session(con, alice["id"], user_agent="admin-view-extra")
    finally:
        con.close()
    sess = ui.get(f"/platform/accounts/{alice['id']}/sessions").json()["items"]
    assert len(sess) == 2
    assert ui.delete(f"/platform/accounts/{alice['id']}/sessions/{sess[0]['id']}",
                     headers={"Origin": ORIGIN}).status_code == 200
    assert len(ui.get(f"/platform/accounts/{alice['id']}/sessions").json()["items"]) == 1
    assert ui.delete("/platform/accounts/99999/sessions/1",
                     headers={"Origin": ORIGIN}).status_code == 404

    # Сброс пароля без значения — генерируется и показывается один раз; сессии отозваны.
    r = ui.post(f"/platform/accounts/{alice['id']}/password", json={})
    assert r.status_code == 200
    gen = r.json()
    assert gen["generated"] is True and gen["sessions_revoked"] is True
    new_password = gen["password"]
    assert len(new_password) >= 12
    assert r.headers.get("cache-control") == "no-store"
    assert ui.get(f"/platform/accounts/{alice['id']}/sessions").json()["items"] == []
    # Старый пароль и старая сессия не работают.
    assert _login(ui, "alice", PASSWORD).status_code == 401
    assert ui.get("/ui/auth/session").json()["authenticated"] is False
    assert _login(ui, "alice", new_password).status_code == 200
    # Сброс заданным паролем — значение не возвращается.
    r = ui.post(f"/platform/accounts/{alice['id']}/password",
                json={"password": PASSWORD2})
    assert r.status_code == 200
    assert r.json()["generated"] is False and "password" not in r.json()
    assert _login(ui, "alice", PASSWORD2).status_code == 200
    assert ui.post(f"/platform/accounts/{alice['id']}/password",
                   json={"password": "short"}).status_code == 400

    # Отключение отзывает сессии и запрещает вход; включение возвращает вход.
    r = ui.patch(f"/platform/accounts/{alice['id']}", json={"status": "disabled"})
    assert r.status_code == 200 and r.json()["account"]["status"] == "disabled"
    assert ui.get("/ui/auth/session").json()["authenticated"] is False
    assert _login(ui, "alice", PASSWORD2).status_code == 401
    assert _login(ui, "alice", PASSWORD2).json() == {
        "detail": "invalid username or password"}
    r = ui.patch(f"/platform/accounts/{alice['id']}", json={"status": "active"})
    assert r.status_code == 200
    assert _login(ui, "alice", PASSWORD2).status_code == 200

    # identities: привязка, список, дубликат, отвязка
    r = ui.post(f"/platform/accounts/{alice['id']}/identities", json={
        "provider": "authentik", "subject": "sub-123",
        "email": "alice@example.com", "email_verified": True})
    assert r.status_code == 200
    ident = r.json()["identity"]
    assert ident["provider"] == "authentik" and ident["subject"] == "sub-123"
    assert ident["email_verified"] is True and ident["email"] == "alice@example.com"
    assert ui.post(f"/platform/accounts/{alice['id']}/identities", json={
        "provider": "authentik", "subject": "sub-123"}).status_code == 409
    assert ui.post(f"/platform/accounts/{bob['id']}/identities", json={
        "provider": "authentik", "subject": "sub-123"}).status_code == 409
    assert ui.post(f"/platform/accounts/{alice['id']}/identities", json={
        "provider": "Bad Provider", "subject": "x"}).status_code == 400
    assert ui.post("/platform/accounts/99999/identities", json={
        "provider": "authentik", "subject": "x"}).status_code == 404
    lst = ui.get(f"/platform/accounts/{alice['id']}/identities").json()["items"]
    assert [i["subject"] for i in lst] == ["sub-123"]
    assert ui.delete(
        f"/platform/accounts/{bob['id']}/identities/{ident['id']}"
    ).status_code == 404
    r = ui.delete(f"/platform/accounts/{alice['id']}/identities/{ident['id']}")
    assert r.status_code == 200 and r.json()["unlinked"] is True
    assert ui.get(f"/platform/accounts/{alice['id']}/identities").json()["items"] == []
    assert ui.delete(
        f"/platform/accounts/{alice['id']}/identities/{ident['id']}").status_code == 404

    # Аудит: читается, фильтруется, не содержит паролей/токенов.
    r = ui.get("/platform/auth/events?limit=200")
    assert r.status_code == 200
    events = r.json()["items"]
    kinds = {e["kind"] for e in events}
    assert {"account_create", "account_update", "password_reset",
            "session_revoke", "session_revoke_all", "account_disable",
            "account_enable", "identity_link", "identity_unlink",
            "root_grant", "root_revoke"} <= kinds
    blob = json.dumps(events, ensure_ascii=False)
    for secret in (PASSWORD, PASSWORD2, new_password, "root-secret-token"):
        assert secret not in blob
    # фильтры
    filtered = ui.get(
        f"/platform/auth/events?account_id={alice['id']}&kind=password_reset").json()["items"]
    assert filtered and all(e["kind"] == "password_reset" for e in filtered)
    assert all(e["account_id"] == alice["id"] for e in filtered)
    first = events[0]
    older = ui.get(f"/platform/auth/events?before_id={first['id']}").json()["items"]
    assert all(e["id"] < first["id"] for e in older)
    assert ui.get("/platform/auth/events?kind=BAD KIND").status_code == 400
    assert ui.get("/platform/auth/events?limit=0").status_code == 422


def test_last_root_cannot_be_disabled_or_demoted(ui, mod):
    root = _make_account(mod, "root1", is_root=True)
    r = ui.patch(f"/platform/accounts/{root['id']}", json={"status": "disabled"})
    assert r.status_code == 409
    assert ui.patch(f"/platform/accounts/{root['id']}", json={
        "is_root": False}).status_code == 409
    # Профиль последнего root тоже не выключаем.
    r = ui.patch("/platform/profiles/root1", json={"status": "disabled"})
    assert r.status_code == 409
    # Второй root — теперь можно.
    root2 = _make_account(mod, "root2", is_root=True)
    assert ui.patch(f"/platform/accounts/{root['id']}", json={
        "status": "disabled"}).status_code == 200
    assert ui.patch(f"/platform/accounts/{root2['id']}", json={
        "status": "disabled"}).status_code == 409
    assert ui.patch(f"/platform/accounts/{root2['id']}", json={
        "is_root": False}).status_code == 409
    assert ui.patch(f"/platform/accounts/{root['id']}", json={
        "status": "active"}).status_code == 200
    assert ui.patch(f"/platform/accounts/{root2['id']}", json={
        "is_root": False}).status_code == 200


# --- команды, членство и роли сессии -----------------------------------------

def test_ui_session_team_context_and_member_source(ui, mod):
    _make_account(mod, "alice")
    r = ui.post("/platform/teams", json={"slug": "acme", "name": "Acme"})
    assert r.status_code == 200
    assert _login(ui, "alice").status_code == 200
    # не участник — 403
    assert ui.get("/ui/auth/session",
                  headers={"X-Context-Team": "acme"}).status_code == 403
    r = ui.post("/platform/teams/acme/members",
                json={"profile": "alice", "role": "reader"})
    assert r.status_code == 200 and r.json()["source"] == "manual"
    r = ui.get("/ui/auth/session", headers={"X-Context-Team": "acme"})
    assert r.status_code == 200
    s = r.json()
    assert s["role"] == "reader" and s["team"] == "acme" and s["space"] == "team"
    assert s["is_root"] is False and s["account"]["username"] == "alice"
    # без заголовка — снова личный профиль с правами владельца
    s2 = ui.get("/ui/auth/session").json()
    assert s2["role"] == "admin" and s2["team"] is None and s2["space"] == "personal"

    # Ручное повышение роли помечает source=manual.
    r = ui.patch("/platform/teams/acme/members/alice", json={"role": "editor"})
    assert r.status_code == 200 and r.json()["source"] == "manual"
    s3 = ui.get("/ui/auth/session", headers={"X-Context-Team": "acme"}).json()
    assert s3["role"] == "editor"
    members = ui.get("/platform/teams/acme/members").json()["items"]
    assert members[0]["source"] == "manual"


def test_audit_events_limit_and_provider_filter(ui, mod):
    _make_account(mod, "a1")
    _make_account(mod, "a2")
    for _ in range(3):
        _login(ui, "a1", "wrong-password")
    assert _login(ui, "a2").status_code == 200
    events = ui.get("/platform/auth/events?kind=login_fail&limit=2").json()["items"]
    assert len(events) == 2 and all(e["kind"] == "login_fail" for e in events)
    # provider фильтр: обычные события без provider
    assert ui.get("/platform/auth/events?provider=authentik").json()["items"] == []


# --- CLI ----------------------------------------------------------------------

def test_cli_bootstrap_and_lifecycle(ui, mod, capsys):
    cli = _load_cli()
    # bootstrap с паролем: пароль не печатается
    assert cli.main(["bootstrap", "--username", "root1", "--password", PASSWORD,
                     "--email", "root1@example.com"]) == 0
    out = capsys.readouterr().out
    assert "root1" in out and PASSWORD not in out
    con = mod._control_conn()
    try:
        row = auth.get_account_by_username(con, "root1")
        assert row["is_root"] == 1 and row["root_source"] == "local"
        assert auth.verify_password(PASSWORD, row["password_hash"])[0]
        assert con.execute("SELECT 1 FROM platform_tenant WHERE slug=?",
                           ("u_root1",)).fetchone()
        assert con.execute("SELECT 1 FROM platform_profile WHERE slug=?",
                           ("root1",)).fetchone()
        kinds = [e["kind"] for e in con.execute(
            "SELECT kind FROM platform_auth_event ORDER BY id").fetchall()]
        assert "account_create" in kinds and "root_grant" in kinds
    finally:
        con.close()
    # повторный bootstrap без --force отказ
    assert cli.main(["bootstrap", "--username", "root2",
                     "--password", PASSWORD]) == 2
    assert "уже существует" in capsys.readouterr().err
    # bootstrap --force создаёт второй root
    assert cli.main(["bootstrap", "--username", "root2", "--password",
                     PASSWORD2, "--force"]) == 0
    capsys.readouterr()

    assert cli.main(["account", "create", "--username", "alice",
                     "--password", PASSWORD, "--email", "alice@example.com"]) == 0
    out = capsys.readouterr().out
    assert "alice" in out and PASSWORD not in out
    assert cli.main(["account", "create", "--username", "alice",
                     "--password", PASSWORD]) == 2
    assert "уже существует" in capsys.readouterr().err
    # OIDC-only аккаунт без пароля
    assert cli.main(["account", "create", "--username", "oidconly",
                     "--no-password"]) == 0
    out = capsys.readouterr().out
    assert "OIDC" in out

    # список в JSON
    assert cli.main(["account", "list", "--json"]) == 0
    accounts = json.loads(capsys.readouterr().out)
    assert {a["username"] for a in accounts} >= {"root1", "root2", "alice", "oidconly"}
    assert all("password_hash" not in a for a in accounts)

    # passwd --generate печатает новый пароль один раз; вход с ним работает
    assert cli.main(["account", "passwd", "--username", "alice",
                     "--generate"]) == 0
    out = capsys.readouterr().out
    marker = "Пароль (показывается один раз): "
    generated = out.split(marker, 1)[1].strip().splitlines()[0]
    assert _login(ui, "alice", generated).status_code == 200
    assert _login(ui, "alice", PASSWORD).status_code == 401

    # сессии: список, отзыв
    assert cli.main(["sessions", "list", "--username", "alice", "--json"]) == 0
    sessions = json.loads(capsys.readouterr().out)
    assert len(sessions) >= 1
    assert cli.main(["sessions", "revoke", "--username", "alice"]) == 0
    assert "Отозвано" in capsys.readouterr().out
    assert ui.get("/ui/auth/session").json()["authenticated"] is False

    # отключение/включение
    assert cli.main(["account", "disable", "--username", "alice"]) == 0
    capsys.readouterr()
    assert _login(ui, "alice", generated).status_code == 401
    assert cli.main(["account", "enable", "--username", "alice"]) == 0
    capsys.readouterr()
    assert _login(ui, "alice", generated).status_code == 200

    # identity link/unlink
    assert cli.main(["identity", "link", "--username", "alice",
                     "--provider", "authentik", "--subject", "sub-cli",
                     "--email", "alice@example.com",
                     "--email-verified"]) == 0
    assert "sub-cli" in capsys.readouterr().out
    assert cli.main(["identity", "link", "--username", "alice",
                     "--provider", "authentik", "--subject", "sub-cli"]) == 2
    capsys.readouterr()
    assert cli.main(["identity", "unlink", "--username", "alice",
                     "--provider", "authentik", "--subject", "sub-cli"]) == 0
    assert "отвязана" in capsys.readouterr().out

    # защита последнего root: root2 снять можно (root1 есть), последний root1 — нет.
    assert cli.main(["root", "revoke", "--username", "root2"]) == 0
    capsys.readouterr()
    assert cli.main(["root", "revoke", "--username", "root1"]) == 2
    assert "последний" in capsys.readouterr().err
    assert cli.main(["root", "revoke", "--username", "root1", "--force"]) == 0
    assert "root=no" in capsys.readouterr().out
    assert cli.main(["root", "grant", "--username", "alice"]) == 0
    assert "root=yes" in capsys.readouterr().out

    con = mod._control_conn()
    try:
        kinds = [e["kind"] for e in con.execute(
            "SELECT kind FROM platform_auth_event ORDER BY id").fetchall()]
        assert {"password_reset", "session_revoke_all", "account_disable",
                "account_enable", "identity_link", "identity_unlink",
                "root_revoke", "root_grant"} <= set(kinds)
    finally:
        con.close()
