"""Пустой токен на внешнем адресе — отказ стартовать, а не тихая открытая дверь.

`ANAMNESIS_TOKEN=""` выключает проверку токена — это документированное поведение
для тестов. Проблема в том, что в бою окружение может оказаться без переменной
(опечатка в env-файле, забыли строку при переносе), и тогда служба молча
поднимается на `0.0.0.0:8090` и отдаёт всю память любому в сети. Тест держит
поведение: с пустым токеном внешний host — отказ, loopback и тесты — можно.
"""
import sys

import pytest

import anamnesis


def _argv(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "anamnesis:app", *args])


def test_empty_token_on_public_host_refuses(monkeypatch):
    monkeypatch.setattr(anamnesis, "TOKEN", "")
    _argv(monkeypatch, "--host", "0.0.0.0", "--port", "8090")
    with pytest.raises(RuntimeError) as exc:
        anamnesis._check_exposure()
    assert "токен" in str(exc.value).lower()


def test_empty_token_on_lan_ip_refuses(monkeypatch):
    monkeypatch.setattr(anamnesis, "TOKEN", "")
    _argv(monkeypatch, "--host", "192.0.2.10", "--port", "8090")
    with pytest.raises(RuntimeError):
        anamnesis._check_exposure()


def test_empty_token_on_loopback_is_allowed(monkeypatch):
    monkeypatch.setattr(anamnesis, "TOKEN", "")
    _argv(monkeypatch, "--host", "127.0.0.1", "--port", "8090")
    anamnesis._check_exposure()


def test_empty_token_without_host_flag_is_allowed(monkeypatch):
    """TestClient и `--port` без `--host` не слушают внешний адрес."""
    monkeypatch.setattr(anamnesis, "TOKEN", "")
    _argv(monkeypatch, "--port", "8090")
    anamnesis._check_exposure()


def test_token_set_on_public_host_is_allowed(monkeypatch):
    monkeypatch.setattr(anamnesis, "TOKEN", "x" * 32)
    _argv(monkeypatch, "--host", "0.0.0.0", "--port", "8090")
    anamnesis._check_exposure()


def test_host_equals_form_is_understood(monkeypatch):
    monkeypatch.setattr(anamnesis, "TOKEN", "")
    _argv(monkeypatch, "--host=0.0.0.0", "--port=8090")
    with pytest.raises(RuntimeError):
        anamnesis._check_exposure()
