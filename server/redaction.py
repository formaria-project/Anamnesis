"""Маскирование высокоуверенных секретов в тексте памяти.

Фильтр не претендует на роль DLP: он убирает то, что почти наверняка
является учётными данными (приватные ключи, известные форматы токенов,
пароли в DSN/URL и присваивания ``password=...``), чтобы они не осели в
фактах, истории версий, очереди ingest и результатах поиска.  Обычные
числа, коды подтверждения и короткие слова не трогаются.
"""
from __future__ import annotations

import re

REDACTED = "[REDACTED]"

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?"
    r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
    re.DOTALL,
)

_URL_CREDENTIALS_RE = re.compile(
    # Пароль может содержать «@» (частая ошибка в DSN); берём всё до
    # последнего «@» в пределах authority, но не заходим в путь/query.
    r"\b([A-Za-z][A-Za-z0-9+.-]*://)([^\s/:@]+):([^\s/?#]+)@")

_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*)(bearer|basic|token)\s+([^\s\"']+)")

_STANDALONE_AUTH_RE = re.compile(
    r"(?i)\b(bearer|basic)\s+([A-Za-z0-9._~+/-]{20,}=*)")

# Ключ может быть частью имени переменной: ANAMNESIS_TOKEN, db_password,
# aws_secret_access_key, client_secret, api-key и т.п.
_KEY = (
    r"[A-Za-z0-9_]*(?:"
    r"aws[_-]?secret[_-]?access[_-]?key|secret[_-]?access[_-]?key|"
    r"password|passwd|pwd|passphrase|secret|token|"
    r"api[_-]?key|apikey|access[_-]?key|private[_-]?key|"
    r"client[_-]?secret|authorization"
    r")\b"
)
_KV_QUOTED_RE = re.compile(
    r"(?ix)"
    r"(?P<opening>[\"']?)"
    r"(?P<key>" + _KEY + r")"
    r"(?P=opening)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<quote>[\"'])"
    r"(?P<value>[^\"'\r\n]+)"
    r"(?P=quote)"
)
_KV_UNQUOTED_RE = re.compile(
    r"(?i)\b(?P<key>" + _KEY + r")(?P<sep>\s*[:=]\s*)"
    r"(?P<value>[^\s\"'&,;]{6,})"
)

_TOKEN_PATTERNS = [
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bxapp-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
    re.compile(r"\bpypi-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+"),
    re.compile(r"https://(?:discord|discordapp)\.com/api/webhooks/[A-Za-z0-9/_-]+"),
]

_PLACEHOLDER_WORDS = {
    "required", "optional", "empty", "none", "null", "true", "false",
    "unset", "default", "example", "placeholder", "redacted",
}


def _mask_url_credentials(match: re.Match) -> str:
    return f"{match.group(1)}{match.group(2)}:{REDACTED}@"


def _mask_auth_header(match: re.Match) -> str:
    return f"{match.group(1)}{match.group(2)} {REDACTED}"


def _mask_standalone_auth(match: re.Match) -> str:
    return f"{match.group(1)} {REDACTED}"


def _looks_like_placeholder(value: str) -> bool:
    low = value.strip().strip("\"'").lower()
    if not low:
        return True
    if low.startswith(("[redacted", "<", "${", "$(")) and (
            low.endswith(">") or low.startswith(("[redacted", "${", "$("))):
        return True
    if low in _PLACEHOLDER_WORDS:
        return True
    if set(low) <= set("*xX._-"):
        return True
    return False


def _mask_kv_quoted(match: re.Match) -> str:
    value = match.group("value")
    if _looks_like_placeholder(value):
        return match.group(0)
    quote = match.group("quote")
    return (f"{match.group('opening')}{match.group('key')}"
            f"{match.group('opening')}{match.group('sep')}"
            f"{quote}{REDACTED}{quote}")


def _mask_kv_unquoted(match: re.Match) -> str:
    value = match.group("value")
    if _looks_like_placeholder(value):
        return match.group(0)
    # Голое слово после «token:» часто оказывается обычной речью.  Считаем
    # секретом значение с цифрой/символом или достаточно длинный пароль.
    if (value.isalpha() and len(value) < 12) or len(value) < 6:
        return match.group(0)
    return f"{match.group('key')}{match.group('sep')}{REDACTED}"


def redact_secrets(text: str) -> str:
    """Вернуть текст с замаскированными секретами (идемпотентно)."""
    if not text:
        return text
    out = _PRIVATE_KEY_RE.sub(REDACTED, text)
    out = _URL_CREDENTIALS_RE.sub(_mask_url_credentials, out)
    out = _AUTH_HEADER_RE.sub(_mask_auth_header, out)
    out = _STANDALONE_AUTH_RE.sub(_mask_standalone_auth, out)
    out = _KV_QUOTED_RE.sub(_mask_kv_quoted, out)
    out = _KV_UNQUOTED_RE.sub(_mask_kv_unquoted, out)
    for pattern in _TOKEN_PATTERNS:
        out = pattern.sub(REDACTED, out)
    return out
