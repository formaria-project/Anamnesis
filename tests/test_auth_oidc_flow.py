"""Этап 3: сквозные OIDC-маршруты (Authorization Code + PKCE) с fake IdP.

Сетевой клиент в ``auth_oidc`` проверяется отдельно в ``test_auth_oidc.py``;
здесь подменены только три сетевые функции (discover/exchange_code/fetch_userinfo).
Проверяются: state-cookie, одноразовость flow, безопасный next, ошибки без
утечки секретов, автосоздание/привязка по email, группы и root, админ-API
групповых правил.
"""
from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient

import anamnesis
import auth
import auth_oidc

ISSUER = "https://idp.example"
AUTHORIZE = ISSUER + "/application/o/authorize/"
TOKEN_ENDPOINT = ISSUER + "/application/o/token/"
USERINFO_ENDPOINT = ISSUER + "/application/o/userinfo/"
REDIRECT = "https://app.example/ui/auth/oidc/callback"
SECRET = "super-secret-client-value-42"
ACCESS_TOKEN = "access-token-secret-xyz"
PROVIDER = "authentik"

_OIDC_ENV = (
    "ANAMNESIS_UI", "ANAMNESIS_AUTH_COOKIE_SECURE",
    "ANAMNESIS_OIDC_ISSUER", "ANAMNESIS_OIDC_CLIENT_ID",
    "ANAMNESIS_OIDC_CLIENT_SECRET", "ANAMNESIS_OIDC_REDIRECT_URI",
    "ANAMNESIS_OIDC_PROVIDER", "ANAMNESIS_OIDC_SCOPES",
    "ANAMNESIS_OIDC_TIMEOUT", "ANAMNESIS_OIDC_AUTO_CREATE",
    "ANAMNESIS_OIDC_ALLOWED_DOMAINS", "ANAMNESIS_OIDC_ALLOWED_GROUPS",
    "ANAMNESIS_OIDC_LINK_EMAIL", "ANAMNESIS_OIDC_FLOW_TTL",
    "ANAMNESIS_TRUSTED_PROXY",
)


class FakeIdP:
    def __init__(self) -> None:
        self.disco = {
            "issuer": ISSUER,
            "authorization_endpoint": AUTHORIZE,
            "token_endpoint": TOKEN_ENDPOINT,
            "userinfo_endpoint": USERINFO_ENDPOINT,
        }
        self.userinfo = {
            "sub": "sub-1", "email": "new.user@example.com",
            "email_verified": True, "groups": ["anamnesis-users"],
        }
        self.start_error: Exception | None = None
        self.exchange_error: Exception | None = None
        self.userinfo_error: Exception | None = None
        self.token = ACCESS_TOKEN
        self.calls = {"discover": 0, "exchange": [], "userinfo": []}


@pytest.fixture()
def oidc(client, monkeypatch):
    idp = FakeIdP()
    for name in _OIDC_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANAMNESIS_UI", "1")
    monkeypatch.setenv("ANAMNESIS_AUTH_COOKIE_SECURE", "0")
    monkeypatch.setenv("ANAMNESIS_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("ANAMNESIS_OIDC_CLIENT_ID", "anamnesis-web")
    monkeypatch.setenv("ANAMNESIS_OIDC_CLIENT_SECRET", SECRET)
    monkeypatch.setenv("ANAMNESIS_OIDC_REDIRECT_URI", REDIRECT)
    monkeypatch.setenv("ANAMNESIS_OIDC_PROVIDER", PROVIDER)
    monkeypatch.setenv("ANAMNESIS_OIDC_AUTO_CREATE", "1")
    monkeypatch.setenv("ANAMNESIS_OIDC_ALLOWED_GROUPS", "anamnesis-users")
    monkeypatch.setenv("ANAMNESIS_OIDC_LINK_EMAIL", "0")

    async def fake_discover(config, transport=None):
        idp.calls["discover"] += 1
        if idp.start_error is not None:
            raise idp.start_error
        return dict(idp.disco)

    async def fake_exchange(config, discovery, code, code_verifier, transport=None):
        idp.calls["exchange"].append((code, code_verifier))
        if idp.exchange_error is not None:
            raise idp.exchange_error
        return idp.token

    async def fake_userinfo(config, discovery, access_token, transport=None):
        idp.calls["userinfo"].append(access_token)
        if idp.userinfo_error is not None:
            raise idp.userinfo_error
        return dict(idp.userinfo)

    monkeypatch.setattr(auth_oidc, "discover", fake_discover)
    monkeypatch.setattr(auth_oidc, "exchange_code", fake_exchange)
    monkeypatch.setattr(auth_oidc, "fetch_userinfo", fake_userinfo)
    return idp


# --- helpers ------------------------------------------------------------------

def _start(client, next_path: str | None = None, headers: dict | None = None):
    url = "/ui/auth/oidc/start"
    if next_path is not None:
        url += "?next=" + quote(next_path, safe="")
    return client.get(url, headers=headers or {}, follow_redirects=False)


def _parse_start(resp):
    assert resp.status_code == 302, (resp.status_code, resp.text[:500])
    location = resp.headers["location"]
    parts = urlsplit(location)
    assert parts.scheme == "https" and parts.netloc == "idp.example"
    return parts, parse_qs(parts.query)


def _state_from(resp) -> str:
    _parts, q = _parse_start(resp)
    assert len(q["state"]) == 1
    return q["state"][0]


def _callback(client, state: str, *, code: str | None = "auth-code-1",
              error: str | None = None, headers: dict | None = None):
    params = {"state": state}
    if code is not None:
        params["code"] = code
    if error is not None:
        params["error"] = error
    return client.get("/ui/auth/oidc/callback?" + urlencode(params),
                      headers=headers or {}, follow_redirects=False)


def _error_code(resp) -> str:
    assert resp.status_code == 303, (resp.status_code, resp.text[:300])
    location = resp.headers["location"]
    assert location.startswith("/ui/?auth_error="), location
    return parse_qs(urlsplit(location).query)["auth_error"][0]


def _attempt(client, idp, userinfo: dict, next_path: str | None = None):
    client.cookies.clear()
    idp.userinfo = dict(userinfo)
    state = _state_from(_start(client, next_path))
    return _callback(client, state)


def _count(mod, table: str) -> int:
    con = mod._control_conn()
    try:
        return int(con.execute(f"SELECT count(*) AS c FROM {table}").fetchone()["c"])
    finally:
        con.close()


def _rows(mod, sql: str, params: tuple = ()) -> list[dict]:
    con = mod._control_conn()
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def _events(mod) -> list[dict]:
    return _rows(mod, "SELECT * FROM platform_auth_event ORDER BY id")


def _account(mod, username: str) -> dict | None:
    rows = _rows(mod, "SELECT * FROM platform_account WHERE username=?", (username,))
    return rows[0] if rows else None


def _flow(mod, state: str) -> dict | None:
    rows = _rows(
        mod, "SELECT * FROM platform_auth_flow WHERE state_hash=?",
        (auth.hash_token(state),))
    return rows[0] if rows else None


def _make_account(mod, username, *, password=None, is_root=False,
                  root_source="local", email="", provider="", subject=""):
    con = mod._control_conn()
    try:
        account = auth.create_account(
            con, username, password, email=email, display_name=username.title(),
            is_root=is_root, root_source=root_source, provider=provider,
            subject=subject)
    finally:
        con.close()
    mod._ensure_tenant_store(account["profile_tenant"])
    return account


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


# --- start --------------------------------------------------------------------

def test_oidc_start_pkce_state_cookie_and_safe_next(oidc, client, mod):
    r = _start(client, "/ui/doctor?x=1")
    parts, q = _parse_start(r)
    assert parts.path == "/application/o/authorize/"
    assert q["response_type"] == ["code"]
    assert q["client_id"] == ["anamnesis-web"]
    assert q["redirect_uri"] == [REDIRECT]
    assert q["scope"] == ["openid profile email"]
    assert q["code_challenge_method"] == ["S256"]
    state = q["state"][0]
    challenge = q["code_challenge"][0]
    assert len(state) >= 32 and len(challenge) >= 32
    assert SECRET not in r.headers["location"]
    assert ACCESS_TOKEN not in r.headers["location"]

    # state-cookie: HttpOnly, SameSite=Lax, Path=/, без Secure при secure=0.
    raw_cookies = "\n".join(r.headers.get_list("set-cookie"))
    low = raw_cookies.lower()
    assert auth.state_cookie_name() in raw_cookies
    assert "httponly" in low and "samesite=lax" in low and "path=/" in low
    assert "max-age=600" in low
    assert "secure" not in low
    assert client.cookies.get(auth.state_cookie_name()) == state

    flow = _flow(mod, state)
    assert flow is not None and flow["used_at"] is None
    assert flow["state_hash"] == auth.hash_token(state)
    assert flow["state_hash"] != state
    assert flow["provider"] == PROVIDER
    assert flow["redirect_uri"] == REDIRECT
    assert flow["next_path"] == "/ui/doctor?x=1"
    verifier = flow["code_verifier"]
    assert len(verifier) >= 43 and _pkce_challenge(verifier) == challenge
    assert flow["expires_at"] > flow["created_at"]
    assert _rows(mod, "SELECT 1 FROM platform_auth_flow WHERE code_verifier=?",
                 (challenge,)) == []
    assert _rows(mod, "SELECT 1 FROM platform_auth_flow WHERE state_hash=?",
                 (state,)) == []

    starts = [e for e in _events(mod) if e["kind"] == "oidc_start"]
    assert len(starts) == 1
    assert starts[0]["provider"] == PROVIDER and starts[0]["detail"] == "started"
    assert state not in json.dumps(starts[0], ensure_ascii=False)
    assert verifier not in json.dumps(starts[0], ensure_ascii=False)

    # health показывает включённый UI и OIDC, но не секреты.
    h = client.get("/health")
    assert h.status_code == 200
    hdata = h.json()
    assert hdata["ui_enabled"] is True
    assert hdata["auth"]["oidc"] is True
    assert hdata["auth"]["oidc_provider"] == PROVIDER
    assert SECRET not in h.text and ACCESS_TOKEN not in h.text

    # Опасные next не принимаются: flow сохраняет /ui/.
    for bad in ("//evil.example/x", "https://evil.example/x",
                "/ui/../platform/accounts", "/ui/%2e%2e/platform/accounts",
                "/platform/accounts", "/ui\\evil", "/ui/%2f%2fevil.example"):
        r = _start(client, bad)
        bad_state = _state_from(r)
        bad_flow = _flow(mod, bad_state)
        assert bad_flow is not None and bad_flow["next_path"] == "/ui/", bad
    # Корректный путь /ui и /ui/... остаётся как есть.
    r = _start(client, "/ui/")
    assert _flow(mod, _state_from(r))["next_path"] == "/ui/"

    # Cross-origin start отклоняется и не создаёт flow.
    flows_before = _count(mod, "platform_auth_flow")
    for headers in ({"Origin": "https://evil.example"},
                    {"Referer": "https://evil.example/ui/"}):
        rr = client.get("/ui/auth/oidc/start", headers=headers,
                        follow_redirects=False)
        assert rr.status_code == 403
    assert _count(mod, "platform_auth_flow") == flows_before


def test_oidc_start_errors_and_ui_disabled(oidc, client, mod, monkeypatch):
    # discovery упал: безопасный JSON, без секретов/URL.
    oidc.start_error = auth_oidc.OidcError(
        "discovery_network", "сеть: " + SECRET + " https://idp.example/x")
    r = _start(client)
    assert r.status_code == 502
    assert r.json() == {"detail": "OIDC discovery failed",
                        "code": "discovery_network"}
    assert SECRET not in r.text and ACCESS_TOKEN not in r.text
    fails = [e for e in _events(mod) if e["kind"] == "oidc_fail"]
    assert fails[-1]["detail"] == "discovery_network"
    assert fails[-1]["provider"] == PROVIDER
    assert SECRET not in json.dumps(fails[-1], ensure_ascii=False)
    oidc.start_error = None

    # Частичная конфигурация — 503, отдельного flow нет.
    monkeypatch.delenv("ANAMNESIS_OIDC_CLIENT_SECRET", raising=False)
    r = _start(client)
    assert r.status_code == 503
    assert r.json()["detail"] == "OIDC is not configured correctly"
    assert SECRET not in r.text
    monkeypatch.setenv("ANAMNESIS_OIDC_CLIENT_SECRET", SECRET)

    # auto_create без доменов/групп запрещён.
    monkeypatch.setenv("ANAMNESIS_OIDC_AUTO_CREATE", "1")
    monkeypatch.delenv("ANAMNESIS_OIDC_ALLOWED_GROUPS", raising=False)
    monkeypatch.delenv("ANAMNESIS_OIDC_ALLOWED_DOMAINS", raising=False)
    r = _start(client)
    assert r.status_code == 503

    # issuer по plain http вне loopback — ошибка конфигурации.
    monkeypatch.setenv("ANAMNESIS_OIDC_ALLOWED_GROUPS", "anamnesis-users")
    monkeypatch.setenv("ANAMNESIS_OIDC_ISSUER", "http://idp.example")
    r = _start(client)
    assert r.status_code == 503
    monkeypatch.setenv("ANAMNESIS_OIDC_ISSUER", ISSUER)

    # Консоль выключена — 404 и для start, и для callback.
    monkeypatch.setenv("ANAMNESIS_UI", "0")
    assert _start(client).status_code == 404
    assert _callback(client, "whatever").status_code == 404
    monkeypatch.setenv("ANAMNESIS_UI", "1")

    # OIDC вообще не настроен.
    for name in ("ANAMNESIS_OIDC_ISSUER", "ANAMNESIS_OIDC_CLIENT_ID",
                 "ANAMNESIS_OIDC_CLIENT_SECRET", "ANAMNESIS_OIDC_REDIRECT_URI"):
        monkeypatch.delenv(name, raising=False)
    r = _start(client)
    assert r.status_code == 404
    assert r.json()["detail"] == "OIDC is not configured"
    r = _callback(client, "whatever")
    assert _error_code(r) == "oidc_not_configured"
    assert _count(mod, "platform_account") == 0


# --- callback: успех и повторный вход -----------------------------------------

def test_oidc_callback_creates_account_identity_and_session(oidc, client, mod):
    r = _start(client, "/ui/doctor")
    state = _state_from(r)
    flow = _flow(mod, state)
    verifier = flow["code_verifier"]

    r = _callback(client, state, code="auth-code-123")
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/ui/doctor"
    loc_and_body = r.headers["location"] + r.text
    assert "auth-code-123" not in loc_and_body
    assert ACCESS_TOKEN not in loc_and_body and SECRET not in loc_and_body
    assert oidc.calls["exchange"] == [("auth-code-123", verifier)]
    assert oidc.calls["userinfo"] == [ACCESS_TOKEN]

    session_token = client.cookies.get(auth.session_cookie_name())
    csrf_token = client.cookies.get(auth.csrf_cookie_name())
    assert session_token and csrf_token
    assert client.cookies.get(auth.state_cookie_name()) is None
    set_cookie = "\n".join(r.headers.get_list("set-cookie")).lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie
    assert "cache-control" in {k.lower() for k in r.headers.keys()}

    accounts = _rows(mod, "SELECT * FROM platform_account")
    assert len(accounts) == 1
    acc = accounts[0]
    assert acc["username"] == "new.user"
    assert acc["email"] == "new.user@example.com"
    assert acc["is_root"] == 0 and (acc["root_source"] or "") == ""
    assert acc["password_hash"] == ""
    profile = _rows(mod, "SELECT * FROM platform_profile WHERE slug=?",
                    (acc["profile_slug"],))
    tenant = _rows(mod, "SELECT * FROM platform_tenant WHERE slug=?",
                   ("u_" + acc["profile_slug"],))
    assert len(profile) == 1 and len(tenant) == 1

    ids = _rows(mod, "SELECT * FROM platform_identity")
    assert len(ids) == 1
    assert ids[0]["provider"] == PROVIDER and ids[0]["subject"] == "sub-1"
    assert ids[0]["account_id"] == acc["id"]
    assert ids[0]["email"] == "new.user@example.com"
    assert ids[0]["email_verified"] == 1

    sessions = _rows(mod, "SELECT * FROM platform_session")
    assert len(sessions) == 1
    assert sessions[0]["token_hash"] == auth.hash_token(session_token)
    assert sessions[0]["token_hash"] != session_token
    assert session_token not in json.dumps(sessions[0], ensure_ascii=False, default=str)
    assert _flow(mod, state)["used_at"] is not None

    events = _events(mod)
    kinds = [e["kind"] for e in events]
    assert "oidc_login_ok" in kinds
    login = [e for e in events if e["kind"] == "oidc_login_ok"][-1]
    assert login["account_id"] == acc["id"]
    assert login["provider"] == PROVIDER and login["subject"] == "sub-1"
    assert login["detail"] == "created"
    blob = json.dumps(events, ensure_ascii=False, default=str)
    for secret in ("auth-code-123", ACCESS_TOKEN, SECRET, session_token,
                   csrf_token, verifier):
        assert secret not in blob

    s = client.get("/ui/auth/session")
    assert s.status_code == 200
    payload = s.json()
    assert payload["authenticated"] is True
    assert payload["account"]["username"] == "new.user"
    assert payload["is_root"] is False and payload["role"] == "admin"

    # Повторный вход по тому же sub: аккаунт не дублируется, identity обновляется,
    # создаётся новая сессия, старая остаётся активной.
    old_session = session_token
    oidc.userinfo = {
        "sub": "sub-1", "email": "changed@example.com",
        "email_verified": True, "groups": ["anamnesis-users"],
    }
    state2 = _state_from(_start(client, "/ui/"))
    r = _callback(client, state2, code="auth-code-2")
    assert r.status_code == 303 and r.headers["location"] == "/ui/"
    new_session = client.cookies.get(auth.session_cookie_name())
    assert new_session and new_session != old_session
    assert _count(mod, "platform_account") == 1
    assert _count(mod, "platform_identity") == 1
    ids = _rows(mod, "SELECT * FROM platform_identity")
    assert ids[0]["email"] == "changed@example.com"
    acc2 = _account(mod, "new.user")
    assert acc2["email"] == "new.user@example.com"
    assert acc2["last_login_at"] is not None
    assert ids[0]["last_login_at"] is not None
    assert _count(mod, "platform_session") == 2
    con = mod._control_conn()
    try:
        assert auth.resolve_session(con, old_session) is not None
    finally:
        con.close()
    logins = [e for e in _events(mod) if e["kind"] == "oidc_login_ok"]
    assert [e["detail"] for e in logins] == ["created", "login"]
    s = client.get("/ui/auth/session").json()
    assert s["authenticated"] is True and s["account"]["username"] == "new.user"


# --- callback: ошибки и одноразовость state -----------------------------------

def test_oidc_callback_rejects_bad_state_and_reports_errors(oidc, client, mod):
    # state не совпадает с cookie.
    state = _state_from(_start(client))
    r = _callback(client, "different-state")
    assert _error_code(r) == "state_mismatch"
    assert _flow(mod, state)["used_at"] is None
    assert client.cookies.get(auth.state_cookie_name()) is None
    assert [e["detail"] for e in _events(mod) if e["kind"] == "oidc_fail"] == [
        "state_mismatch"]

    # IdP вернул error: flow погашен, вход не выполнен.
    state = _state_from(_start(client))
    r = _callback(client, state, code=None, error="access_denied")
    assert _error_code(r) == "idp_denied"
    assert _flow(mod, state)["used_at"] is not None
    assert oidc.calls["exchange"] == []
    assert client.cookies.get(auth.session_cookie_name()) is None

    # Нет code.
    state = _state_from(_start(client))
    r = _callback(client, state, code=None)
    assert _error_code(r) == "missing_code"
    assert _flow(mod, state)["used_at"] is not None

    # Ошибка на token_endpoint: code не утекает в редирект/аудит.
    oidc.exchange_error = auth_oidc.OidcError(
        "token_invalid", "код auth-code-secret-9 отклонён: " + SECRET)
    state = _state_from(_start(client))
    r = _callback(client, state, code="auth-code-secret-9")
    assert _error_code(r) == "token_invalid"
    assert "auth-code-secret-9" not in r.headers["location"]
    assert SECRET not in r.headers["location"] and SECRET not in r.text
    assert client.cookies.get(auth.session_cookie_name()) is None
    oidc.exchange_error = None

    # Ошибка userinfo.
    oidc.userinfo_error = auth_oidc.OidcError("userinfo_http", "ошибка userinfo")
    state = _state_from(_start(client))
    r = _callback(client, state)
    assert _error_code(r) == "userinfo_http"
    oidc.userinfo_error = None

    # Ошибка discovery на этапе callback.
    state = _state_from(_start(client))
    oidc.start_error = auth_oidc.OidcError("discovery_network", "сеть недоступна")
    r = _callback(client, state)
    assert _error_code(r) == "discovery_network"
    oidc.start_error = None

    events = _events(mod)
    fails = [e for e in events if e["kind"] == "oidc_fail"]
    assert "token_invalid" in [e["detail"] for e in fails]
    assert "userinfo_http" in [e["detail"] for e in fails]
    assert "discovery_network" in [e["detail"] for e in fails]
    blob = json.dumps(events, ensure_ascii=False, default=str)
    assert "auth-code-secret-9" not in blob
    assert ACCESS_TOKEN not in blob and SECRET not in blob
    assert _count(mod, "platform_account") == 0
    assert _count(mod, "platform_session") == 0
    # после ошибок сессии нет
    assert client.get("/ui/auth/session").json()["authenticated"] is False


def test_oidc_state_is_single_use_across_clients(oidc, mod):
    # Клиент A начинает вход; B и C предъявляют один и тот же state-cookie.
    a = TestClient(mod.app)
    try:
        state = _state_from(_start(a))
    finally:
        a.close()
    cookie = f"{auth.state_cookie_name()}={state}"

    b = TestClient(mod.app)
    try:
        rb = _callback(b, state, headers={"Cookie": cookie})
        assert rb.status_code == 303 and rb.headers["location"] == "/ui/"
        assert b.cookies.get(auth.session_cookie_name())
        assert b.cookies.get(auth.state_cookie_name()) is None
    finally:
        b.close()

    c = TestClient(mod.app)
    try:
        rc = _callback(c, state, headers={"Cookie": cookie})
        assert _error_code(rc) == "state_invalid"
        assert c.cookies.get(auth.session_cookie_name()) is None
    finally:
        c.close()
    assert _count(mod, "platform_account") == 1
    assert _count(mod, "platform_session") == 1
    fails = [e["detail"] for e in _events(mod) if e["kind"] == "oidc_fail"]
    assert fails == ["state_invalid"]


# --- привязка по email и автопровижининг --------------------------------------

def test_oidc_link_email_requires_verified_email(oidc, client, mod, monkeypatch):
    monkeypatch.setenv("ANAMNESIS_OIDC_AUTO_CREATE", "0")
    monkeypatch.setenv("ANAMNESIS_OIDC_LINK_EMAIL", "1")
    local = _make_account(mod, "alice", password=None, email="alice@example.com")
    assert local["has_password"] is False
    assert _count(mod, "platform_identity") == 0

    oidc.userinfo = {"sub": "sub-alice", "email": "alice@example.com",
                     "email_verified": True, "groups": []}
    client.cookies.clear()
    state = _state_from(_start(client))
    r = _callback(client, state)
    assert r.status_code == 303 and r.headers["location"] == "/ui/"
    ids = _rows(mod, "SELECT * FROM platform_identity")
    assert len(ids) == 1
    assert ids[0]["account_id"] == local["id"]
    assert ids[0]["provider"] == PROVIDER and ids[0]["subject"] == "sub-alice"
    assert ids[0]["email"] == "alice@example.com" and ids[0]["email_verified"] == 1
    assert _count(mod, "platform_account") == 1
    login = [e for e in _events(mod) if e["kind"] == "oidc_login_ok"][-1]
    assert login["detail"] == "linked" and login["account_id"] == local["id"]
    s = client.get("/ui/auth/session").json()
    assert s["authenticated"] is True and s["account"]["id"] == local["id"]

    # Неподтверждённый email не даёт связать identity; auto_create=0 → отказ.
    sessions_before = _count(mod, "platform_session")
    res = _attempt(client, oidc, {
        "sub": "sub-unverified", "email": "alice@example.com",
        "email_verified": False, "groups": []})
    assert _error_code(res) == "not_provisioned"
    assert _count(mod, "platform_identity") == 1
    assert _count(mod, "platform_account") == 1
    assert _count(mod, "platform_session") == sessions_before
    assert client.cookies.get(auth.session_cookie_name()) is None
    fails = [e for e in _events(mod) if e["kind"] == "oidc_fail"]
    assert fails[-1]["detail"] == "not_provisioned"
    assert fails[-1]["subject"] == "sub-unverified"


def test_oidc_provisioning_rules_and_existing_identity(oidc, client, mod, monkeypatch):
    # По умолчанию: auto_create=1, allowed_groups=anamnesis-users.
    res = _attempt(client, oidc, {
        "sub": "sub-nogroup", "email": "nogroup@example.com",
        "email_verified": True, "groups": ["other"]})
    assert _error_code(res) == "not_allowed"
    assert _count(mod, "platform_account") == 0
    assert client.cookies.get(auth.session_cookie_name()) is None

    # AND: при заданных доменах и группах нужны оба условия.
    monkeypatch.setenv("ANAMNESIS_OIDC_ALLOWED_DOMAINS", "example.com")
    denied = (
        {"sub": "and1", "email": "and1@example.com", "email_verified": True,
         "groups": ["other"]},
        {"sub": "and2", "email": "and2@other.example", "email_verified": True,
         "groups": ["anamnesis-users"]},
        {"sub": "and3", "email": "and3@example.com", "email_verified": False,
         "groups": ["anamnesis-users"]},
    )
    for info in denied:
        res = _attempt(client, oidc, info)
        assert _error_code(res) == "not_allowed", info["sub"]
        assert _count(mod, "platform_account") == 0
        assert _count(mod, "platform_session") == 0

    res = _attempt(client, oidc, {
        "sub": "and4", "email": "and4@example.com", "email_verified": True,
        "groups": ["anamnesis-users"]})
    assert res.status_code == 303 and res.headers["location"] == "/ui/"
    assert client.cookies.get(auth.session_cookie_name())
    acc = _account(mod, "and4")
    assert acc is not None and acc["is_root"] == 0 and acc["email"] == "and4@example.com"
    assert acc["display_name"] == "and4"
    assert _count(mod, "platform_account") == 1
    assert _count(mod, "platform_session") == 1

    # auto_create=0: неизвестный sub — not_provisioned, известный — вход.
    monkeypatch.setenv("ANAMNESIS_OIDC_AUTO_CREATE", "0")
    res = _attempt(client, oidc, {
        "sub": "sub-unknown", "email": "unknown@example.com",
        "email_verified": True, "groups": ["anamnesis-users"]})
    assert _error_code(res) == "not_provisioned"
    assert _count(mod, "platform_account") == 1

    res = _attempt(client, oidc, {
        "sub": "and4", "email": "and4@example.com", "email_verified": True,
        "groups": ["anamnesis-users"]})
    assert res.status_code == 303 and res.headers["location"] == "/ui/"
    assert client.get("/ui/auth/session").json()["account"]["username"] == "and4"
    assert _count(mod, "platform_account") == 1
    logins = [e for e in _events(mod) if e["kind"] == "oidc_login_ok"]
    assert [e["detail"] for e in logins] == ["created", "login"]


def test_oidc_disabled_account_and_profile(oidc, client, mod):
    acc = _make_account(mod, "carol", password=None, email="carol@example.com",
                        provider=PROVIDER, subject="sub-carol")
    assert _count(mod, "platform_identity") == 1
    info = {"sub": "sub-carol", "email": "carol@example.com",
            "email_verified": True, "groups": []}

    # Отключаем аккаунт через админ-API (legacy root в insecure-режиме).
    r = client.patch(f"/platform/accounts/{acc['id']}", json={"status": "disabled"})
    assert r.status_code == 200 and r.json()["account"]["status"] == "disabled"
    res = _attempt(client, oidc, info)
    assert _error_code(res) == "account_disabled"
    assert client.cookies.get(auth.session_cookie_name()) is None
    assert _count(mod, "platform_session") == 0
    assert _events(mod)[-1]["kind"] == "oidc_fail"
    assert _events(mod)[-1]["detail"] == "account_disabled"
    fails = [e for e in _events(mod) if e["kind"] == "oidc_fail"]
    assert "account_disabled" in [e["detail"] for e in fails]

    # Включаем аккаунт, отключаем профиль.
    r = client.patch(f"/platform/accounts/{acc['id']}", json={"status": "active"})
    assert r.status_code == 200
    r = client.patch(f"/platform/profiles/{acc['profile']}",
                     json={"status": "disabled"})
    assert r.status_code == 200, r.text
    res = _attempt(client, oidc, info)
    assert _error_code(res) == "profile_disabled"
    assert _count(mod, "platform_session") == 0
    fails = [e for e in _events(mod) if e["kind"] == "oidc_fail"]
    assert "profile_disabled" in [e["detail"] for e in fails]

    # Возвращаем профиль — вход снова работает, сессия привязана к аккаунту.
    r = client.patch(f"/platform/profiles/{acc['profile']}",
                     json={"status": "active"})
    assert r.status_code == 200
    res = _attempt(client, oidc, info)
    assert res.status_code == 303 and res.headers["location"] == "/ui/"
    s = client.get("/ui/auth/session").json()
    assert s["authenticated"] is True and s["account"]["id"] == acc["id"]
    assert _count(mod, "platform_session") == 1


# --- группы и root ------------------------------------------------------------

def test_oidc_group_sync_manual_membership_and_root(oidc, client, mod):
    # Локальный root не должен затрагиваться групповой синхронизацией.
    _make_account(mod, "rootlocal", password=None, is_root=True,
                  root_source="local", email="rootlocal@example.com",
                  provider=PROVIDER, subject="sub-rootlocal")
    alice = _make_account(mod, "alice", password=None, email="alice@example.com",
                          provider=PROVIDER, subject="sub-alice")

    for slug in ("acme", "beta", "gamma", "delta"):
        r = client.post("/platform/teams", json={"slug": slug, "name": slug.title()})
        assert r.status_code == 200, r.text
    r = client.post("/platform/teams/acme/members",
                    json={"profile": "alice", "role": "reader"})
    assert r.status_code == 200 and r.json()["source"] == "manual"

    rules = [
        {"provider": PROVIDER, "group_name": "acme-admins", "team_slug": "acme",
         "role": "admin"},
        {"provider": PROVIDER, "group_name": "beta-editors", "team_slug": "beta",
         "role": "editor"},
        {"provider": PROVIDER, "group_name": "beta-admins", "team_slug": "beta",
         "role": "admin"},
        {"provider": PROVIDER, "group_name": "gamma-root", "team_slug": "gamma",
         "role": "reader", "grant_root": True},
        {"provider": PROVIDER, "group_name": "disabled-editors",
         "team_slug": "delta", "role": "editor", "enabled": False},
    ]
    for rule in rules:
        r = client.post("/platform/group-map", json=rule)
        assert r.status_code == 200, (rule, r.text)
        assert r.json()["item"]["provider"] == PROVIDER

    # 1) Вход с набором групп: beta — высшая роль admin, gamma — reader + root.
    res = _attempt(client, oidc, {
        "sub": "sub-alice", "email": "alice@example.com",
        "email_verified": True,
        "groups": ["beta-editors", "beta-admins", "acme-admins", "gamma-root"]})
    assert res.status_code == 303 and res.headers["location"] == "/ui/", res.text
    member = {r["team_slug"]: r for r in _rows(
        mod, "SELECT team_slug, role, source FROM platform_member "
             "WHERE profile_slug='alice'")}
    assert member["acme"] == {"team_slug": "acme", "role": "reader",
                              "source": "manual"}
    assert member["beta"]["role"] == "admin" and member["beta"]["source"] == "oidc"
    assert member["gamma"]["role"] == "reader" and member["gamma"]["source"] == "oidc"
    acc = _account(mod, "alice")
    assert acc["is_root"] == 1 and acc["root_source"] == "oidc"
    s = client.get("/ui/auth/session").json()
    assert s["authenticated"] is True and s["is_root"] is True
    events = _events(mod)
    assert any(e["kind"] == "group_sync" and e["account_id"] == alice["id"]
               for e in events)
    grant = [e for e in events if e["kind"] == "root_grant"
             and e["account_id"] == alice["id"]]
    assert len(grant) == 1 and grant[0]["detail"] == "group_mapping"
    assert grant[0]["provider"] == PROVIDER
    root_sync = [e for e in events if e["kind"] == "oidc_login_ok"][-1]
    assert root_sync["detail"] == "login"
    # Ручное членство acme не перезаписано даже ролью admin из группы.
    assert member["acme"]["role"] == "reader"

    # 2) Вход без gamma-root/beta-admins: beta обновлена до editor (высшая из
    # оставшихся), gamma удалена, acme (manual) не тронута, root снят.
    res = _attempt(client, oidc, {
        "sub": "sub-alice", "email": "alice@example.com",
        "email_verified": True, "groups": ["beta-editors", "acme-admins"]})
    assert res.status_code == 303 and res.headers["location"] == "/ui/"
    member = {r["team_slug"]: r for r in _rows(
        mod, "SELECT team_slug, role, source FROM platform_member "
             "WHERE profile_slug='alice'")}
    assert member["acme"] == {"team_slug": "acme", "role": "reader",
                              "source": "manual"}
    assert member["beta"]["role"] == "editor" and member["beta"]["source"] == "oidc"
    assert "gamma" not in member
    acc = _account(mod, "alice")
    assert acc["is_root"] == 0 and (acc["root_source"] or "") == ""
    s = client.get("/ui/auth/session").json()
    assert s["is_root"] is False
    revoke = [e for e in _events(mod) if e["kind"] == "root_revoke"
              and e["account_id"] == alice["id"]]
    assert len(revoke) == 1 and revoke[0]["detail"] == "group_mapping"
    syncs = [e for e in _events(mod) if e["kind"] == "group_sync"]
    detail = json.loads(syncs[-1]["detail"])
    assert detail["updated"] == ["beta"] and detail["removed"] == ["gamma"]
    assert detail["manual_untouched"] == ["acme"]

    # 3) Только отключённое правило: beta-членство удалено, delta не добавлена,
    # acme (manual) осталась.
    res = _attempt(client, oidc, {
        "sub": "sub-alice", "email": "alice@example.com",
        "email_verified": True, "groups": ["disabled-editors"]})
    assert res.status_code == 303 and res.headers["location"] == "/ui/"
    member = {r["team_slug"]: r for r in _rows(
        mod, "SELECT team_slug, role, source FROM platform_member "
             "WHERE profile_slug='alice'")}
    assert set(member) == {"acme"}
    assert member["acme"]["source"] == "manual"
    assert _account(mod, "alice")["is_root"] == 0

    # 4) Локальный root не получает/не теряет root от групп (в т.ч. с
    # grant_root-группой и без неё).
    for groups in ([], ["gamma-root"]):
        res = _attempt(client, oidc, {
            "sub": "sub-rootlocal", "email": "rootlocal@example.com",
            "email_verified": True, "groups": groups})
        assert res.status_code == 303 and res.headers["location"] == "/ui/"
        root = _account(mod, "rootlocal")
        assert root["is_root"] == 1 and root["root_source"] == "local"
    assert not [e for e in _events(mod)
                if e["kind"] in ("root_grant", "root_revoke")
                and e["subject"] == "rootlocal"]
    assert app_has_root_grant_only_for_alice(mod, alice["id"])


def app_has_root_grant_only_for_alice(mod, alice_id: int) -> bool:
    grants = [e for e in _events(mod) if e["kind"] == "root_grant"]
    return {e["account_id"] for e in grants} == {alice_id}


# --- админ-API групповых правил ------------------------------------------------

def test_group_map_admin_api_crud_and_validation(client, mod):
    assert client.post("/platform/teams", json={
        "slug": "acme", "name": "Acme"}).status_code == 200
    r = client.post("/platform/group-map", json={
        "provider": PROVIDER, "group_name": "acme-admins",
        "team_slug": "acme", "role": "admin"})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["provider"] == PROVIDER and item["team_slug"] == "acme"
    assert item["role"] == "admin" and item["enabled"] is True
    assert item["grant_root"] is False
    map_id = item["id"]

    # дубликат
    assert client.post("/platform/group-map", json={
        "provider": PROVIDER, "group_name": "acme-admins",
        "team_slug": "acme", "role": "reader"}).status_code == 409
    # неизвестная команда
    assert client.post("/platform/group-map", json={
        "provider": PROVIDER, "group_name": "ghost",
        "team_slug": "ghost", "role": "reader"}).status_code == 404
    # недопустимая роль
    assert client.post("/platform/group-map", json={
        "provider": PROVIDER, "group_name": "bad-role",
        "team_slug": "acme", "role": "boss"}).status_code == 400
    # нужен team_slug или grant_root
    assert client.post("/platform/group-map", json={
        "provider": PROVIDER, "group_name": "nothing",
        "team_slug": "", "role": "reader"}).status_code == 400
    # недопустимый provider
    assert client.post("/platform/group-map", json={
        "provider": "Bad Provider", "group_name": "x",
        "team_slug": "acme", "role": "reader"}).status_code == 400

    # Правило только на root (team_slug пуст) допустимо.
    r = client.post("/platform/group-map", json={
        "provider": PROVIDER, "group_name": "roots", "team_slug": "",
        "grant_root": True})
    assert r.status_code == 200, r.text
    roots_id = r.json()["item"]["id"]
    assert r.json()["item"]["team_slug"] == "" and r.json()["item"]["grant_root"] is True

    # второе правило для проверки дубликата при PATCH
    r = client.post("/platform/group-map", json={
        "provider": PROVIDER, "group_name": "acme-editors",
        "team_slug": "acme", "role": "editor"})
    assert r.status_code == 200
    editors_id = r.json()["item"]["id"]

    # список и фильтр по provider
    items = client.get("/platform/group-map?provider=" + PROVIDER).json()["items"]
    assert {i["id"] for i in items} >= {map_id, roots_id, editors_id}
    assert client.get("/platform/group-map?provider=other").json()["items"] == []
    assert client.get("/platform/group-map?provider=Bad%20Provider").status_code == 400

    # PATCH: поля, пустой запрос, несуществующий id, дубликат.
    r = client.patch(f"/platform/group-map/{map_id}",
                     json={"role": "editor", "enabled": False})
    assert r.status_code == 200
    assert r.json()["item"]["role"] == "editor"
    assert r.json()["item"]["enabled"] is False
    assert client.patch(f"/platform/group-map/{map_id}", json={}).status_code == 400
    assert client.patch("/platform/group-map/99999",
                        json={"role": "editor"}).status_code == 404
    assert client.patch(f"/platform/group-map/{editors_id}",
                        json={"group_name": "acme-admins"}).status_code == 409
    assert client.patch(f"/platform/group-map/{map_id}",
                        json={"team_slug": "ghost"}).status_code == 404
    assert client.patch(f"/platform/group-map/{map_id}",
                        json={"role": "boss"}).status_code == 400
    assert client.patch(f"/platform/group-map/{editors_id}",
                        json={"team_slug": "", "grant_root": True}).status_code == 200

    # DELETE
    assert client.delete(f"/platform/group-map/{map_id}").status_code == 200
    assert client.delete(f"/platform/group-map/{map_id}").status_code == 404
    assert client.delete("/platform/group-map/99999").status_code == 404
    remaining = {i["id"] for i in client.get(
        "/platform/group-map?provider=" + PROVIDER).json()["items"]}
    assert map_id not in remaining and roots_id in remaining

    # Аудит и запрет для не-root платформенного токена.
    kinds = {e["kind"] for e in _events(mod)}
    assert {"group_map_create", "group_map_update", "group_map_delete"} <= kinds
    r = client.post("/platform/accounts", json={
        "username": "alice", "password": "CorrectHorseBattery9!"})
    assert r.status_code == 200
    token = client.post("/platform/tokens", json={
        "profile": "alice", "role": "admin", "name": "alice-admin"}).json()["token"]
    headers = {"Authorization": "Bearer " + token}
    assert client.get("/platform/group-map", headers=headers).status_code == 403
    assert client.get("/platform/auth/events", headers=headers).status_code == 403
    assert client.post("/platform/group-map", headers=headers, json={
        "provider": PROVIDER, "group_name": "x", "team_slug": "acme",
        "role": "reader"}).status_code == 403
