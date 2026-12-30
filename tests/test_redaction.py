"""Маскирование секретов в тексте фактов."""
import pytest

from redaction import REDACTED, redact_secrets


@pytest.mark.parametrize("secret", [
    "ghp_" + "a" * 36,
    "github_pat_" + "A" * 40,
    "glpat-" + "a" * 24,
    "sk-proj-" + "a" * 40,
    "sk_live_" + "a" * 24,
    "xoxb-1234567890-abcdefghij",
    "xapp-" + "a" * 30,
    "AKIA" + "ABCDEFGHIJKLMNOP",
    "AIza" + "a" * 35,
    "ya29." + "a" * 30,
    "npm_" + "a" * 36,
    "pypi-" + "a" * 30,
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl",
    "123456789:" + "A" * 35,
    "https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXX",
    "https://discord.com/api/webhooks/123456789/" + "a" * 40,
])
def test_known_token_formats_are_masked(secret):
    out = redact_secrets(f"значение {secret} найдено")
    assert secret not in out
    assert REDACTED in out
    assert out.startswith("значение ") and out.endswith(" найдено")


def test_private_key_block_is_masked():
    key = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEpAIBAAKCAQEA1234567890abcdef\n"
        "-----END RSA PRIVATE KEY-----"
    )
    out = redact_secrets("old key:\n" + key + "\nrotate it")
    assert "PRIVATE KEY" not in out
    assert "MIIEpAIBAAKCAQEA" not in out
    assert REDACTED in out
    assert "rotate it" in out


def test_dsn_password_is_masked_but_host_stays():
    out = redact_secrets("postgresql://app:S3cretPass!@db.example:5432/prod")
    assert "S3cretPass!" not in out
    assert out == f"postgresql://app:{REDACTED}@db.example:5432/prod"


def test_url_password_with_raw_at_sign_is_fully_masked():
    out = redact_secrets(
        "DSN postgresql://app:p@ssw0rd@db.internal:5432/app ready")
    assert "p@ssw0rd" not in out
    assert "postgresql://app:[REDACTED]@db.internal:5432/app" in out


@pytest.mark.parametrize("text, secret", [
    ("password=hunter2", "hunter2"),
    ("DB_PASSWORD=correcthorsebatterystaple", "correcthorsebatterystaple"),
    ("ANAMNESIS_TOKEN=verysecretvalue123", "verysecretvalue123"),
    ('{"client_secret": "topsecretvalue"}', "topsecretvalue"),
    ("api_key='abcdefghijklmnop'", "abcdefghijklmnop"),
    ("Authorization: Bearer opaqueToken0123456789abcdef", "opaqueToken0123456789abcdef"),
])
def test_key_value_and_auth_headers_are_masked(text, secret):
    out = redact_secrets(text)
    assert secret not in out
    assert REDACTED in out


def test_ordinary_text_is_not_changed():
    for text in (
        "token bucket рассчитан на 300 запросов",
        "password: required",
        "Секретный код подтверждения 123456",
        "SELECT 10 % 3, version=1.2.3",
        "short sk-abc and AKIA123",
    ):
        assert redact_secrets(text) == text


def test_redaction_is_idempotent():
    once = redact_secrets(
        'deploy ghp_' + "a" * 36 + " password=hunter2")
    assert redact_secrets(once) == once


def test_empty_text():
    assert redact_secrets("") == ""
