"""Пустой токен — только с явным ANAMNESIS_ALLOW_INSECURE=1.

Раньше пустой ANAMNESIS_TOKEN молча открывал полный доступ к default
(с оговоркой про внешний host). Теперь без токена сервис не стартует, пока
не включён явный флаг; в тестах он задан в conftest. С токеном поведение
прежнее.
"""
import logging
import sys

import pytest

import anamnesis


def _argv(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "anamnesis:app", *args])


def test_empty_token_on_public_host_refuses(monkeypatch):
    monkeypatch.setattr(anamnesis, "TOKEN", "")
    monkeypatch.setattr(anamnesis, "ALLOW_INSECURE", False)
    _argv(monkeypatch, "--host", "0.0.0.0", "--port", "8090")
    with pytest.raises(RuntimeError) as exc:
        anamnesis._check_exposure()
    assert "ANAMNESIS_ALLOW_INSECURE" in str(exc.value)


def test_empty_token_on_loopback_also_refuses_without_flag(monkeypatch):
    monkeypatch.setattr(anamnesis, "TOKEN", "")
    monkeypatch.setattr(anamnesis, "ALLOW_INSECURE", False)
    _argv(monkeypatch, "--host", "127.0.0.1", "--port", "8090")
    with pytest.raises(RuntimeError):
        anamnesis._check_exposure()


def test_empty_token_without_host_flag_also_refuses(monkeypatch):
    monkeypatch.setattr(anamnesis, "TOKEN", "")
    monkeypatch.setattr(anamnesis, "ALLOW_INSECURE", False)
    _argv(monkeypatch, "--port", "8090")
    with pytest.raises(RuntimeError):
        anamnesis._check_exposure()


def test_empty_token_with_explicit_flag_is_allowed(monkeypatch, caplog):
    monkeypatch.setattr(anamnesis, "TOKEN", "")
    monkeypatch.setattr(anamnesis, "ALLOW_INSECURE", True)
    _argv(monkeypatch, "--host", "0.0.0.0", "--port", "8090")
    with caplog.at_level(logging.WARNING, logger="anamnesis"):
        anamnesis._check_exposure()
    assert any("ALLOW_INSECURE" in r.getMessage() for r in caplog.records)


def test_token_set_on_public_host_is_allowed(monkeypatch):
    monkeypatch.setattr(anamnesis, "TOKEN", "x" * 32)
    monkeypatch.setattr(anamnesis, "ALLOW_INSECURE", False)
    _argv(monkeypatch, "--host", "0.0.0.0", "--port", "8090")
    anamnesis._check_exposure()


def test_empty_token_without_flag_rejects_requests(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "ALLOW_INSECURE", False)
    assert client.get("/stats").status_code == 401
