#!/usr/bin/env python3
"""Аутентификация этапа 3: локальные аккаунты, сессии, CSRF, OIDC и аудит.

Модуль не импортирует ``anamnesis``: все функции получают соединение с
default-хранилищем (SQLite или PgConnection).  Так его можно использовать из
HTTP-обработчиков, CLI и тестов без циклических зависимостей.

Безопасность:
* пароли — только Argon2id (argon2-cffi), в БД хранится PHC-строка;
* токен сессии — случайные 256 бит, в БД только SHA-256; cookie HttpOnly;
* CSRF — отдельный токен, в БД его SHA-256; сверяется заголовок и cookie;
* IP-адрес в аудите — только SHA-256, сырой адрес не пишется;
* секреты (пароли, токены, коды OIDC) не попадают в аудит и тексты ошибок.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import string
import threading
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit

import auth_oidc
from auth_oidc import OidcConfig, OidcError

LOG = logging.getLogger("anamnesis.auth")

__all__ = [
    "AuthError", "OidcLoginError", "OidcSettings",
    "ui_enabled", "cookie_secure", "session_cookie_name",
    "csrf_cookie_name", "state_cookie_name", "session_ttl_seconds",
    "session_idle_seconds", "oidc_flow_ttl_seconds",
    "argon2_available", "validate_ui_config", "oidc_env_present",
    "oidc_settings", "OidcConfig",
    "utcnow", "iso", "parse_ts", "new_token", "new_csrf_token", "hash_token",
    "hash_ip", "validate_password", "hash_password", "verify_password",
    "dummy_verify", "generate_password",
    "normalize_username", "normalize_email", "normalize_display_name",
    "get_account", "get_account_by_username", "account_dict",
    "list_accounts", "create_account", "update_account", "delete_account",
    "unique_username", "choose_profile_slug", "authenticate_password",
    "identity_dict", "identities_for_account", "find_identity",
    "link_identity", "unlink_identity",
    "create_session", "resolve_session", "rotate_session",
    "revoke_session", "revoke_all_sessions", "list_sessions",
    "session_dict", "verify_csrf",
    "audit_event", "recent_failure_count", "login_locked", "list_events",
    "safe_next_path", "create_flow", "consume_flow", "purge_flows",
    "group_map_dict", "get_group_map", "list_group_maps", "create_group_map",
    "update_group_map", "delete_group_map", "sync_groups",
    "resolve_or_provision_oidc", "allowed_to_provision",
    "PASSWORD_MIN", "PASSWORD_MAX",
]

_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,47}$")
_PROFILE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,29}$")
_TEAM_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,29}$")
_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
_EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
_MAX_EMAIL = 254
_MAX_USERNAME = 48
_MAX_DISPLAY = 128
_UNSET = object()


class AuthError(ValueError):
    """Ошибка валидации/конфигурации аутентификации (без секретов)."""


class OidcLoginError(Exception):
    """Отказ входа через OIDC; ``code`` — короткий безопасный код для UI/аудита."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --- окружение и настройки ----------------------------------------------------

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        raise AuthError(f"{name}: ожидается целое число, получено {raw[:32]!r}")


def ui_enabled() -> bool:
    return _env("ANAMNESIS_UI", "0") == "1"


def cookie_secure() -> bool:
    """Secure-флаг cookie. По умолчанию 1; 0 — только для локального http."""
    return _env("ANAMNESIS_AUTH_COOKIE_SECURE", "1") != "0"


def session_cookie_name() -> str:
    return "__Host-anamnesis_session" if cookie_secure() else "anamnesis_session"


def csrf_cookie_name() -> str:
    return "__Host-anamnesis_csrf" if cookie_secure() else "anamnesis_csrf"


def state_cookie_name() -> str:
    return "__Host-anamnesis_oidc" if cookie_secure() else "anamnesis_oidc"


def session_ttl_seconds() -> int:
    return _env_int("ANAMNESIS_AUTH_SESSION_TTL", 43200, 1)


def session_idle_seconds() -> int:
    return _env_int("ANAMNESIS_AUTH_SESSION_IDLE", 7200, 1)


def oidc_flow_ttl_seconds() -> int:
    return _env_int("ANAMNESIS_OIDC_FLOW_TTL", 600, 1)


def max_login_failures() -> int:
    return _env_int("ANAMNESIS_AUTH_MAX_FAILS", 10, 1)


def login_failure_window_seconds() -> int:
    return _env_int("ANAMNESIS_AUTH_FAIL_WINDOW", 900, 1)


def _arg(value: str, default: int, minimum: int) -> int:
    raw = _env(value)
    return max(minimum, int(raw)) if raw else default


def argon2_available() -> bool:
    try:
        import argon2  # noqa: F401
    except Exception:
        return False
    return True


def _password_hasher():
    try:
        from argon2 import PasswordHasher
        from argon2.low_level import Type
    except Exception as exc:  # pragma: no cover - зависит от окружения
        raise AuthError(
            "argon2-cffi не установлен: локальный вход недоступен") from exc
    return PasswordHasher(
        type=Type.ID,
        time_cost=_arg("ANAMNESIS_AUTH_ARGON2_TIME", 3, 1),
        memory_cost=_arg("ANAMNESIS_AUTH_ARGON2_MEMORY", 65536, 8192),
        parallelism=_arg("ANAMNESIS_AUTH_ARGON2_PARALLELISM", 2, 1),
        hash_len=32,
        salt_len=16,
    )


def validate_password(password: str) -> None:
    """Политика пароля: длина и непустота. Сложностные требования не вводим."""
    if not isinstance(password, str):
        raise AuthError("пароль должен быть строкой")
    if len(password) < PASSWORD_MIN:
        raise AuthError(f"пароль короче {PASSWORD_MIN} символов")
    if len(password) > PASSWORD_MAX:
        raise AuthError(f"пароль длиннее {PASSWORD_MAX} символов")
    if not password.strip():
        raise AuthError("пароль не может состоять из пробелов")


PASSWORD_MIN = _arg("ANAMNESIS_AUTH_PASSWORD_MIN", 12, 8)
PASSWORD_MAX = _arg("ANAMNESIS_AUTH_PASSWORD_MAX", 256, 64)


def generate_password(length: int = 24) -> str:
    """Случайный пароль без неоднозначных символов (печатается один раз)."""
    length = max(PASSWORD_MIN, min(128, int(length)))
    alphabet = string.ascii_letters + string.digits + "-_!%+.:="
    while True:
        value = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in value) and any(c.isupper() for c in value)
                and any(c.isdigit() for c in value)):
            return value


# --- время и токены -----------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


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


def iso(value: datetime | None = None) -> str:
    """Каноническая метка времени UTC с секундами (как _now в anamnesis)."""
    if value is None:
        value = utcnow()
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def new_token() -> str:
    return secrets.token_urlsafe(32)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_ip(ip: str) -> str:
    return hashlib.sha256(("anamnesis-ip:" + str(ip or "-")).encode("utf-8")).hexdigest()


# --- пароли -------------------------------------------------------------------

def hash_password(password: str) -> str:
    validate_password(password)
    return _password_hasher().hash(password)


def verify_password(password: str, phc: str) -> tuple[bool, bool]:
    """Проверить пароль. Возвращает (подходит, нужен_перехеш)."""
    if not phc:
        return False, False
    from argon2.exceptions import (
        InvalidHashError, VerificationError, VerifyMismatchError,
    )
    hasher = _password_hasher()
    try:
        hasher.verify(phc, password)
    except VerifyMismatchError:
        return False, False
    except (InvalidHashError, VerificationError):
        LOG.warning("argon2: повреждённый или устаревший хеш пароля")
        return False, False
    except Exception:
        LOG.exception("argon2: ошибка проверки пароля")
        return False, False
    try:
        return True, bool(hasher.check_needs_rehash(phc))
    except Exception:
        return True, False


_DUMMY_HASH = ""
_DUMMY_LOCK = threading.Lock()


def dummy_verify(password: str) -> None:
    """Сжечь время как при настоящей проверке, чтобы не палить отсутствие логина."""
    global _DUMMY_HASH
    if not argon2_available():
        return
    if not _DUMMY_HASH:
        with _DUMMY_LOCK:
            if not _DUMMY_HASH:
                _DUMMY_HASH = _password_hasher().hash(
                    "anamnesis-dummy-password-not-used")
    verify_password(password, _DUMMY_HASH)


# --- нормализация полей -------------------------------------------------------

def normalize_username(value: str) -> str:
    username = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if not _USERNAME_RE.fullmatch(username):
        raise AuthError(
            "username: 2–48 символов, строчная латиница/цифры/._-, "
            "начинается с буквы")
    return username


def normalize_email(value: str | None) -> str:
    email = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if not email:
        return ""
    if len(email) > _MAX_EMAIL or not _EMAIL_RE.fullmatch(email):
        raise AuthError("email: некорректный адрес")
    return email


def normalize_display_name(value: str | None) -> str:
    name = " ".join(str(value or "").split())
    if len(name) > _MAX_DISPLAY:
        raise AuthError(f"display_name: не длиннее {_MAX_DISPLAY} символов")
    if any(ord(c) < 32 for c in name):
        raise AuthError("display_name: управляющие символы запрещены")
    return name


def _provider_name(value: str) -> str:
    provider = str(value or "").strip().lower()
    if not _PROVIDER_RE.fullmatch(provider):
        raise AuthError("provider: строчная латиница/цифры/_.- до 32 символов")
    return provider


def _profile_slug(value: str) -> str:
    slug = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if not _PROFILE_SLUG_RE.fullmatch(slug) or slug == "default":
        raise AuthError(
            "profile slug: [a-z][a-z0-9_]{1,29}; 'default' зарезервирован")
    return slug


# --- аккаунты -----------------------------------------------------------------

_ACCOUNT_SELECT = (
    "SELECT a.id, a.username, a.email, a.display_name, a.password_hash, "
    "a.status, a.is_root, a.root_source, a.profile_slug, a.created_at, "
    "a.updated_at, a.last_login_at, p.name AS profile_name, "
    "p.status AS profile_status, p.tenant_slug AS profile_tenant, "
    "CASE WHEN a.password_hash<>'' THEN 1 ELSE 0 END AS has_password "
    "FROM platform_account a LEFT JOIN platform_profile p "
    "  ON p.slug=a.profile_slug ")


def account_dict(row) -> dict:
    """Публичное представление аккаунта: без password_hash и token-хешей."""
    if row is None:
        return {}
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "email": row["email"] or "",
        "display_name": row["display_name"] or "",
        "status": row["status"],
        "is_root": bool(row["is_root"]),
        "root_source": row["root_source"] or "",
        "profile": row["profile_slug"],
        "profile_name": row["profile_name"] or "",
        "profile_status": row["profile_status"] or "",
        "profile_tenant": row["profile_tenant"] or "",
        "has_password": bool(row["has_password"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_login_at": row["last_login_at"],
    }


def get_account(con, account_id: int):
    return con.execute(
        _ACCOUNT_SELECT + "WHERE a.id=?", (int(account_id),)).fetchone()


def get_account_by_username(con, username: str):
    try:
        name = normalize_username(username)
    except AuthError:
        return None
    return con.execute(
        _ACCOUNT_SELECT + "WHERE a.username=?", (name,)).fetchone()


def get_account_by_email(con, email: str):
    email = normalize_email(email)
    if not email:
        return None
    return con.execute(
        _ACCOUNT_SELECT + "WHERE a.email=?", (email,)).fetchone()


def list_accounts(con, limit: int = 200, offset: int = 0,
                  status: str = "", query: str = "") -> list[dict]:
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    sql = _ACCOUNT_SELECT + "WHERE 1=1 "
    params: list = []
    if status:
        sql += "AND a.status=? "
        params.append(status)
    if query:
        like = "%" + query.strip().lower()[:64] + "%"
        sql += ("AND (LOWER(a.username) LIKE ? OR LOWER(COALESCE(a.email,'')) LIKE ? "
                "OR LOWER(a.display_name) LIKE ?) ")
        params.extend([like, like, like])
    sql += "ORDER BY a.id LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    return [account_dict(r) for r in con.execute(sql, tuple(params)).fetchall()]


def choose_profile_slug(con, username: str) -> str:
    """Свободный slug личного профиля для аккаунта (уникален в профилях/тенантах)."""
    base = re.sub(r"[^a-z0-9_]+", "_", str(username or "").lower()).strip("_")
    if not base or not base[0].isalpha():
        base = "u_" + base
    if base == "default":
        base = "user_default"
    base = base[:24] or "user"
    candidate = base
    n = 1
    while True:
        if (_PROFILE_SLUG_RE.fullmatch(candidate)
                and not con.execute(
                    "SELECT 1 FROM platform_profile WHERE slug=?",
                    (candidate,)).fetchone()
                and not con.execute(
                    "SELECT 1 FROM platform_tenant WHERE slug=?",
                    ("u_" + candidate,)).fetchone()):
            return candidate
        n += 1
        suffix = "_" + str(n)
        candidate = base[:30 - len(suffix)] + suffix


def unique_username(con, base: str) -> str:
    base = re.sub(r"[^a-z0-9_.-]+", "", str(base or "").lower()).lstrip("._-")
    if not base or not base[0].isalpha():
        base = "user" + (("_" + base) if base else "")
    base = base[:40]
    candidate = base
    n = 1
    while con.execute("SELECT 1 FROM platform_account WHERE username=?",
                      (candidate,)).fetchone():
        n += 1
        suffix = str(n)
        candidate = base[:48 - len(suffix) - 1] + "_" + suffix
    return candidate


def _validate_identity_fields(provider: str, subject: str) -> tuple[str, str]:
    provider = _provider_name(provider)
    subject = str(subject or "").strip()
    if not subject or len(subject) > 255 or any(ord(c) < 32 for c in subject):
        raise AuthError("subject: непустая строка до 255 символов без управления")
    return provider, subject


def create_account(con, username: str, password: str | None = None, *,
                   email: str = "", display_name: str = "",
                   is_root: bool = False, root_source: str = "local",
                   profile_slug: str | None = None,
                   provider: str = "", subject: str = "",
                   now: str | None = None, commit: bool = True) -> dict:
    """Создать аккаунт, личный профиль и (опционально) identity.

    Возвращает публичный словарь аккаунта. Тенантный store (``u_<slug>``)
    создаётся вызывающим кодом через ``_ensure_tenant_store``.
    """
    name = normalize_username(username)
    email_norm = normalize_email(email)
    display = normalize_display_name(display_name) or name
    phc = hash_password(password) if password else ""
    now_iso = now or iso()
    if con.execute("SELECT 1 FROM platform_account WHERE username=?",
                   (name,)).fetchone():
        raise AuthError("account already exists")
    if profile_slug:
        slug = _profile_slug(profile_slug)
        if con.execute("SELECT 1 FROM platform_profile WHERE slug=?",
                       (slug,)).fetchone() or con.execute(
                "SELECT 1 FROM platform_tenant WHERE slug=?",
                ("u_" + slug,)).fetchone():
            raise AuthError("profile already exists")
    else:
        slug = choose_profile_slug(con, name)
    store = "u_" + slug
    identity = None
    if provider or subject:
        identity = _validate_identity_fields(provider, subject)
        if con.execute("SELECT 1 FROM platform_identity WHERE provider=? AND subject=?",
                       identity).fetchone():
            raise AuthError("identity already linked")
    try:
        con.execute(
            "INSERT INTO platform_tenant(slug, name, status, created_at, updated_at) "
            "VALUES(?, ?, 'active', ?, ?)", (store, f"profile:{display}", now_iso, now_iso))
        con.execute(
            "INSERT INTO platform_profile(slug, name, tenant_slug, status, "
            "created_at, updated_at) VALUES(?, ?, ?, 'active', ?, ?)",
            (slug, display, store, now_iso, now_iso))
        con.execute(
            "INSERT INTO platform_account(username, email, display_name, "
            "password_hash, status, is_root, root_source, profile_slug, "
            "created_at, updated_at) VALUES(?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)",
            (name, email_norm or None, display, phc, 1 if is_root else 0,
             root_source if is_root else "", slug, now_iso, now_iso))
        if identity:
            con.execute(
                "INSERT INTO platform_identity(account_id, provider, subject, "
                "email, email_verified, created_at) "
                "SELECT id, ?, ?, '', 0, ? FROM platform_account WHERE username=?",
                (identity[0], identity[1], now_iso, name))
        if commit:
            con.commit()
    except Exception:
        con.rollback()
        raise
    row = get_account_by_username(con, name)
    return account_dict(row)


def update_account(con, account_id: int, *, display_name=_UNSET, email=_UNSET,
                   status=_UNSET, is_root=_UNSET, root_source=_UNSET,
                   now: str | None = None, commit: bool = True):
    """Точечно обновить аккаунт. Возвращает (старый_row, новый_row)."""
    old = get_account(con, account_id)
    if old is None:
        raise AuthError("account not found")
    now_iso = now or iso()
    sets: list[str] = []
    params: list = []
    if display_name is not _UNSET:
        name = normalize_display_name(display_name) or old["username"]
        sets.append("display_name=?")
        params.append(name)
    if email is not _UNSET:
        sets.append("email=?")
        params.append(normalize_email(email) or None)
    if status is not _UNSET:
        status_v = str(status or "").strip().lower()
        if status_v not in ("active", "disabled"):
            raise AuthError("status: active|disabled")
        sets.append("status=?")
        params.append(status_v)
    if is_root is not _UNSET:
        sets.append("is_root=?")
        params.append(1 if is_root else 0)
        if root_source is not _UNSET:
            sets.append("root_source=?")
            params.append(str(root_source or "") if is_root else "")
        elif not is_root:
            sets.append("root_source=?")
            params.append("")
        elif not old["is_root"]:
            sets.append("root_source=?")
            params.append("local")
    elif root_source is not _UNSET:
        sets.append("root_source=?")
        params.append(str(root_source or ""))
    if not sets:
        return old, old
    sets.append("updated_at=?")
    params.append(now_iso)
    params.append(int(account_id))
    con.execute(f"UPDATE platform_account SET {', '.join(sets)} WHERE id=?",
                tuple(params))
    if status is not _UNSET and str(status).strip().lower() == "disabled":
        con.execute(
            "UPDATE platform_session SET revoked_at=? "
            "WHERE account_id=? AND revoked_at IS NULL", (now_iso, int(account_id)))
    if commit:
        con.commit()
    return old, get_account(con, account_id)


def set_account_password(con, account_id: int, password: str, *,
                         now: str | None = None, revoke_sessions: bool = True,
                         commit: bool = True) -> None:
    phc = hash_password(password)
    now_iso = now or iso()
    con.execute(
        "UPDATE platform_account SET password_hash=?, updated_at=? WHERE id=?",
        (phc, now_iso, int(account_id)))
    if revoke_sessions:
        con.execute(
            "UPDATE platform_session SET revoked_at=? "
            "WHERE account_id=? AND revoked_at IS NULL", (now_iso, int(account_id)))
    if commit:
        con.commit()


def touch_last_login(con, account_id: int, now: str | None = None) -> None:
    con.execute("UPDATE platform_account SET last_login_at=? WHERE id=?",
                (now or iso(), int(account_id)))
    con.commit()


def delete_account(con, account_id: int) -> None:
    """Полностью удалить аккаунт и его личный профиль (без данных store)."""
    row = get_account(con, account_id)
    if row is None:
        return
    con.execute("DELETE FROM platform_session WHERE account_id=?", (int(account_id),))
    con.execute("DELETE FROM platform_identity WHERE account_id=?", (int(account_id),))
    con.execute("DELETE FROM platform_account WHERE id=?", (int(account_id),))
    if row["profile_slug"]:
        con.execute("DELETE FROM platform_member WHERE profile_slug=?",
                    (row["profile_slug"],))
        con.execute("DELETE FROM platform_profile WHERE slug=?",
                    (row["profile_slug"],))
        if row["profile_tenant"]:
            con.execute("DELETE FROM platform_tenant WHERE slug=?",
                        (row["profile_tenant"],))
    con.commit()


def authenticate_password(con, username: str, password: str, *,
                          now: str | None = None):
    """Проверить логин/пароль.

    Возвращает ``(account_row | None, reason, new_hash | None)``, где reason —
    ``ok``, ``invalid`` или ``disabled``. Для отсутствующего логина всё равно
    выполняется Argon2-проверка заглушки (защита от перебора по времени).
    """
    raw = unicodedata.normalize("NFKC", str(username or "")).strip().lower()
    row = None
    try:
        row = con.execute(
            _ACCOUNT_SELECT + "WHERE a.username=?",
            (normalize_username(raw),)).fetchone()
    except AuthError:
        row = None
    if row is None or not row["password_hash"]:
        dummy_verify(password)
        return None, "invalid", None
    ok, needs = verify_password(password, row["password_hash"])
    if not ok:
        return None, "invalid", None
    if row["status"] != "active" or row["profile_status"] != "active":
        return row, "disabled", None
    new_hash = hash_password(password) if needs else None
    return row, "ok", new_hash


# --- identity -----------------------------------------------------------------

_IDENTITY_SELECT = (
    "SELECT i.id, i.account_id, i.provider, i.subject, i.email, "
    "i.email_verified, i.created_at, i.last_login_at, a.username "
    "FROM platform_identity i JOIN platform_account a ON a.id=i.account_id ")


def identity_dict(row) -> dict:
    if row is None:
        return {}
    return {
        "id": int(row["id"]), "account_id": int(row["account_id"]),
        "username": row["username"], "provider": row["provider"],
        "subject": row["subject"], "email": row["email"] or "",
        "email_verified": bool(row["email_verified"]),
        "created_at": row["created_at"], "last_login_at": row["last_login_at"],
    }


def identities_for_account(con, account_id: int) -> list[dict]:
    rows = con.execute(
        _IDENTITY_SELECT + "WHERE i.account_id=? ORDER BY i.id",
        (int(account_id),)).fetchall()
    return [identity_dict(r) for r in rows]


def find_identity(con, provider: str, subject: str):
    provider, subject = _validate_identity_fields(provider, subject)
    return con.execute(
        _IDENTITY_SELECT + "WHERE i.provider=? AND i.subject=?",
        (provider, subject)).fetchone()


def link_identity(con, account_id: int, provider: str, subject: str, *,
                  email: str = "", email_verified: bool = False,
                  now: str | None = None, commit: bool = True):
    provider, subject = _validate_identity_fields(provider, subject)
    if get_account(con, account_id) is None:
        raise AuthError("account not found")
    if find_identity(con, provider, subject) is not None:
        raise AuthError("identity already linked")
    email_norm = normalize_email(email)
    con.execute(
        "INSERT INTO platform_identity(account_id, provider, subject, email, "
        "email_verified, created_at) VALUES(?, ?, ?, ?, ?, ?)",
        (int(account_id), provider, subject,
         email_norm if email_verified else "",
         1 if email_verified else 0, now or iso()))
    if commit:
        con.commit()
    return identity_dict(find_identity(con, provider, subject))


def unlink_identity(con, account_id: int, identity_id: int, *, commit: bool = True) -> bool:
    row = con.execute(
        "SELECT id FROM platform_identity WHERE id=? AND account_id=?",
        (int(identity_id), int(account_id))).fetchone()
    if row is None:
        return False
    con.execute("DELETE FROM platform_identity WHERE id=? AND account_id=?",
                (int(identity_id), int(account_id)))
    if commit:
        con.commit()
    return True


# --- сессии -------------------------------------------------------------------

_SESSION_SELECT = (
    "SELECT s.id AS session_id, s.token_hash, s.account_id, s.created_at, "
    "s.expires_at, s.last_seen_at, s.revoked_at, s.csrf_hash, s.user_agent, "
    "s.ip_hash, a.username, a.email, a.display_name, a.status AS account_status, "
    "a.is_root, a.root_source, a.profile_slug, p.name AS profile_name, "
    "p.status AS profile_status, p.tenant_slug AS profile_tenant "
    "FROM platform_session s JOIN platform_account a ON a.id=s.account_id "
    "LEFT JOIN platform_profile p ON p.slug=a.profile_slug ")


def session_dict(row, *, now: str | None = None) -> dict:
    now_dt = parse_ts(now) or utcnow()
    expires = parse_ts(row["expires_at"])
    last_seen = parse_ts(row["last_seen_at"])
    active = (row["revoked_at"] is None
              and expires is not None and expires > now_dt
              and (last_seen is None or
                   last_seen + timedelta(seconds=session_idle_seconds()) > now_dt))
    return {
        "id": int(row["session_id"]),
        "created_at": row["created_at"], "expires_at": row["expires_at"],
        "last_seen_at": row["last_seen_at"], "revoked_at": row["revoked_at"],
        "user_agent": row["user_agent"] or "",
        "current": False, "active": bool(active),
    }


def create_session(con, account_id: int, *, now: str | None = None,
                   user_agent: str = "", ip_hash: str = "") -> dict:
    """Создать серверную сессию; токены возвращаются открытым текстом один раз."""
    now_dt = parse_ts(now) or utcnow()
    now_iso = iso(now_dt)
    expires_iso = iso(now_dt + timedelta(seconds=session_ttl_seconds()))
    token = new_token()
    csrf = new_csrf_token()
    con.execute(
        "INSERT INTO platform_session(token_hash, account_id, created_at, "
        "expires_at, last_seen_at, csrf_hash, user_agent, ip_hash) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (hash_token(token), int(account_id), now_iso, expires_iso, now_iso,
         hash_token(csrf), str(user_agent or "")[:255], str(ip_hash or "")[:64]))
    con.commit()
    row = con.execute(
        "SELECT id, account_id, created_at, expires_at, last_seen_at "
        "FROM platform_session WHERE token_hash=?", (hash_token(token),)).fetchone()
    return {"id": int(row["id"]), "account_id": int(row["account_id"]),
            "token": token, "csrf_token": csrf,
            "created_at": row["created_at"], "expires_at": row["expires_at"]}


def resolve_session(con, token: str, *, now: str | None = None,
                    touch: bool = True) -> dict | None:
    """Найти активную сессию по токену из cookie.

    Проверяет отзыв, абсолютный срок, idle-срок, статус аккаунта и профиля.
    Просроченную/отозванную сессию помечает revoked_at. Возвращает join-строку
    сессии и аккаунта или None.
    """
    if not token or len(token) > 512:
        return None
    now_dt = parse_ts(now) or utcnow()
    now_iso = iso(now_dt)
    row = con.execute(
        _SESSION_SELECT + "WHERE s.token_hash=?", (hash_token(token),)).fetchone()
    if row is None:
        return None
    if row["revoked_at"] is not None:
        return None
    expired = False
    expires = parse_ts(row["expires_at"])
    if expires is None or expires <= now_dt:
        expired = True
    last_seen = parse_ts(row["last_seen_at"])
    idle_limit = session_idle_seconds()
    if last_seen is not None and last_seen + timedelta(seconds=idle_limit) <= now_dt:
        expired = True
    if row["account_status"] != "active" or row["profile_status"] != "active":
        expired = True
    if expired:
        con.execute(
            "UPDATE platform_session SET revoked_at=? "
            "WHERE id=? AND revoked_at IS NULL", (now_iso, row["session_id"]))
        con.commit()
        return None
    if touch:
        touch_interval = min(60, max(1, int(idle_limit) // 2)) if idle_limit > 2 else 1
        if last_seen is None or (now_dt - last_seen).total_seconds() >= touch_interval:
            con.execute("UPDATE platform_session SET last_seen_at=? WHERE id=?",
                        (now_iso, row["session_id"]))
            con.commit()
    return row


def verify_csrf(row, header: str, cookie: str) -> bool:
    """Проверить CSRF: заголовок == cookie и SHA-256 заголовка == хеш сессии."""
    if not header or not cookie or not row:
        return False
    header = str(header)
    cookie = str(cookie)
    if len(header) > 256 or len(cookie) > 256:
        return False
    if not secrets.compare_digest(header, cookie):
        return False
    stored = str(row["csrf_hash"] or "")
    return bool(stored) and secrets.compare_digest(hash_token(header), stored)


def revoke_session(con, session_id: int, *, account_id: int | None = None,
                   now: str | None = None, commit: bool = True) -> bool:
    now_iso = now or iso()
    if account_id is None:
        cur = con.execute(
            "UPDATE platform_session SET revoked_at=? "
            "WHERE id=? AND revoked_at IS NULL", (now_iso, int(session_id)))
    else:
        cur = con.execute(
            "UPDATE platform_session SET revoked_at=? "
            "WHERE id=? AND account_id=? AND revoked_at IS NULL",
            (now_iso, int(session_id), int(account_id)))
    if commit:
        con.commit()
    return int(cur.rowcount or 0) > 0


def revoke_session_by_token(con, token: str, *, now: str | None = None) -> bool:
    if not token:
        return False
    cur = con.execute(
        "UPDATE platform_session SET revoked_at=? "
        "WHERE token_hash=? AND revoked_at IS NULL",
        (now or iso(), hash_token(token)))
    con.commit()
    return int(cur.rowcount or 0) > 0


def revoke_all_sessions(con, account_id: int, *, now: str | None = None,
                        except_id: int | None = None, commit: bool = True) -> int:
    now_iso = now or iso()
    if except_id is None:
        cur = con.execute(
            "UPDATE platform_session SET revoked_at=? "
            "WHERE account_id=? AND revoked_at IS NULL",
            (now_iso, int(account_id)))
    else:
        cur = con.execute(
            "UPDATE platform_session SET revoked_at=? "
            "WHERE account_id=? AND revoked_at IS NULL AND id<>?",
            (now_iso, int(account_id), int(except_id)))
    if commit:
        con.commit()
    return int(cur.rowcount or 0)


def list_sessions(con, account_id: int, *, now: str | None = None) -> list[dict]:
    rows = con.execute(
        _SESSION_SELECT + "WHERE s.account_id=? AND s.revoked_at IS NULL "
        "ORDER BY s.id DESC", (int(account_id),)).fetchall()
    now_iso = now or iso()
    out = []
    for r in rows:
        item = session_dict(r, now=now_iso)
        if item["active"]:
            out.append(item)
    return out


def rotate_session(con, old_row, *, now: str | None = None,
                   user_agent: str = "", ip_hash: str = "") -> dict:
    """Отозвать текущую сессию и выдать новую (смена пароля/привилегий)."""
    now_iso = now or iso()
    acct = int(old_row["account_id"])
    con.execute("UPDATE platform_session SET revoked_at=? WHERE id=?",
                (now_iso, int(old_row["session_id"])))
    con.commit()
    return create_session(con, acct, now=now_iso, user_agent=user_agent, ip_hash=ip_hash)


# --- аудит и ограничение попыток ----------------------------------------------

def _cut(value, limit: int) -> str:
    text = "" if value is None else str(value)
    return text[:limit]


def audit_event(con, kind: str, *, account_id: int | None = None,
                actor_account_id: int | None = None, actor_name: str = "",
                provider: str = "", subject: str = "", detail: str = "",
                rate_key: str = "", ip_hash: str = "", user_agent: str = "",
                now: str | None = None, commit: bool = True) -> None:
    """Записать событие безопасности. Никаких паролей/токенов/кодов сюда не передают."""
    con.execute(
        "INSERT INTO platform_auth_event(created_at, kind, account_id, "
        "actor_account_id, actor_name, provider, subject, detail, rate_key, "
        "ip_hash, user_agent) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (now or iso(), _cut(kind, 48),
         int(account_id) if account_id is not None else None,
         int(actor_account_id) if actor_account_id is not None else None,
         _cut(actor_name, 128), _cut(provider, 64), _cut(subject, 255),
         _cut(detail, 500), _cut(rate_key, 128), _cut(ip_hash, 64),
         _cut(user_agent, 255)))
    if commit:
        con.commit()


def event_dict(row) -> dict:
    return {
        "id": int(row["id"]), "created_at": row["created_at"],
        "kind": row["kind"],
        "account_id": int(row["account_id"]) if row["account_id"] is not None else None,
        "actor_account_id": (int(row["actor_account_id"])
                             if row["actor_account_id"] is not None else None),
        "actor_name": row["actor_name"] or "",
        "provider": row["provider"] or "", "subject": row["subject"] or "",
        "detail": row["detail"] or "", "ip_hash": row["ip_hash"] or "",
        "user_agent": row["user_agent"] or "",
    }


def recent_failure_count(con, rate_key: str, window_seconds: int,
                         *, now: str | None = None) -> int:
    now_dt = parse_ts(now) or utcnow()
    cutoff = iso(now_dt - timedelta(seconds=max(1, int(window_seconds))))
    row = con.execute(
        "SELECT count(*) AS c FROM platform_auth_event "
        "WHERE kind='login_fail' AND rate_key=? AND created_at>=?",
        (str(rate_key or ""), cutoff)).fetchone()
    return int(row["c"] or 0)


def login_locked(con, rate_key: str, *, now: str | None = None) -> tuple[bool, int]:
    """Проверить порог неудачных входов; вернуть (заблокировано, retry_after)."""
    now_dt = parse_ts(now) or utcnow()
    window = login_failure_window_seconds()
    cutoff = iso(now_dt - timedelta(seconds=window))
    row = con.execute(
        "SELECT count(*) AS c, min(created_at) AS first_at FROM platform_auth_event "
        "WHERE kind='login_fail' AND rate_key=? AND created_at>=?",
        (str(rate_key or ""), cutoff)).fetchone()
    count = int(row["c"] or 0)
    if count < max_login_failures():
        return False, 0
    first = parse_ts(row["first_at"])
    if first is None:
        return True, window
    retry = int((first + timedelta(seconds=window) - now_dt).total_seconds())
    return True, max(1, min(window, retry))


def list_events(con, *, limit: int = 100, kind: str = "",
                account_id: int | None = None, before_id: int | None = None,
                provider: str = "") -> list[dict]:
    limit = max(1, min(500, int(limit)))
    sql = ("SELECT id, created_at, kind, account_id, actor_account_id, "
           "actor_name, provider, subject, detail, ip_hash, user_agent "
           "FROM platform_auth_event WHERE 1=1 ")
    params: list = []
    if kind:
        sql += "AND kind=? "
        params.append(kind)
    if account_id is not None:
        sql += "AND (account_id=? OR actor_account_id=?) "
        params.extend([int(account_id), int(account_id)])
    if provider:
        sql += "AND provider=? "
        params.append(provider)
    if before_id is not None:
        sql += "AND id<? "
        params.append(int(before_id))
    sql += "ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return [event_dict(r) for r in con.execute(sql, tuple(params)).fetchall()]


# --- OIDC-настройки и потоки --------------------------------------------------

@dataclass(frozen=True)
class OidcSettings:
    provider: str
    config: OidcConfig
    auto_create: bool
    allowed_domains: tuple[str, ...]
    allowed_groups: tuple[str, ...]
    link_email: bool = False


def _csv_set(value: str) -> tuple[str, ...]:
    return tuple(sorted({p.strip() for p in str(value or "").split(",") if p.strip()}))


def oidc_env_present() -> bool:
    names = (
        "ANAMNESIS_OIDC_ISSUER", "ANAMNESIS_OIDC_CLIENT_ID",
        "ANAMNESIS_OIDC_CLIENT_SECRET", "ANAMNESIS_OIDC_REDIRECT_URI",
    )
    return any(_env(n) for n in names)


def oidc_settings() -> OidcSettings | None:
    """Настройки OIDC из env или None, если OIDC не настроен.

    Частично заполненный набор — ошибка конфигурации (AuthError), а не тихое
    отключение входа.
    """
    if not oidc_env_present():
        return None
    issuer = _env("ANAMNESIS_OIDC_ISSUER")
    client_id = _env("ANAMNESIS_OIDC_CLIENT_ID")
    client_secret = _env("ANAMNESIS_OIDC_CLIENT_SECRET")
    redirect_uri = _env("ANAMNESIS_OIDC_REDIRECT_URI")
    missing = [name for name, val in (
        ("ANAMNESIS_OIDC_ISSUER", issuer),
        ("ANAMNESIS_OIDC_CLIENT_ID", client_id),
        ("ANAMNESIS_OIDC_CLIENT_SECRET", client_secret),
        ("ANAMNESIS_OIDC_REDIRECT_URI", redirect_uri)) if not val]
    if missing:
        raise AuthError("OIDC настроен не полностью; не заданы: "
                        + ", ".join(missing))
    provider = _provider_name(_env("ANAMNESIS_OIDC_PROVIDER", "authentik"))
    scopes = tuple(_env("ANAMNESIS_OIDC_SCOPES", "openid profile email").split())
    if "openid" not in scopes:
        raise AuthError("ANAMNESIS_OIDC_SCOPES должен содержать openid")
    timeout_raw = _env("ANAMNESIS_OIDC_TIMEOUT", "10")
    try:
        timeout = float(timeout_raw)
    except ValueError:
        raise AuthError("ANAMNESIS_OIDC_TIMEOUT: ожидается число секунд")
    try:
        config = OidcConfig(
            issuer=issuer, client_id=client_id, client_secret=client_secret,
            redirect_uri=redirect_uri, scopes=scopes, timeout=timeout,
            provider_name=provider)
        auth_oidc.assert_secure_endpoint(issuer, "issuer")
        auth_oidc.assert_secure_endpoint(redirect_uri, "redirect_uri")
    except (OidcError, ValueError) as exc:
        raise AuthError(f"OIDC: некорректная конфигурация ({exc})") from exc
    auto_create = _env("ANAMNESIS_OIDC_AUTO_CREATE", "0") == "1"
    allowed_domains = tuple(d.lower() for d in _csv_set(
        _env("ANAMNESIS_OIDC_ALLOWED_DOMAINS")))
    allowed_groups = _csv_set(_env("ANAMNESIS_OIDC_ALLOWED_GROUPS"))
    if auto_create and not allowed_domains and not allowed_groups:
        raise AuthError(
            "ANAMNESIS_OIDC_AUTO_CREATE=1 требует ANAMNESIS_OIDC_ALLOWED_DOMAINS "
            "и/или ANAMNESIS_OIDC_ALLOWED_GROUPS: иначе любой пользователь IdP "
            "получал бы аккаунт")
    if allowed_domains and any(not d or " " in d or "@" in d
                               for d in allowed_domains):
        raise AuthError("ANAMNESIS_OIDC_ALLOWED_DOMAINS: список доменов через запятую")
    return OidcSettings(
        provider=provider, config=config, auto_create=auto_create,
        allowed_domains=allowed_domains, allowed_groups=allowed_groups,
        link_email=_env("ANAMNESIS_OIDC_LINK_EMAIL", "0") == "1")


def allowed_to_provision(settings: OidcSettings, userinfo: dict) -> bool:
    """Разрешено ли автосоздание аккаунта по данным userinfo.

    Если заданы и домены, и группы — нужны оба условия (строгий AND).
    Домен проверяется только по подтверждённому email (email_verified).
    """
    if not settings.allowed_domains and not settings.allowed_groups:
        # Защита в глубину: даже если настройки собраны в обход oidc_settings(),
        # автосоздание без ограничений не разрешаем.
        return False
    if settings.allowed_domains:
        email = str(userinfo.get("email") or "").lower()
        verified = bool(userinfo.get("email_verified"))
        domain = email.rsplit("@", 1)[-1] if "@" in email else ""
        if not verified or domain not in settings.allowed_domains:
            return False
    if settings.allowed_groups:
        groups = set(userinfo.get("groups") or ())
        if not groups.intersection(settings.allowed_groups):
            return False
    return True


def validate_ui_config(con, *, break_glass: bool = False) -> None:
    """Проверить конфигурацию входа на старте при ANAMNESIS_UI=1.

    Вызывающий код должен передать ``break_glass=True``, если задан
    ANAMNESIS_TOKEN. ALLOW_INSECURE способом входа не считается.
    """
    if not ui_enabled():
        return
    rows = con.execute(
        "SELECT id FROM platform_account WHERE password_hash<>'' LIMIT 1").fetchall()
    local_accounts = len(rows) > 0
    if local_accounts and not argon2_available():
        raise RuntimeError(
            "anamnesis: ANAMNESIS_UI=1 и есть локальные аккаунты, но argon2-cffi "
            "не установлен. Установите requirements-auth.txt.")
    try:
        settings = oidc_settings()
    except AuthError as exc:
        raise RuntimeError(f"anamnesis: ANAMNESIS_UI=1: {exc}") from exc
    if not local_accounts and settings is None and not break_glass:
        raise RuntimeError(
            "anamnesis: ANAMNESIS_UI=1, но не настроен ни один способ входа. "
            "Создайте локального администратора (scripts/auth_admin.py bootstrap), "
            "настройте ANAMNESIS_OIDC_* или задайте ANAMNESIS_TOKEN как break-glass.")


def safe_next_path(value: str | None) -> str:
    """Разрешить только относительный путь внутри /ui (без open redirect)."""
    raw = str(value or "").strip()
    if not raw:
        return "/ui/"
    if len(raw) > 512 or "\\" in raw or any(ord(c) < 32 for c in raw):
        return "/ui/"
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return "/ui/"
    if not (parts.path == "/ui" or parts.path.startswith("/ui/")):
        return "/ui/"
    # Не пускаем обход каталога: /ui/../platform/... и его percent-кодировки.
    path_lower = parts.path.lower()
    if any(tok in path_lower for tok in ("%2e", "%2f", "%5c")):
        return "/ui/"
    if any(seg in (".", "..") for seg in unquote(parts.path).split("/")):
        return "/ui/"
    return raw


def create_flow(con, provider: str, code_verifier: str, redirect_uri: str,
                next_path: str = "/ui/", *, now: str | None = None) -> dict:
    provider = _provider_name(provider)
    now_dt = parse_ts(now) or utcnow()
    state = new_token()
    expires = now_dt + timedelta(seconds=oidc_flow_ttl_seconds())
    con.execute(
        "INSERT INTO platform_auth_flow(state_hash, provider, code_verifier, "
        "redirect_uri, next_path, created_at, expires_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
        (hash_token(state), provider, str(code_verifier), str(redirect_uri),
         safe_next_path(next_path), iso(now_dt), iso(expires)))
    con.commit()
    row = con.execute(
        "SELECT id, provider, next_path, created_at, expires_at "
        "FROM platform_auth_flow WHERE state_hash=?", (hash_token(state),)).fetchone()
    return {"id": int(row["id"]), "state": state, "provider": provider,
            "next_path": row["next_path"], "expires_at": row["expires_at"]}


def consume_flow(con, state: str, provider: str, *,
                 now: str | None = None) -> dict | None:
    """Погасить state ровно один раз. Возвращает строку потока или None."""
    if not state or len(state) > 512:
        return None
    now_dt = parse_ts(now) or utcnow()
    row = con.execute(
        "SELECT id, state_hash, provider, code_verifier, redirect_uri, "
        "next_path, created_at, expires_at, used_at FROM platform_auth_flow "
        "WHERE state_hash=?", (hash_token(state),)).fetchone()
    if row is None or row["used_at"] is not None:
        return None
    if row["provider"] != provider:
        return None
    expires = parse_ts(row["expires_at"])
    if expires is None or expires <= now_dt:
        return None
    con.execute("UPDATE platform_auth_flow SET used_at=? WHERE id=? AND used_at IS NULL",
                (iso(now_dt), row["id"]))
    con.commit()
    return row


def purge_flows(con, *, now: str | None = None) -> int:
    """Удалить старые OIDC-потоки (старше суток); идемпотентно, на старте."""
    now_dt = parse_ts(now) or utcnow()
    cutoff = iso(now_dt - timedelta(days=1))
    cur = con.execute("DELETE FROM platform_auth_flow WHERE created_at<?", (cutoff,))
    con.commit()
    return int(cur.rowcount or 0)


# --- группы Authentik ---------------------------------------------------------

_GROUP_MAP_SELECT = (
    "SELECT id, provider, group_name, team_slug, role, grant_root, enabled, "
    "created_at, updated_at FROM platform_group_map ")


def group_map_dict(row) -> dict:
    if row is None:
        return {}
    return {
        "id": int(row["id"]), "provider": row["provider"],
        "group_name": row["group_name"], "team_slug": row["team_slug"] or "",
        "role": row["role"] or "reader", "grant_root": bool(row["grant_root"]),
        "enabled": bool(row["enabled"]), "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_group_maps(con, provider: str = "") -> list[dict]:
    if provider:
        rows = con.execute(
            _GROUP_MAP_SELECT + "WHERE provider=? ORDER BY id",
            (_provider_name(provider),)).fetchall()
    else:
        rows = con.execute(_GROUP_MAP_SELECT + "ORDER BY id").fetchall()
    return [group_map_dict(r) for r in rows]


def get_group_map(con, map_id: int) -> dict:
    row = con.execute(
        _GROUP_MAP_SELECT + "WHERE id=?", (int(map_id),)).fetchone()
    return group_map_dict(row) if row is not None else {}


def _validate_group_map_fields(provider: str, group_name: str, team_slug: str,
                               role: str, grant_root: bool) -> tuple:
    provider = _provider_name(provider)
    group = " ".join(str(group_name or "").split())
    if not group or len(group) > 255 or any(ord(c) < 32 for c in group):
        raise AuthError("group_name: непустая строка до 255 символов")
    team = str(team_slug or "").strip().lower()
    if team and not _TEAM_SLUG_RE.fullmatch(team):
        raise AuthError("team_slug: [a-z][a-z0-9_]{1,29}")
    role = str(role or "reader").strip().lower()
    if role not in ("reader", "editor", "admin"):
        raise AuthError("role: reader|editor|admin")
    if not team and not grant_root:
        raise AuthError("нужен team_slug или grant_root=true")
    return provider, group, team, role, 1 if grant_root else 0


def create_group_map(con, provider: str, group_name: str, team_slug: str = "",
                     role: str = "reader", grant_root: bool = False,
                     enabled: bool = True, *, now: str | None = None) -> dict:
    provider, group, team, role, root = _validate_group_map_fields(
        provider, group_name, team_slug, role, grant_root)
    if con.execute(
            "SELECT 1 FROM platform_group_map WHERE provider=? AND group_name=? "
            "AND team_slug=?", (provider, group, team)).fetchone():
        raise AuthError("group map already exists")
    now_iso = now or iso()
    con.execute(
        "INSERT INTO platform_group_map(provider, group_name, team_slug, role, "
        "grant_root, enabled, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (provider, group, team, role, root, 1 if enabled else 0, now_iso, now_iso))
    con.commit()
    row = con.execute(
        _GROUP_MAP_SELECT + "WHERE provider=? AND group_name=? AND team_slug=?",
        (provider, group, team)).fetchone()
    return group_map_dict(row)


def update_group_map(con, map_id: int, *, group_name=_UNSET, team_slug=_UNSET,
                     role=_UNSET, grant_root=_UNSET, enabled=_UNSET,
                     now: str | None = None) -> dict:
    row = con.execute(
        _GROUP_MAP_SELECT + "WHERE id=?", (int(map_id),)).fetchone()
    if row is None:
        raise AuthError("group map not found")
    group = row["group_name"] if group_name is _UNSET else group_name
    team = row["team_slug"] if team_slug is _UNSET else team_slug
    role_v = row["role"] if role is _UNSET else role
    root_v = bool(row["grant_root"]) if grant_root is _UNSET else bool(grant_root)
    enabled_v = bool(row["enabled"]) if enabled is _UNSET else bool(enabled)
    provider, group, team, role_v, root_v = _validate_group_map_fields(
        row["provider"], group, team, role_v, root_v)
    dup = con.execute(
        "SELECT id FROM platform_group_map WHERE provider=? AND group_name=? "
        "AND team_slug=? AND id<>?", (provider, group, team, int(map_id))).fetchone()
    if dup:
        raise AuthError("group map already exists")
    con.execute(
        "UPDATE platform_group_map SET group_name=?, team_slug=?, role=?, "
        "grant_root=?, enabled=?, updated_at=? WHERE id=?",
        (group, team, role_v, root_v, 1 if enabled_v else 0,
         now or iso(), int(map_id)))
    con.commit()
    row = con.execute(_GROUP_MAP_SELECT + "WHERE id=?", (int(map_id),)).fetchone()
    return group_map_dict(row)


def delete_group_map(con, map_id: int) -> bool:
    cur = con.execute("DELETE FROM platform_group_map WHERE id=?", (int(map_id),))
    con.commit()
    return int(cur.rowcount or 0) > 0


_ROLE_RANK = {"reader": 1, "editor": 2, "admin": 3}


def sync_groups(con, account, provider: str, groups, *,
                now: str | None = None) -> dict:
    """Синхронизировать членства и root по явным правилам platform_group_map.

    Меняет только строки platform_member с source='oidc' и root с
    root_source='oidc'. Ручные назначения (source='manual', локальный root)
    не перезаписываются. Возвращает сводку для аудита/ответа.
    """
    provider = _provider_name(provider)
    now_iso = now or iso()
    groups_set = {str(g) for g in (groups or ()) if isinstance(g, str) and g}
    account_id = int(account["id"])
    profile_slug = account["profile_slug"]
    rows = con.execute(
        _GROUP_MAP_SELECT + "WHERE provider=? AND enabled=1 ORDER BY id",
        (provider,)).fetchall()
    desired_roles: dict[str, str] = {}
    desired_root = False
    for r in rows:
        if r["group_name"] not in groups_set:
            continue
        if r["grant_root"]:
            desired_root = True
        team = str(r["team_slug"] or "")
        if team:
            role = str(r["role"] or "reader")
            if _ROLE_RANK.get(role, 0) > _ROLE_RANK.get(
                    desired_roles.get(team, ""), 0):
                desired_roles[team] = role
    granted: list[str] = []
    updated: list[str] = []
    skipped_manual: list[str] = []
    removed: list[str] = []
    for team, role in sorted(desired_roles.items()):
        trow = con.execute(
            "SELECT slug, status FROM platform_team WHERE slug=?", (team,)).fetchone()
        if trow is None or trow["status"] != "active":
            continue
        member = con.execute(
            "SELECT role, source FROM platform_member "
            "WHERE team_slug=? AND profile_slug=?", (team, profile_slug)).fetchone()
        if member is not None:
            if member["source"] != "oidc":
                skipped_manual.append(team)
                continue
            if member["role"] != role:
                con.execute(
                    "UPDATE platform_member SET role=?, updated_at=? "
                    "WHERE team_slug=? AND profile_slug=?",
                    (role, now_iso, team, profile_slug))
                updated.append(team)
            continue
        con.execute(
            "INSERT INTO platform_member(team_slug, profile_slug, role, source, "
            "created_at, updated_at) VALUES(?, ?, ?, 'oidc', ?, ?)",
            (team, profile_slug, role, now_iso, now_iso))
        granted.append(team)
    # Удаляем только устаревшие OIDC-членства; ручные не трогаем.
    existing = con.execute(
        "SELECT team_slug FROM platform_member "
        "WHERE profile_slug=? AND source='oidc'", (profile_slug,)).fetchall()
    for r in existing:
        team = str(r["team_slug"])
        if team not in desired_roles:
            con.execute(
                "DELETE FROM platform_member WHERE team_slug=? AND profile_slug=? "
                "AND source='oidc'", (team, profile_slug))
            removed.append(team)
    # Root: локальный root неприкосновенен; root, выданный OIDC, снимаем, если
    # группа больше не даёт grant_root.
    was_root = bool(account["is_root"])
    root_source = account["root_source"] or ""
    root_changed = False
    if desired_root:
        if not was_root:
            con.execute(
                "UPDATE platform_account SET is_root=1, root_source='oidc', "
                "updated_at=? WHERE id=?", (now_iso, account_id))
            root_changed = True
            audit_event(con, "root_grant", account_id=account_id,
                        actor_name=f"oidc:{provider}",
                        provider=provider, subject=account["username"],
                        detail="group_mapping", now=now_iso, commit=False)
        elif root_source == "":
            con.execute(
                "UPDATE platform_account SET root_source='oidc', updated_at=? "
                "WHERE id=?", (now_iso, account_id))
    elif was_root and root_source == "oidc":
        con.execute(
            "UPDATE platform_account SET is_root=0, root_source='', updated_at=? "
            "WHERE id=?", (now_iso, account_id))
        root_changed = True
        audit_event(con, "root_revoke", account_id=account_id,
                    actor_name=f"oidc:{provider}", provider=provider,
                    subject=account["username"], detail="group_mapping",
                    now=now_iso, commit=False)
    con.commit()
    if granted or updated or removed or skipped_manual:
        audit_event(
            con, "group_sync", account_id=account_id,
            actor_name=f"oidc:{provider}", provider=provider,
            subject=account["username"],
            detail=json.dumps({
                "granted": granted, "updated": updated, "removed": removed,
                "manual_untouched": skipped_manual,
            }, ensure_ascii=False, separators=(",", ":")),
            now=now_iso)
    return {"root": desired_root, "root_changed": root_changed,
            "granted": granted, "updated": updated, "removed": removed,
            "manual_untouched": skipped_manual}


def resolve_or_provision_oidc(con, settings: OidcSettings, userinfo: dict, *,
                              now: str | None = None) -> dict:
    """Найти/создать аккаунт по (provider, sub) и синхронизировать группы.

    Возвращает ``{"account": dict, "created": bool, "linked": bool,
    "sync": dict}``; отказы — OidcLoginError с безопасным кодом.
    """
    now_iso = now or iso()
    provider = settings.provider
    subject = str(userinfo.get("sub") or "")
    email = str(userinfo.get("email") or "").lower() if userinfo.get("email") else ""
    verified = bool(userinfo.get("email_verified")) and bool(email)
    groups = tuple(userinfo.get("groups") or ())
    identity = find_identity(con, provider, subject)
    created = False
    linked = False
    if identity is not None:
        account = get_account(con, identity["account_id"])
        if account is None:
            raise OidcLoginError("identity_orphan", "identity has no account")
        if account["status"] != "active":
            raise OidcLoginError("account_disabled", "account is disabled")
        if account["profile_status"] != "active":
            raise OidcLoginError("profile_disabled", "profile is disabled")
        con.execute(
            "UPDATE platform_identity SET email=?, email_verified=?, last_login_at=? "
            "WHERE id=?",
            (email if verified else "", 1 if verified else 0, now_iso,
             int(identity["id"])))
        con.commit()
    else:
        account = None
        if settings.link_email and verified:
            candidate = get_account_by_email(con, email)
            if candidate is not None:
                if candidate["status"] != "active":
                    raise OidcLoginError("account_disabled", "account is disabled")
                if candidate["profile_status"] != "active":
                    raise OidcLoginError("profile_disabled", "profile is disabled")
                link_identity(con, candidate["id"], provider, subject,
                              email=email, email_verified=True, now=now_iso)
                account = candidate
                linked = True
        if account is None and settings.auto_create:
            if not allowed_to_provision(settings, userinfo):
                raise OidcLoginError("not_allowed",
                                     "login is not allowed by provisioning rules")
            local = email.split("@", 1)[0] if email else ""
            if not local:
                local = "user"
            username = unique_username(con, local)
            display = username
            email_for_account = email if verified else ""
            # create_account сам проверит уникальность и создаст профиль/стор-запись.
            created_account = create_account(
                con, username, None, email=email_for_account,
                display_name=display, profile_slug=None, provider=provider,
                subject=subject, now=now_iso)
            account = get_account(con, created_account["id"])
            identity = find_identity(con, provider, subject)
            if identity is not None:
                con.execute(
                    "UPDATE platform_identity SET email=?, email_verified=?, "
                    "last_login_at=? WHERE id=?",
                    (email if verified else "", 1 if verified else 0, now_iso,
                     int(identity["id"])))
                con.commit()
            created = True
            audit_event(con, "account_create", account_id=int(account["id"]),
                        actor_name=f"oidc:{provider}", provider=provider,
                        subject=username, detail="auto_provision", now=now_iso)
        if account is None:
            raise OidcLoginError(
                "not_provisioned",
                "no local account is linked to this identity")
    sync = sync_groups(con, account, provider, groups, now=now_iso)
    account = get_account(con, int(account["id"]))
    con.execute("UPDATE platform_account SET last_login_at=? WHERE id=?",
                (now_iso, int(account["id"])))
    con.commit()
    return {"account": account_dict(account), "created": created,
            "linked": linked, "sync": sync, "groups": list(groups)}
