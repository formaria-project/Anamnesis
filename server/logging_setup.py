"""Настройка журналирования Anamnesis.

Один обработчик на корневой логгер ``anamnesis`` пишет строки в stderr.
В каждой строке есть идентификатор запроса из :mod:`contextvars`; HTTP-
middleware кладёт его туда на время обработки.  Фоновые задачи наследуют
контекст, поэтому их сообщения тоже получают идентификатор, если запущены
внутри запроса.

Формат намеренно простой и не зависит от сторонних библиотек:
``2026-01-01T00:00:00Z INFO anamnesis [request-id] message``.
"""
from __future__ import annotations

import contextvars
import logging
import os
import re
import secrets
import sys
import time

REQUEST_ID_HEADER = "X-Request-ID"
REQUEST_ID = contextvars.ContextVar("anamnesis_request_id", default="-")

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"
_DATE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def request_id_from_header(value: str | None) -> str:
    """Вернуть безопасный id из заголовка или сгенерировать новый.

    Принимаем только короткие латинские буквы, цифры, точку, дефис и
    подчёркивание.  Это защищает журнал от переводов строк и мусорных
    многокилобайтных значений, которые клиент мог прислать в X-Request-ID.
    """
    text = (value or "").strip()
    if text and _REQUEST_ID_RE.fullmatch(text):
        return text
    return secrets.token_hex(8)


def get_request_id() -> str:
    return REQUEST_ID.get() or "-"


def configure_logging(level: str | int | None = None) -> logging.Logger:
    """Идемпотентно настроить логгер ``anamnesis`` и вернуть его.

    Уровень берётся из аргумента или ``ANAMNESIS_LOG_LEVEL`` (INFO по
    умолчанию).  Прежние обработчики, добавленные этой функцией, не
    дублируются при повторном вызове.
    """
    logger = logging.getLogger("anamnesis")
    if level is None:
        raw = os.environ.get("ANAMNESIS_LOG_LEVEL", "INFO").strip()
        if raw.isdigit():
            numeric = int(raw)
            level = numeric if numeric in (10, 20, 30, 40, 50) else logging.INFO
        else:
            level = getattr(logging, raw.upper(), logging.INFO)
    logger.setLevel(level)

    for handler in logger.handlers:
        if getattr(handler, "_anamnesis_handler", False):
            handler.setLevel(level)
            return logger

    handler = logging.StreamHandler(sys.stderr)
    handler._anamnesis_handler = True  # type: ignore[attr-defined]
    handler.setLevel(level)
    handler.addFilter(_RequestIdFilter())
    formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    # Не отключаем propagation: тесты и встраивающие приложения могут
    # слушать корневой логгер.  В обычном uvicorn на корне обработчика нет.
    logger.propagate = True
    return logger


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "request_id", ""):
            record.request_id = REQUEST_ID.get() or "-"
        return True


LOG = configure_logging()
