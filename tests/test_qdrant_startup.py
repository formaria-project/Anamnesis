"""Стартовая проверка Qdrant: «недоступен» и «пустой» — разные вещи.

Прод две недели держал `qdrant:false` при живом контейнере и заданном URL:
`PUT /collections/<name>` к уже существующей коллекции отвечает 409, а код
считал всё, что не 2xx, отказом. Обратная ошибка тоже возможна — включить
поиск по коллекции, где 25 точек вместо 29 015.
"""

import httpx
import pytest

import contextd


class _Resp:
    def __init__(self, code: int, body: dict | None = None):
        self.status_code = code
        self._body = body or {}

    def json(self):
        return self._body


class _Client:
    """httpx.Client подменяется целиком: сеть в тестах не нужна."""

    def __init__(self, get: _Resp, put: _Resp | None = None):
        self._get = get
        self._put = put
        self.calls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kw):
        self.calls.append(("GET", url))
        return self._get

    def put(self, url, **kw):
        self.calls.append(("PUT", url))
        return self._put or _Resp(201)


@pytest.fixture
def qdrant(monkeypatch):
    monkeypatch.setattr(contextd, "QDRANT_URL", "http://qdrant:6333")
    monkeypatch.setattr(contextd, "QCOLL", "contextd")

    def install(client: _Client) -> _Client:
        monkeypatch.setattr(contextd.httpx, "Client", lambda *a, **k: client)
        return client

    return install


def test_existing_filled_collection_is_available(qdrant):
    qdrant(_Client(_Resp(200, {"result": {"points_count": 5000}})))
    assert contextd._ensure_qdrant() is True


def test_existing_empty_collection_is_refused(qdrant):
    # 25 точек на проде: поиск переключился бы на них и рухнул.
    qdrant(_Client(_Resp(200, {"result": {"points_count": 25}})))
    assert contextd._ensure_qdrant() is False


def test_put_conflict_means_available_not_broken(qdrant):
    # GET 404 (коллекции нет) → PUT 409 (создана параллельно) → доступна.
    qdrant(_Client(_Resp(404), _Resp(409)))
    assert contextd._ensure_qdrant() is True


def test_json_without_result_does_not_crash(qdrant):
    qdrant(_Client(_Resp(200, {"unexpected": True})))
    assert contextd._ensure_qdrant() is False


def test_network_error_is_false(monkeypatch):
    monkeypatch.setattr(contextd, "QDRANT_URL", "http://qdrant:6333")

    class Boom:
        def __init__(self, *a, **k):
            raise httpx.ConnectError("нет связи")

    monkeypatch.setattr(contextd.httpx, "Client", Boom)
    assert contextd._ensure_qdrant() is False


def test_no_url_skips_network(monkeypatch):
    monkeypatch.setattr(contextd, "QDRANT_URL", "")

    class Boom:
        def __init__(self, *a, **k):
            raise AssertionError("без URL сеть трогать нельзя")

    monkeypatch.setattr(contextd.httpx, "Client", Boom)
    assert contextd._ensure_qdrant() is False
