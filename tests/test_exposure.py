"""Пустой токен на внешнем адресе — отказ стартовать, а не тихая открытая дверь.

`CONTEXTD_TOKEN=""` выключает проверку токена — это документированное поведение
для тестов. Проблема в том, что в бою окружение может оказаться без переменной
(опечатка в env-файле, забыли строку при переносе), и тогда служба молча
поднимается на `0.0.0.0:8090` и отдаёт всю память любому в сети. Тест держит
поведение: с пустым токеном внешний host — отказ, loopback и тесты — можно.
"""
import sys

import pytest

import contextd


def _argv(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "contextd:app", *args])


def test_empty_token_on_public_host_refuses(monkeypatch):
    monkeypatch.setattr(contextd, "TOKEN", "")
    _argv(monkeypatch, "--host", "0.0.0.0", "--port", "8090")
    with pytest.raises(RuntimeError) as exc:
        contextd._check_exposure()
    assert "токен" in str(exc.value).lower()


def test_empty_token_on_lan_ip_refuses(monkeypatch):
    monkeypatch.setattr(contextd, "TOKEN", "")
    _argv(monkeypatch, "--host", "192.168.88.161", "--port", "8090")
    with pytest.raises(RuntimeError):
        contextd._check_exposure()


def test_empty_token_on_loopback_is_allowed(monkeypatch):
    monkeypatch.setattr(contextd, "TOKEN", "")
    _argv(monkeypatch, "--host", "127.0.0.1", "--port", "8090")
    contextd._check_exposure()


def test_empty_token_without_host_flag_is_allowed(monkeypatch):
    """TestClient и `--port` без `--host` не слушают внешний адрес."""
    monkeypatch.setattr(contextd, "TOKEN", "")
    _argv(monkeypatch, "--port", "8090")
    contextd._check_exposure()


def test_token_set_on_public_host_is_allowed(monkeypatch):
    monkeypatch.setattr(contextd, "TOKEN", "x" * 32)
    _argv(monkeypatch, "--host", "0.0.0.0", "--port", "8090")
    contextd._check_exposure()


def test_host_equals_form_is_understood(monkeypatch):
    monkeypatch.setattr(contextd, "TOKEN", "")
    _argv(monkeypatch, "--host=0.0.0.0", "--port=8090")
    with pytest.raises(RuntimeError):
        contextd._check_exposure()
