"""OIDC-клиент без сети: httpx.MockTransport для discovery, PKCE, токена и userinfo."""
import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from auth_oidc import (
    OidcConfig,
    OidcError,
    assert_secure_endpoint,
    build_authorization_url,
    canonical_issuer,
    discover,
    exchange_code,
    fetch_userinfo,
    new_pkce,
)

ISSUER = "https://idp.example/application/o/anamnesis"
AUTH_ENDPOINT = ISSUER + "/authorize/"
TOKEN_ENDPOINT = ISSUER + "/token/"
USERINFO_ENDPOINT = ISSUER + "/userinfo/"
CLIENT_SECRET = "UNIT-CLIENT-SECRET-0123456789"
ACCESS_TOKEN = "UNIT-ACCESS-TOKEN-0123456789"
AUTH_CODE = "UNIT-AUTH-CODE-0123456789"


def make_config(**overrides):
    values = {
        "issuer": ISSUER,
        "client_id": "unit-client",
        "client_secret": CLIENT_SECRET,
        "redirect_uri": "https://app.example/auth/callback",
        "timeout": 5.0,
    }
    values.update(overrides)
    return OidcConfig(**values)


def make_discovery(**overrides):
    values = {
        "issuer": ISSUER,
        "authorization_endpoint": AUTH_ENDPOINT,
        "token_endpoint": TOKEN_ENDPOINT,
        "userinfo_endpoint": USERINFO_ENDPOINT,
        "jwks_uri": ISSUER + "/jwks/",
    }
    values.update(overrides)
    return values


def run(awaitable):
    return asyncio.run(awaitable)


def transport(handler):
    return httpx.MockTransport(handler)


def forbidden_transport():
    async def handler(request):
        raise AssertionError("сетевой запрос не должен выполняться")

    return httpx.MockTransport(handler)


def assert_no_secrets(exc, *secrets):
    text = f"{exc} {exc!r} {getattr(exc, 'message', '')}"
    for secret in secrets:
        assert secret not in text


# --- Конфигурация и ошибки -------------------------------------------------

def test_oidc_error_exposes_code_and_message():
    exc = OidcError("unit_code", "человекочитаемое сообщение")
    assert isinstance(exc, Exception)
    assert exc.code == "unit_code"
    assert exc.message == "человекочитаемое сообщение"
    assert str(exc) == "человекочитаемое сообщение"


def test_config_normalizes_issuer_and_defaults():
    cfg = OidcConfig(issuer="  " + ISSUER + "/  ", client_id="unit-client",
                     client_secret=CLIENT_SECRET,
                     redirect_uri="https://app.example/auth/callback")
    assert cfg.issuer == ISSUER
    assert cfg.scopes == ("openid", "profile", "email")
    assert cfg.timeout == 10.0
    assert cfg.provider_name == "Authentik"
    assert cfg.client_secret == CLIENT_SECRET
    # Секрет не должен попадать даже в repr конфигурации.
    assert CLIENT_SECRET not in repr(cfg)
    assert "client_secret" not in repr(cfg)


def test_config_coerces_scopes_to_tuple():
    assert make_config(scopes=["openid", "email"]).scopes == ("openid", "email")
    assert make_config(scopes="openid email").scopes == ("openid", "email")


@pytest.mark.parametrize("overrides", [
    {"issuer": "not-a-url"},
    {"issuer": ""},
    {"timeout": 0},
    {"timeout": -1},
    {"timeout": "abc"},
    {"timeout": float("inf")},
    {"timeout": float("nan")},
    {"timeout": None},
])
def test_config_rejects_invalid_values(overrides):
    with pytest.raises(OidcError) as excinfo:
        make_config(**overrides)
    assert excinfo.value.code in ("issuer_invalid", "config_invalid")


# --- issuer и endpoint -----------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    (" " + ISSUER + "/ ", ISSUER),
    (ISSUER + "///", ISSUER),
    ("https://idp.example/", "https://idp.example"),
    ("http://localhost:9000/application/o/app/", "http://localhost:9000/application/o/app"),
    ("https://idp.example/a/b", "https://idp.example/a/b"),
])
def test_canonical_issuer_trims_and_strips_trailing_slash(value, expected):
    assert canonical_issuer(value) == expected


@pytest.mark.parametrize("value", [
    "", "   ", "idp.example", "/application/o/app", "//idp.example/app",
    "ftp://idp.example/app", "javascript:alert(1)",
    "https://idp.example/app?x=1", "https://idp.example/app?",
    "https://idp.example/app#fragment", "https://idp.example/app#",
    "https://user:pass@idp.example/app", "https://user@idp.example/app",
    "https://idp.example:bad/app", "https://idp.example/a b",
    None, 123,
])
def test_canonical_issuer_rejects_non_url(value):
    with pytest.raises(OidcError) as excinfo:
        canonical_issuer(value)
    assert excinfo.value.code == "issuer_invalid"


@pytest.mark.parametrize("url", [
    "https://idp.example/application/o/app/token/",
    "https://idp.example:8443/token?foo=bar",
    "http://localhost:9000/token",
    "http://127.0.0.1:9000/token",
    "http://[::1]:9000/token",
    "  https://idp.example/token  ",
])
def test_assert_secure_endpoint_accepts_https_and_loopback_http(url):
    assert assert_secure_endpoint(url) == url.strip()


@pytest.mark.parametrize("url", [
    "http://idp.example/token",
    "http://10.0.0.1/token",
    "http://localhost.evil.example/token",
    "http://127.0.0.1.evil.example/token",
    "https://user:pass@idp.example/token",
    "https://user@idp.example/token",
    "https://idp.example/token#fragment",
    "https://idp.example/token#",
    "ftp://idp.example/token",
    "javascript:alert(1)",
    "/relative/token",
    "//idp.example/token",
    "",
    "   ",
    "https://idp.example/tok en",
    "https://idp.example\\token",
    "https://idp.example:bad/token",
    None,
])
def test_assert_secure_endpoint_rejects_insecure_url(url):
    with pytest.raises(OidcError) as excinfo:
        assert_secure_endpoint(url)
    assert excinfo.value.code == "endpoint_insecure"


def test_assert_secure_endpoint_mentions_field_name():
    with pytest.raises(OidcError) as excinfo:
        assert_secure_endpoint("http://idp.example/token", what="token_endpoint")
    assert "token_endpoint" in str(excinfo.value)


# --- PKCE ------------------------------------------------------------------

def test_new_pkce_uses_s256_and_rfc_length_limits():
    verifier, challenge = new_pkce()
    assert 43 <= len(verifier) <= 128
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert set(verifier) <= allowed
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert challenge == expected
    assert len(challenge) == 43
    assert "=" not in challenge
    assert set(challenge) <= allowed
    assert new_pkce() != (verifier, challenge)


# --- discovery -------------------------------------------------------------

def test_discover_loads_document_and_canonicalizes_issuer():
    seen = []

    async def handler(request):
        seen.append(request)
        return httpx.Response(200, json=make_discovery(issuer=ISSUER + "/"))

    cfg = make_config(issuer=ISSUER + "/")
    doc = run(discover(cfg, transport=transport(handler)))
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert str(request.url) == ISSUER + "/.well-known/openid-configuration"
    assert "authorization" not in request.headers
    assert doc["issuer"] == ISSUER
    assert doc["authorization_endpoint"] == AUTH_ENDPOINT
    assert doc["token_endpoint"] == TOKEN_ENDPOINT
    assert doc["userinfo_endpoint"] == USERINFO_ENDPOINT
    assert doc["jwks_uri"] == ISSUER + "/jwks/"


def test_discover_allows_http_loopback_issuer():
    base = "http://localhost:9000/application/o/anamnesis"

    async def handler(request):
        assert str(request.url) == base + "/.well-known/openid-configuration"
        return httpx.Response(200, json={
            "issuer": base,
            "authorization_endpoint": base + "/authorize/",
            "token_endpoint": base + "/token/",
            "userinfo_endpoint": base + "/userinfo/",
        })

    doc = run(discover(make_config(issuer=base + "/"), transport=transport(handler)))
    assert doc["issuer"] == base
    assert doc["token_endpoint"] == base + "/token/"


def test_discover_rejects_plain_http_outside_loopback_without_request():
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, json=make_discovery())

    cfg = make_config(issuer="http://idp.example/application/o/anamnesis")
    with pytest.raises(OidcError) as excinfo:
        run(discover(cfg, transport=transport(handler)))
    assert excinfo.value.code == "endpoint_insecure"
    assert calls == []


@pytest.mark.parametrize("remote_issuer, code", [
    ("https://evil.example/application/o/anamnesis", "issuer_mismatch"),
    ("https://idp.example/application/o/other/", "issuer_mismatch"),
    (ISSUER + "/other", "issuer_mismatch"),
    ("", "discovery_invalid"),
    ("   ", "discovery_invalid"),
    ("not-a-url", "discovery_invalid"),
    (None, "discovery_invalid"),
    (42, "discovery_invalid"),
])
def test_discover_checks_issuer(remote_issuer, code):
    async def handler(request):
        return httpx.Response(200, json=make_discovery(issuer=remote_issuer))

    with pytest.raises(OidcError) as excinfo:
        run(discover(make_config(), transport=transport(handler)))
    assert excinfo.value.code == code


def test_discover_requires_issuer_field():
    payload = make_discovery()
    payload.pop("issuer")

    async def handler(request):
        return httpx.Response(200, json=payload)

    with pytest.raises(OidcError) as excinfo:
        run(discover(make_config(), transport=transport(handler)))
    assert excinfo.value.code == "discovery_invalid"


@pytest.mark.parametrize("key", [
    "authorization_endpoint", "token_endpoint", "userinfo_endpoint",
])
@pytest.mark.parametrize("bad_value", [None, "", "   "])
def test_discover_requires_all_endpoints(key, bad_value):
    payload = make_discovery()
    if bad_value is None:
        payload.pop(key)
    else:
        payload[key] = bad_value

    async def handler(request):
        return httpx.Response(200, json=payload)

    with pytest.raises(OidcError) as excinfo:
        run(discover(make_config(), transport=transport(handler)))
    assert excinfo.value.code == "discovery_invalid"


@pytest.mark.parametrize("key, bad_value", [
    ("authorization_endpoint", "http://idp.example/authorize/"),
    ("token_endpoint", "http://idp.example/token/"),
    ("userinfo_endpoint", "http://idp.example/userinfo/"),
    ("authorization_endpoint", "https://user:pass@idp.example/authorize/"),
    ("token_endpoint", "https://idp.example/token/#fragment"),
    ("userinfo_endpoint", "https://idp.example/userinfo/#"),
    ("authorization_endpoint", "//idp.example/authorize/"),
])
def test_discover_rejects_insecure_endpoints(key, bad_value):
    async def handler(request):
        return httpx.Response(200, json=make_discovery(**{key: bad_value}))

    with pytest.raises(OidcError) as excinfo:
        run(discover(make_config(), transport=transport(handler)))
    assert excinfo.value.code == "endpoint_insecure"


@pytest.mark.parametrize("kwargs", [
    {"text": "это не JSON"},
    {"text": ""},
    {"json": ["не", "объект"]},
    {"json": "строка"},
    {"json": 42},
])
def test_discover_rejects_bad_json(kwargs):
    async def handler(request):
        return httpx.Response(200, **kwargs)

    with pytest.raises(OidcError) as excinfo:
        run(discover(make_config(), transport=transport(handler)))
    assert excinfo.value.code == "discovery_json"


def test_discover_http_error_includes_status_but_hides_secrets():
    async def handler(request):
        return httpx.Response(503, json={
            "error": "temporarily_unavailable",
            "error_description": "echo " + CLIENT_SECRET,
            "access_token": ACCESS_TOKEN,
        })

    with pytest.raises(OidcError) as excinfo:
        run(discover(make_config(), transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "discovery_http"
    assert "HTTP 503" in str(exc)
    assert "temporarily_unavailable" in str(exc)
    assert_no_secrets(exc, CLIENT_SECRET, ACCESS_TOKEN)


def test_discover_http_error_plain_body_is_truncated_and_scrubbed():
    async def handler(request):
        return httpx.Response(500, text=("x" * 500) + " " + CLIENT_SECRET)

    with pytest.raises(OidcError) as excinfo:
        run(discover(make_config(), transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "discovery_http"
    assert "HTTP 500" in str(exc)
    assert_no_secrets(exc, CLIENT_SECRET)
    assert len(str(exc)) < 400


def test_discover_does_not_follow_redirect():
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(
            302, headers={"Location": "https://evil.example/collect?leak=" + CLIENT_SECRET}
        )

    with pytest.raises(OidcError) as excinfo:
        run(discover(make_config(), transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "discovery_http"
    assert len(calls) == 1
    assert_no_secrets(exc, CLIENT_SECRET)
    assert "evil.example" not in str(exc)


@pytest.mark.parametrize("error", [
    httpx.ConnectError("connect " + CLIENT_SECRET),
    httpx.ConnectTimeout("timeout " + CLIENT_SECRET),
    httpx.ReadTimeout("read timeout " + CLIENT_SECRET),
    httpx.HTTPError("generic " + CLIENT_SECRET),
])
def test_discover_wraps_network_errors(error):
    async def handler(request):
        raise error

    with pytest.raises(OidcError) as excinfo:
        run(discover(make_config(), transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "discovery_network"
    assert "idp.example" not in str(exc)
    assert_no_secrets(exc, CLIENT_SECRET)


# --- authorization URL -----------------------------------------------------

def test_build_authorization_url_encodes_all_parameters():
    cfg = make_config(scopes=("openid", "profile", "email", "groups"))
    state = "state с пробелом&x=1/+"
    _verifier, challenge = new_pkce()
    url = build_authorization_url(cfg, make_discovery(), state, challenge)
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "idp.example"
    assert parts.path == "/application/o/anamnesis/authorize/"
    assert parts.fragment == ""
    query = parse_qs(parts.query, keep_blank_values=True)
    assert query == {
        "response_type": ["code"],
        "client_id": ["unit-client"],
        "redirect_uri": [cfg.redirect_uri],
        "scope": ["openid profile email groups"],
        "state": [state],
        "code_challenge": [challenge],
        "code_challenge_method": ["S256"],
    }
    # Спецсимволы state закодированы, а не превратились в лишние параметры.
    assert "&x=1" not in parts.query
    assert "%26" in parts.query
    assert "%2B" in parts.query
    assert "%2F" in parts.query
    assert CLIENT_SECRET not in url


def test_build_authorization_url_preserves_existing_query():
    url = build_authorization_url(
        make_config(),
        make_discovery(authorization_endpoint=AUTH_ENDPOINT + "?tenant=default"),
        "st",
        "ch",
    )
    query = parse_qs(urlsplit(url).query)
    assert query["tenant"] == ["default"]
    assert query["state"] == ["st"]
    assert query["code_challenge_method"] == ["S256"]


@pytest.mark.parametrize("state, challenge", [
    ("", "ch"), ("   ", "ch"), (None, "ch"),
    ("st", ""), ("st", "   "), ("st", None),
])
def test_build_authorization_url_requires_state_and_challenge(state, challenge):
    with pytest.raises(OidcError) as excinfo:
        build_authorization_url(make_config(), make_discovery(), state, challenge)
    assert excinfo.value.code == "config_invalid"


def test_build_authorization_url_rejects_insecure_endpoint():
    with pytest.raises(OidcError) as excinfo:
        build_authorization_url(
            make_config(),
            make_discovery(authorization_endpoint="http://idp.example/authorize/"),
            "state",
            "challenge",
        )
    assert excinfo.value.code == "endpoint_insecure"


# --- обмен кода ------------------------------------------------------------

def test_exchange_code_posts_form_with_pkce_and_returns_token():
    seen = {}

    async def handler(request):
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["content_type"] = request.headers.get("content-type", "")
        seen["authorization"] = request.headers.get("authorization")
        seen["body"] = parse_qs(request.content.decode("utf-8"), keep_blank_values=True)
        return httpx.Response(200, json={
            "access_token": ACCESS_TOKEN,
            "token_type": "Bearer",
            "expires_in": 3600,
        })

    verifier, challenge = new_pkce()
    cfg = make_config()
    token = run(exchange_code(cfg, make_discovery(), AUTH_CODE, verifier,
                              transport=transport(handler)))
    assert token == ACCESS_TOKEN
    assert seen["method"] == "POST"
    assert seen["url"] == TOKEN_ENDPOINT
    assert seen["content_type"].startswith("application/x-www-form-urlencoded")
    # client_secret передаётся формой, а не Basic-заголовком.
    assert seen["authorization"] is None
    body = {key: values[0] for key, values in seen["body"].items()}
    assert set(body) == {
        "grant_type", "code", "redirect_uri", "client_id", "client_secret",
        "code_verifier",
    }
    assert body["grant_type"] == "authorization_code"
    assert body["code"] == AUTH_CODE
    assert body["redirect_uri"] == cfg.redirect_uri
    assert body["client_id"] == "unit-client"
    assert body["client_secret"] == CLIENT_SECRET
    assert body["code_verifier"] == verifier
    # Проверяем, что отправленный verifier действительно соответствует challenge.
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert challenge == expected


def test_exchange_http_error_never_leaks_code_verifier_or_secret():
    verifier, _challenge = new_pkce()

    async def handler(request):
        body = {
            "error": "invalid_grant",
            "error_description": (
                f"bad code={AUTH_CODE} verifier={verifier} secret={CLIENT_SECRET}"
            ),
            "echo": {"access_token": ACCESS_TOKEN},
        }
        return httpx.Response(400, text=json.dumps(body),
                              headers={"content-type": "application/json"})

    with pytest.raises(OidcError) as excinfo:
        run(exchange_code(make_config(), make_discovery(), AUTH_CODE, verifier,
                          transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "token_http"
    assert "HTTP 400" in str(exc)
    assert "invalid_grant" in str(exc)
    assert_no_secrets(exc, AUTH_CODE, verifier, CLIENT_SECRET, ACCESS_TOKEN)
    assert len(str(exc)) < 400


def test_exchange_http_error_plain_body_is_truncated_and_scrubbed():
    verifier, _challenge = new_pkce()

    async def handler(request):
        return httpx.Response(
            500,
            text="failure " + AUTH_CODE + " " + CLIENT_SECRET + " " + ("x" * 1000),
        )

    with pytest.raises(OidcError) as excinfo:
        run(exchange_code(make_config(), make_discovery(), AUTH_CODE, verifier,
                          transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "token_http"
    assert "HTTP 500" in str(exc)
    assert_no_secrets(exc, AUTH_CODE, verifier, CLIENT_SECRET)
    assert len(str(exc)) < 400


@pytest.mark.parametrize("kwargs, code", [
    ({"text": "не JSON"}, "token_json"),
    ({"text": ""}, "token_json"),
    ({"json": ["список"]}, "token_json"),
    ({"json": "строка"}, "token_json"),
    ({"json": {}}, "token_invalid"),
    ({"json": {"access_token": ""}}, "token_invalid"),
    ({"json": {"access_token": "   "}}, "token_invalid"),
    ({"json": {"access_token": None}}, "token_invalid"),
    ({"json": {"access_token": 123}}, "token_invalid"),
])
def test_exchange_rejects_bad_token_response(kwargs, code):
    async def handler(request):
        return httpx.Response(200, **kwargs)

    with pytest.raises(OidcError) as excinfo:
        run(exchange_code(make_config(), make_discovery(), AUTH_CODE, "verifier",
                          transport=transport(handler)))
    assert excinfo.value.code == code


@pytest.mark.parametrize("error", [
    httpx.ConnectError("connect " + CLIENT_SECRET),
    httpx.ConnectTimeout("timeout " + CLIENT_SECRET),
    httpx.HTTPError("generic " + CLIENT_SECRET),
])
def test_exchange_wraps_network_errors_without_secrets(error):
    verifier, _challenge = new_pkce()

    async def handler(request):
        raise error

    with pytest.raises(OidcError) as excinfo:
        run(exchange_code(make_config(), make_discovery(), AUTH_CODE, verifier,
                          transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "token_network"
    assert "idp.example" not in str(exc)
    assert_no_secrets(exc, CLIENT_SECRET, AUTH_CODE, verifier)


def test_exchange_does_not_follow_redirect():
    calls = []
    verifier, _challenge = new_pkce()

    async def handler(request):
        calls.append(request)
        return httpx.Response(
            307,
            headers={"Location": "https://evil.example/token?code=" + AUTH_CODE},
        )

    with pytest.raises(OidcError) as excinfo:
        run(exchange_code(make_config(), make_discovery(), AUTH_CODE, verifier,
                          transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "token_http"
    assert len(calls) == 1
    assert_no_secrets(exc, AUTH_CODE, verifier, CLIENT_SECRET)
    assert "evil.example" not in str(exc)


def test_exchange_rejects_insecure_endpoint_before_request():
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"access_token": ACCESS_TOKEN})

    with pytest.raises(OidcError) as excinfo:
        run(exchange_code(
            make_config(),
            make_discovery(token_endpoint="http://idp.example/token/"),
            AUTH_CODE,
            "verifier",
            transport=transport(handler),
        ))
    assert excinfo.value.code == "endpoint_insecure"
    assert calls == []


@pytest.mark.parametrize("code, verifier", [
    ("", "verifier"), (None, "verifier"), (123, "verifier"),
    (AUTH_CODE, ""), (AUTH_CODE, None), (AUTH_CODE, 123),
])
def test_exchange_requires_code_and_verifier(code, verifier):
    with pytest.raises(OidcError) as excinfo:
        run(exchange_code(make_config(), make_discovery(), code, verifier,
                          transport=forbidden_transport()))
    assert excinfo.value.code == "token_invalid_request"


# --- userinfo --------------------------------------------------------------

def test_fetch_userinfo_normalizes_profile_and_sends_bearer():
    seen = {}

    async def handler(request):
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={
            "sub": "user-123",
            "email": "user@example.com",
            "email_verified": True,
            "groups": ["staff", "admins"],
            "iss": ISSUER + "/",
            "name": "лишнее поле",
        })

    result = run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                                transport=transport(handler)))
    assert result == {
        "sub": "user-123",
        "email": "user@example.com",
        "email_verified": True,
        "groups": ("staff", "admins"),
    }
    assert seen["method"] == "GET"
    assert seen["url"] == USERINFO_ENDPOINT
    assert seen["authorization"] == "Bearer " + ACCESS_TOKEN


@pytest.mark.parametrize("payload, expected", [
    ({"sub": "u"},
     {"sub": "u", "email": "", "email_verified": False, "groups": ()}),
    ({"sub": "u", "email": 42, "email_verified": "true", "groups": []},
     {"sub": "u", "email": "", "email_verified": True, "groups": ()}),
    ({"sub": "u", "email": "a@b.c", "email_verified": "false"},
     {"sub": "u", "email": "a@b.c", "email_verified": False, "groups": ()}),
    ({"sub": "u", "email_verified": "TRUE"},
     {"sub": "u", "email": "", "email_verified": True, "groups": ()}),
    ({"sub": "u", "email_verified": "yes"},
     {"sub": "u", "email": "", "email_verified": False, "groups": ()}),
    ({"sub": "u", "email_verified": 1},
     {"sub": "u", "email": "", "email_verified": False, "groups": ()}),
    ({"sub": "u", "groups": ["one", "два"]},
     {"sub": "u", "email": "", "email_verified": False, "groups": ("one", "два")}),
])
def test_fetch_userinfo_normalizes_claim_types(payload, expected):
    async def handler(request):
        return httpx.Response(200, json=payload)

    result = run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                                transport=transport(handler)))
    assert result == expected


def test_fetch_userinfo_accepts_255_char_sub():
    sub = "s" * 255

    async def handler(request):
        return httpx.Response(200, json={"sub": sub})

    result = run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                                transport=transport(handler)))
    assert result["sub"] == sub


@pytest.mark.parametrize("payload", [
    {},
    {"email": "a@b.c"},
    {"sub": ""},
    {"sub": "   "},
    {"sub": None},
    {"sub": 123},
    {"sub": ["u"]},
    {"sub": "x" * 256},
])
def test_fetch_userinfo_requires_valid_sub(payload):
    async def handler(request):
        return httpx.Response(200, json=payload)

    with pytest.raises(OidcError) as excinfo:
        run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                           transport=transport(handler)))
    assert excinfo.value.code == "userinfo_invalid"


@pytest.mark.parametrize("groups", [
    "staff", "staff admins", ["a", 1], [None], {"a": 1}, None, 42,
])
def test_fetch_userinfo_rejects_malformed_groups(groups):
    async def handler(request):
        return httpx.Response(200, json={"sub": "u", "groups": groups})

    with pytest.raises(OidcError) as excinfo:
        run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                           transport=transport(handler)))
    assert excinfo.value.code == "userinfo_invalid"


@pytest.mark.parametrize("iss", [
    "https://evil.example/application/o/anamnesis",
    "https://idp.example/application/o/other",
    "https://idp.example/application/o/anamnesis/extra",
    "not-a-url",
    "",
    "   ",
    None,
    42,
])
def test_fetch_userinfo_rejects_foreign_iss(iss):
    async def handler(request):
        return httpx.Response(200, json={"sub": "u", "iss": iss})

    with pytest.raises(OidcError) as excinfo:
        run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                           transport=transport(handler)))
    assert excinfo.value.code == "issuer_mismatch"


def test_fetch_userinfo_http_error_does_not_leak_access_token():
    async def handler(request):
        return httpx.Response(401, json={
            "error": "invalid_token",
            "error_description": (
                "rejected " + ACCESS_TOKEN + " secret " + CLIENT_SECRET
            ),
            "access_token": ACCESS_TOKEN,
        })

    with pytest.raises(OidcError) as excinfo:
        run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                           transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "userinfo_http"
    assert "HTTP 401" in str(exc)
    assert "invalid_token" in str(exc)
    assert_no_secrets(exc, ACCESS_TOKEN, CLIENT_SECRET)


@pytest.mark.parametrize("kwargs", [
    {"text": "не JSON"},
    {"text": ""},
    {"json": ["список"]},
    {"json": "строка"},
])
def test_fetch_userinfo_rejects_bad_json(kwargs):
    async def handler(request):
        return httpx.Response(200, **kwargs)

    with pytest.raises(OidcError) as excinfo:
        run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                           transport=transport(handler)))
    assert excinfo.value.code == "userinfo_json"


@pytest.mark.parametrize("error", [
    httpx.ConnectError("connect " + ACCESS_TOKEN),
    httpx.ConnectTimeout("timeout " + ACCESS_TOKEN),
    httpx.ReadTimeout("read timeout " + ACCESS_TOKEN),
    httpx.HTTPError("generic " + ACCESS_TOKEN),
])
def test_fetch_userinfo_wraps_network_errors(error):
    async def handler(request):
        raise error

    with pytest.raises(OidcError) as excinfo:
        run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                           transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "userinfo_network"
    assert "idp.example" not in str(exc)
    assert_no_secrets(exc, ACCESS_TOKEN, CLIENT_SECRET)


def test_fetch_userinfo_does_not_follow_redirect():
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(
            302,
            headers={
                "Location": "https://evil.example/profile?access_token=" + ACCESS_TOKEN
            },
        )

    with pytest.raises(OidcError) as excinfo:
        run(fetch_userinfo(make_config(), make_discovery(), ACCESS_TOKEN,
                           transport=transport(handler)))
    exc = excinfo.value
    assert exc.code == "userinfo_http"
    assert len(calls) == 1
    assert_no_secrets(exc, ACCESS_TOKEN)
    assert "evil.example" not in str(exc)


def test_fetch_userinfo_rejects_insecure_endpoint_before_request():
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"sub": "u"})

    with pytest.raises(OidcError) as excinfo:
        run(fetch_userinfo(
            make_config(),
            make_discovery(
                userinfo_endpoint="https://user:pass@idp.example/userinfo/"
            ),
            ACCESS_TOKEN,
            transport=transport(handler),
        ))
    assert excinfo.value.code == "endpoint_insecure"
    assert calls == []


@pytest.mark.parametrize("token", ["", "   ", None, 123])
def test_fetch_userinfo_requires_access_token(token):
    with pytest.raises(OidcError) as excinfo:
        run(fetch_userinfo(make_config(), make_discovery(), token,
                           transport=forbidden_transport()))
    assert excinfo.value.code == "userinfo_invalid_request"
