#!/usr/bin/env python3
"""OIDC-клиент Anamnesis: discovery, PKCE, обмен кода и userinfo.

Модуль намеренно не зависит от anamnesis/auth и от Authlib/JWT: только
stdlib и httpx. Он ничего не хранит и не выдаёт сессии — лишь выполняет
сетевые шаги Authorization Code + PKCE и возвращает проверенные данные.
Редиректы не выполняются, а тексты ошибок не содержат URL запроса и
секретов (client_secret, code, code_verifier, access_token).

Коды OidcError.code:
  issuer_invalid, endpoint_insecure, config_invalid;
  discovery_network, discovery_http, discovery_json, discovery_invalid,
  issuer_mismatch;
  token_invalid_request, token_network, token_http, token_json, token_invalid;
  userinfo_invalid_request, userinfo_network, userinfo_http, userinfo_json,
  userinfo_invalid, issuer_mismatch.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

__all__ = [
    "OidcConfig",
    "OidcError",
    "new_pkce",
    "canonical_issuer",
    "assert_secure_endpoint",
    "discover",
    "build_authorization_url",
    "exchange_code",
    "fetch_userinfo",
]

# http без TLS допустим только на петле интерфейса — для локальной разработки.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class OidcError(Exception):
    """Ошибка OIDC-потока: машинный код и безопасное человекочитаемое описание."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


@dataclass
class OidcConfig:
    """Настройки OIDC-клиента; issuer всегда хранится без завершающего '/'."""

    issuer: str
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    scopes: tuple[str, ...] = ("openid", "profile", "email")
    timeout: float = 10.0
    provider_name: str = "Authentik"

    def __post_init__(self) -> None:
        # issuer валидируется сразу: дальше он участвует в сравнении с
        # discovery-документом и в построении well-known URL.
        self.issuer = canonical_issuer(self.issuer)
        self.client_id = str(self.client_id or "").strip()
        self.client_secret = str(self.client_secret or "")
        self.redirect_uri = str(self.redirect_uri or "").strip()
        if isinstance(self.scopes, str):
            scopes = tuple(self.scopes.split())
        else:
            scopes = tuple(
                str(item).strip() for item in (self.scopes or ())
                if str(item).strip()
            )
        self.scopes = scopes
        try:
            timeout = float(self.timeout)
        except (TypeError, ValueError):
            raise OidcError("config_invalid", "timeout OIDC должен быть числом") from None
        if not (timeout > 0) or timeout == float("inf"):
            raise OidcError("config_invalid", "timeout OIDC должен быть положительным числом")
        self.timeout = timeout
        self.provider_name = str(self.provider_name or "Authentik")


def _has_bad_chars(value: str) -> bool:
    """Пробелы, управляющие символы и обратный слэш в URL недопустимы."""
    return any(ch.isspace() or ord(ch) < 0x20 for ch in value) or "\\" in value


def canonical_issuer(value: str) -> str:
    """Канонизировать issuer: trim, без завершающего '/', с проверкой URL.

    Issuer по OIDC — абсолютный http(s) URL без query, fragment и userinfo;
    путь (например, /application/o/anamnesis) допустим и сохраняется.
    """
    if not isinstance(value, str):
        raise OidcError("issuer_invalid", "issuer должен быть строкой с URL")
    raw = value.strip()
    if not raw:
        raise OidcError("issuer_invalid", "issuer не задан")
    if _has_bad_chars(raw):
        raise OidcError("issuer_invalid", "issuer содержит недопустимые символы")
    canonical = raw.rstrip("/")
    if not canonical:
        raise OidcError("issuer_invalid", "issuer не задан")
    try:
        parts = urlsplit(canonical)
        _ = parts.port  # доступ к port проверяет корректность порта
    except ValueError:
        raise OidcError("issuer_invalid", "issuer не является корректным URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise OidcError("issuer_invalid", "issuer должен быть абсолютным http(s) URL")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise OidcError("issuer_invalid", "issuer не должен содержать учётные данные")
    if parts.query or parts.fragment or "?" in canonical or "#" in canonical:
        raise OidcError("issuer_invalid", "issuer не должен содержать query или fragment")
    return canonical


def assert_secure_endpoint(url: str, what: str = "endpoint") -> str:
    """Проверить URL endpoint: только https, http — лишь для loopback.

    Дополнительно запрещены userinfo (user:pass@), fragment и обратный слэш.
    Возвращает URL без обрамляющих пробелов; query допустим и сохраняется.
    """
    label = what.strip() if isinstance(what, str) and what.strip() else "endpoint"
    if not isinstance(url, str):
        raise OidcError("endpoint_insecure", f"{label}: URL должен быть строкой")
    value = url.strip()
    if not value:
        raise OidcError("endpoint_insecure", f"{label}: URL не задан")
    if _has_bad_chars(value):
        raise OidcError("endpoint_insecure", f"{label}: URL содержит недопустимые символы")
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        raise OidcError("endpoint_insecure", f"{label}: некорректный URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise OidcError("endpoint_insecure", f"{label}: нужен абсолютный http(s) URL")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise OidcError("endpoint_insecure", f"{label}: URL не должен содержать учётные данные")
    if parts.fragment or "#" in value:
        raise OidcError("endpoint_insecure", f"{label}: URL не должен содержать fragment")
    if parts.scheme == "http" and parts.hostname.lower() not in _LOOPBACK_HOSTS:
        raise OidcError(
            "endpoint_insecure",
            f"{label}: http допустим только для loopback (localhost, 127.0.0.1, ::1)",
        )
    return value


def new_pkce() -> tuple[str, str]:
    """Сгенерировать PKCE verifier (43–128 символов) и S256 challenge."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _scrub_secrets(text: str, secrets_to_hide: tuple[str, ...]) -> str:
    """Заменить известные секретные значения в тексте на '***'."""
    result = text
    ordered = sorted(
        (item for item in secrets_to_hide if isinstance(item, str) and item),
        key=len,
        reverse=True,
    )
    for secret in ordered:
        result = result.replace(secret, "***")
    return result


def _safe_http_detail(resp: httpx.Response,
                      secrets_to_hide: tuple[str, ...] = ()) -> str:
    """Краткое безопасное описание тела HTTP-ошибки без URL и секретов.

    Из JSON-объекта берутся только диагностические поля error/description;
    произвольные поля не эхоятся, чтобы не утащить в лог чужие токены.
    """
    text = ""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        parts = []
        for key in ("error", "error_description", "detail", "message"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        text = ": ".join(parts)
    elif body is None:
        # Не JSON: это может быть короткое текстовое сообщение шлюза.
        try:
            raw = resp.text or ""
        except Exception:
            raw = ""
        text = raw[:4096]
    # JSON-не-объект (массив/строка) не содержит полезной диагностики.
    cleaned = " ".join(_scrub_secrets(text, secrets_to_hide).split())
    return cleaned[:200]


def _json_object(resp: httpx.Response, prefix: str) -> dict:
    """Разобрать JSON-объект ответа; иначе OidcError с кодом <prefix>_json."""
    try:
        payload = resp.json()
    except ValueError:
        raise OidcError(prefix + "_json", "провайдер OIDC вернул не JSON") from None
    if not isinstance(payload, dict):
        raise OidcError(prefix + "_json", "ответ провайдера OIDC должен быть JSON-объектом")
    return payload


async def _request(
    method: str,
    url: str,
    *,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None,
    prefix: str,
    headers: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    secrets_to_hide: tuple[str, ...] = (),
) -> httpx.Response:
    """Выполнить один HTTP-запрос OIDC без редиректов и проверить статус 2xx."""
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        ) as client:
            if method == "GET":
                resp = await client.get(url, headers=headers)
            else:
                resp = await client.post(url, headers=headers, data=data)
    except httpx.TimeoutException:
        raise OidcError(prefix + "_network", "таймаут запроса к провайдеру OIDC") from None
    except httpx.HTTPError as exc:
        # URL из исключения не печатаем: в нём могут быть параметры запроса.
        raise OidcError(
            prefix + "_network",
            f"провайдер OIDC недоступен ({type(exc).__name__})",
        ) from None
    except httpx.InvalidURL:
        raise OidcError(prefix + "_network", "некорректный URL провайдера OIDC") from None
    if not 200 <= resp.status_code < 300:
        detail = _safe_http_detail(resp, secrets_to_hide)
        raise OidcError(
            prefix + "_http",
            f"провайдер OIDC вернул HTTP {resp.status_code}"
            + (f": {detail}" if detail else ""),
        )
    return resp


async def discover(
    config: OidcConfig,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """Загрузить discovery-документ, проверить issuer и обязательные endpoint.

    Возвращает копию документа с канонизированным issuer и проверенными
    authorization_endpoint, token_endpoint, userinfo_endpoint.
    """
    issuer = canonical_issuer(config.issuer)
    # Issuer — тоже endpoint: по нему шёл бы plaintext-запрос discovery.
    base = assert_secure_endpoint(issuer, "issuer")
    url = base + "/.well-known/openid-configuration"
    resp = await _request(
        "GET",
        url,
        timeout=config.timeout,
        transport=transport,
        prefix="discovery",
        headers={"Accept": "application/json"},
        secrets_to_hide=(config.client_secret,),
    )
    payload = _json_object(resp, "discovery")
    remote_raw = payload.get("issuer")
    if not isinstance(remote_raw, str) or not remote_raw.strip():
        raise OidcError("discovery_invalid", "в документе discovery нет issuer")
    try:
        remote_issuer = canonical_issuer(remote_raw)
    except OidcError:
        raise OidcError(
            "discovery_invalid", "issuer в документе discovery некорректен"
        ) from None
    if remote_issuer != issuer:
        raise OidcError(
            "issuer_mismatch",
            "issuer в документе discovery не совпадает с настроенным issuer",
        )
    result = dict(payload)
    result["issuer"] = issuer
    for key in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            raise OidcError("discovery_invalid", f"в документе discovery нет {key}")
        result[key] = assert_secure_endpoint(value, key)
    return result


def build_authorization_url(
    config: OidcConfig,
    discovery: dict,
    state: str,
    code_challenge: str,
) -> str:
    """Собрать URL authorization_endpoint для Authorization Code + PKCE S256."""
    endpoint_raw = (
        discovery.get("authorization_endpoint") if isinstance(discovery, dict) else None
    )
    endpoint = assert_secure_endpoint(endpoint_raw, "authorization_endpoint")
    if not isinstance(state, str) or not state.strip():
        raise OidcError("config_invalid", "state должен быть непустой строкой")
    if not isinstance(code_challenge, str) or not code_challenge.strip():
        raise OidcError("config_invalid", "code_challenge должен быть непустой строкой")
    parts = urlsplit(endpoint)
    params = parse_qsl(parts.query, keep_blank_values=True)
    params.extend([
        ("response_type", "code"),
        ("client_id", config.client_id),
        ("redirect_uri", config.redirect_uri),
        ("scope", " ".join(config.scopes)),
        ("state", state),
        ("code_challenge", code_challenge),
        ("code_challenge_method", "S256"),
    ])
    return urlunsplit((
        parts.scheme,
        parts.netloc,
        parts.path,
        urlencode(params),
        "",
    ))


async def exchange_code(
    config: OidcConfig,
    discovery: dict,
    code: str,
    code_verifier: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Обменять authorization code на access_token (PKCE + client_secret)."""
    if not isinstance(code, str) or not code:
        raise OidcError("token_invalid_request", "не задан authorization code")
    if not isinstance(code_verifier, str) or not code_verifier:
        raise OidcError("token_invalid_request", "не задан code_verifier")
    endpoint_raw = discovery.get("token_endpoint") if isinstance(discovery, dict) else None
    endpoint = assert_secure_endpoint(endpoint_raw, "token_endpoint")
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": config.redirect_uri,
        "client_id": config.client_id,
        "client_secret": config.client_secret,
        "code_verifier": code_verifier,
    }
    resp = await _request(
        "POST",
        endpoint,
        timeout=config.timeout,
        transport=transport,
        prefix="token",
        headers={"Accept": "application/json"},
        data=form,
        secrets_to_hide=(config.client_secret, code, code_verifier),
    )
    payload = _json_object(resp, "token")
    token = payload.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise OidcError(
            "token_invalid", "в ответе token_endpoint нет непустого access_token"
        )
    return token


async def fetch_userinfo(
    config: OidcConfig,
    discovery: dict,
    access_token: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """Получить userinfo с Bearer-токеном и нормализовать профиль.

    Результат: {"sub": str, "email": str, "email_verified": bool,
    "groups": tuple[str, ...]}. Поля iss, name и прочие не пробрасываются.
    """
    if not isinstance(access_token, str) or not access_token.strip():
        raise OidcError("userinfo_invalid_request", "не задан access_token")
    endpoint_raw = (
        discovery.get("userinfo_endpoint") if isinstance(discovery, dict) else None
    )
    endpoint = assert_secure_endpoint(endpoint_raw, "userinfo_endpoint")
    headers = {
        "Authorization": "Bearer " + access_token,
        "Accept": "application/json",
    }
    resp = await _request(
        "GET",
        endpoint,
        timeout=config.timeout,
        transport=transport,
        prefix="userinfo",
        headers=headers,
        secrets_to_hide=(access_token, config.client_secret),
    )
    payload = _json_object(resp, "userinfo")
    if "iss" in payload:
        remote_iss = payload.get("iss")
        expected = canonical_issuer(config.issuer)
        matched = False
        if isinstance(remote_iss, str) and remote_iss.strip():
            try:
                matched = canonical_issuer(remote_iss) == expected
            except OidcError:
                matched = False
        if not matched:
            raise OidcError(
                "issuer_mismatch",
                "iss в ответе userinfo не совпадает с настроенным issuer",
            )
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip() or len(sub) > 255:
        raise OidcError("userinfo_invalid", "в ответе userinfo нет корректного sub")
    email_value = payload.get("email")
    email = email_value if isinstance(email_value, str) else ""
    verified_value = payload.get("email_verified", False)
    if isinstance(verified_value, bool):
        email_verified = verified_value
    elif isinstance(verified_value, str):
        # Authentik и часть IdP присылают булево строкой.
        email_verified = verified_value.strip().lower() == "true"
    else:
        email_verified = False
    if "groups" in payload:
        raw_groups = payload.get("groups")
        if not isinstance(raw_groups, list) or any(
            not isinstance(item, str) for item in raw_groups
        ):
            raise OidcError(
                "userinfo_invalid",
                "claim groups в ответе userinfo должен быть списком строк",
            )
        groups = tuple(raw_groups)
    else:
        groups = ()
    return {
        "sub": sub,
        "email": email,
        "email_verified": email_verified,
        "groups": groups,
    }
