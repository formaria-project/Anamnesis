"""Логи с request id: заголовок, контекст и запись ошибок."""
import logging
import re

import anamnesis
from logging_setup import REQUEST_ID_HEADER, request_id_from_header


def test_request_id_from_header_accepts_safe_and_replaces_bad():
    assert request_id_from_header("req-42_ok") == "req-42_ok"
    for bad in ("", " ", "bad id", "x" * 65, "id:with:colons", "../etc"):
        generated = request_id_from_header(bad)
        assert re.fullmatch(r"[0-9a-f]{16}", generated), generated


def test_request_id_echoed_and_logged(client, caplog):
    with caplog.at_level(logging.INFO, logger="anamnesis"):
        r = client.get("/stats", headers={REQUEST_ID_HEADER: "req-abc-123"})
    assert r.status_code == 200
    assert r.headers[REQUEST_ID_HEADER] == "req-abc-123"
    records = [rec for rec in caplog.records
               if "http GET /stats" in rec.getMessage()]
    assert records, "итоговая строка запроса должна попасть в журнал"
    assert getattr(records[-1], "request_id", None) == "req-abc-123"


def test_bad_request_id_is_replaced(client):
    r = client.get("/stats", headers={REQUEST_ID_HEADER: "bad id"})
    rid = r.headers[REQUEST_ID_HEADER]
    assert rid != "bad id"
    assert re.fullmatch(r"[0-9a-f]{16}", rid)


def test_request_id_present_on_error_response(client):
    r = client.get("/no-such-endpoint", headers={REQUEST_ID_HEADER: "req-404"})
    assert r.status_code == 404
    assert r.headers[REQUEST_ID_HEADER] == "req-404"


def test_unhandled_error_is_logged_with_request_id(client, monkeypatch, caplog):
    def boom():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(anamnesis, "_conn", boom)
    with caplog.at_level(logging.INFO, logger="anamnesis"):
        r = client.get("/stats", headers={REQUEST_ID_HEADER: "req-err"})
    assert r.status_code == 500
    assert r.json()["request_id"] == "req-err"
    assert r.headers[REQUEST_ID_HEADER] == "req-err"
    errors = [rec for rec in caplog.records
              if rec.levelno >= logging.ERROR
              and "http GET /stats failed" in rec.getMessage()]
    assert errors
    assert getattr(errors[0], "request_id", None) == "req-err"
    assert errors[0].exc_info is not None


def test_configure_logging_is_idempotent():
    before = [h for h in anamnesis.LOG.handlers
              if getattr(h, "_anamnesis_handler", False)]
    anamnesis.configure_logging()
    after = [h for h in anamnesis.LOG.handlers
             if getattr(h, "_anamnesis_handler", False)]
    assert len(before) == len(after) == 1
