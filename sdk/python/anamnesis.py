"""Минималистичный Python SDK для HTTP API Anamnesis (contextd).

Без внешних зависимостей: только стандартная библиотека Python 3.10+.

Подключение (файл лежит в ``sdk/python/anamnesis.py``)::

    import sys
    sys.path.insert(0, "sdk/python")
    from anamnesis import AnamnesisClient, AnamnesisError

    client = AnamnesisClient("http://127.0.0.1:8090", token="...")
    client.remember("PF450 тянет одну карту ~180 Вт", topic="infra/power",
                    kind="constraint")
    print(client.context(budget=800))
    print(client.recall("карта", limit=5)["context"])

Аутентификация: заголовки ``X-Context-Token`` и ``Authorization: Bearer``
(сервер понимает любой из них). Токен не попадает в ``repr`` клиента,
в текст исключений и в ``payload`` ошибок.

Для тестов и нестандартных транспортов можно передать
``transport(method, url, headers, body_bytes_or_None, timeout) ->
(status:int, headers:dict, body:bytes)``; по умолчанию используется
``urllib.request``. ``timeout`` в секундах; сетевые ошибки и таймауты
поднимаются как ``AnamnesisError(None, ...)``, ошибки HTTP — как
``AnamnesisError(status, message, payload)``.
"""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any, Callable, Optional

__all__ = ["AnamnesisClient", "AnamnesisError"]

DEFAULT_TIMEOUT = 30
DEFAULT_USER_AGENT = "anamnesis-python-sdk/1.0"

_NOTHING = object()


class AnamnesisError(Exception):
    """Ошибка обращения к Anamnesis.

    Атрибуты:
        status: HTTP-статус (int) либо ``None`` для сетевой ошибки/таймаута.
        message: описание ошибки без токена.
        payload: разобранное тело ответа (dict/list/str) либо ``None``.

    ``str(exc)`` имеет вид ``"HTTP 404: no such fact"``; для сетевых ошибок
    префикс ``HTTP`` не добавляется.
    """

    def __init__(self, status: Optional[int], message: str, payload: Any = None):
        self.status = status
        self.message = str(message)
        self.payload = payload
        text = f"HTTP {status}: {self.message}" if status is not None else self.message
        super().__init__(text)


def _scrub(value: Any, secret: str) -> Any:
    """Рекурсивно заменить секрет на ``***`` в строках/ключах/значениях."""
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "***")
    if isinstance(value, list):
        return [_scrub(item, secret) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub(item, secret) for item in value)
    if isinstance(value, dict):
        return {
            (_scrub(key, secret) if isinstance(key, str) else key): _scrub(item, secret)
            for key, item in value.items()
        }
    return value


def _shorten(text: str, limit: int = 500) -> str:
    text = str(text).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _quote_segment(value: Any) -> str:
    """Экранировать значение для подстановки в сегмент пути URL."""
    return urllib.parse.quote(str(value), safe="")


def _encode_params(params: Optional[Mapping[str, Any]]) -> str:
    """Собрать query string: ``None`` пропускается, bool -> ``true``/``false``."""
    if not params:
        return ""
    pairs: list[tuple[str, str]] = []
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            for item in value:
                if item is None:
                    continue
                pairs.append((str(key), "true" if item is True else
                              "false" if item is False else str(item)))
        elif value is True:
            pairs.append((str(key), "true"))
        elif value is False:
            pairs.append((str(key), "false"))
        else:
            pairs.append((str(key), str(value)))
    return urllib.parse.urlencode(pairs)


def _try_parse_json(raw_text: str) -> tuple[bool, Any]:
    if not raw_text.strip():
        return True, None
    try:
        return True, json.loads(raw_text)
    except ValueError:
        return False, None


def _error_message(status: int, payload: Any, raw_text: str) -> str:
    """Аккуратно достать текст ошибки FastAPI (``detail``) или запасной вариант."""
    detail: Any = _NOTHING
    if isinstance(payload, dict):
        for key in ("detail", "error", "message"):
            if key in payload and payload[key] is not None:
                detail = payload[key]
                break
    if detail is not _NOTHING:
        if isinstance(detail, str):
            message = detail.strip()
        else:
            try:
                message = json.dumps(detail, ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                message = str(detail)
            message = message.strip()
        if message:
            return _shorten(message, 1000)
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    if text:
        return _shorten(text, 500)
    return http.client.responses.get(status, "request failed")


class AnamnesisClient:
    """Клиент HTTP API Anamnesis.

    Аргументы:
        base_url: адрес сервера, например ``http://127.0.0.1:8090``;
            завершающий ``/`` отбрасывается.
        token: токен (пустая строка — запросы без аутентификации, например
            к публичному ``/health``).
        timeout: таймаут одного запроса в секундах.
        transport: необязательный вызываемый объект
            ``(method, url, headers, body, timeout) -> (status, headers, body)``.
        user_agent: значение заголовка ``User-Agent``.
    """

    def __init__(
        self,
        base_url: str,
        token: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        transport: Optional[Callable[..., tuple[int, Any, Any]]] = None,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        if transport is not None and not callable(transport):
            raise TypeError("transport must be callable or None")
        self.base_url = base_url.strip().rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        self.user_agent = user_agent or ""
        self._transport = transport or self._urllib_transport

    # --- служебное ---------------------------------------------------------

    def __repr__(self) -> str:
        token = "'***'" if self.token else "''"
        return (f"AnamnesisClient(base_url={self.base_url!r}, token={token}, "
                f"timeout={self.timeout!r})")

    def _scrub(self, value: Any) -> Any:
        return _scrub(value, self.token)

    def _network_error(self, exc: BaseException) -> AnamnesisError:
        """Преобразовать сетевую ошибку/таймаут в AnamnesisError(None, ...)."""
        timeout_message = f"request timed out after {self.timeout}s"
        if isinstance(exc, urllib.error.URLError):
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                return AnamnesisError(None, self._scrub(timeout_message))
            text = str(reason if reason is not None else exc).strip()
            message = f"connection failed: {type(exc).__name__}"
            if text:
                message += f": {text}"
            return AnamnesisError(None, self._scrub(message))
        if isinstance(exc, (TimeoutError, socket.timeout)):
            return AnamnesisError(None, self._scrub(timeout_message))
        kind = "connection failed" if isinstance(exc, OSError) else "request failed"
        text = str(exc).strip()
        message = f"{kind}: {type(exc).__name__}"
        if text:
            message += f": {text}"
        return AnamnesisError(None, self._scrub(message))

    def _headers(self, has_body: bool) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.user_agent:
            headers["User-Agent"] = self.user_agent
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
            headers["X-Context-Token"] = self.token
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _build_url(self, path: str, params: Optional[Mapping[str, Any]] = None) -> str:
        url = self.base_url + path
        query = _encode_params(params)
        if query:
            url += ("&" if "?" in url else "?") + query
        return url

    def _urllib_transport(self, method: str, url: str, headers: dict[str, str],
                          body: Optional[bytes], timeout: Any) -> tuple[int, dict[str, Any], bytes]:
        """Транспорт по умолчанию: urllib.request без зависимостей.

        HTTPError не пробрасывается: он возвращается как обычный ответ, чтобы
        ``_request`` единообразно разобрал ``detail`` и payload.
        """
        request = urllib.request.Request(url, data=body, headers=dict(headers),
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                response_headers = (dict(response.headers.items())
                                    if response.headers is not None else {})
                return int(status), response_headers, response.read()
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
            except Exception:  # тело ошибки может быть недоступно
                raw = b""
            response_headers = (dict(exc.headers.items())
                                if exc.headers is not None else {})
            return int(exc.code), response_headers, raw

    def _request(self, method: str, path: str, params: Optional[Mapping[str, Any]] = None,
                 body: Any = None) -> Any:
        method = method.upper()
        url = self._build_url(path, params)
        headers = self._headers(body is not None)
        payload: Optional[bytes] = None
        if body is not None:
            try:
                payload = json.dumps(body, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise AnamnesisError(
                    None, f"cannot encode request body as JSON: {exc}") from None
        try:
            status, _response_headers, raw = self._transport(
                method, url, headers, payload, self.timeout)
        except AnamnesisError:
            raise
        except Exception as exc:  # сеть, таймаут, ошибка кастомного транспорта
            raise self._network_error(exc) from None

        try:
            status_code = int(status)
        except (TypeError, ValueError):
            raise AnamnesisError(None, "transport returned an invalid HTTP status") from None

        if raw is None:
            raw_text = ""
        elif isinstance(raw, (bytes, bytearray)):
            raw_text = bytes(raw).decode("utf-8", errors="replace")
        elif isinstance(raw, str):
            raw_text = raw
        else:
            raw_text = str(raw)

        if not (200 <= status_code < 300):
            parsed_ok, parsed = _try_parse_json(raw_text)
            message = _error_message(status_code, parsed if parsed_ok else None, raw_text)
            message = self._scrub(message) or http.client.responses.get(
                status_code, "request failed")
            if parsed_ok and parsed is not None:
                error_payload: Any = parsed
            else:
                error_payload = raw_text.strip()[:4000] or None
            raise AnamnesisError(status_code, message, self._scrub(error_payload))

        text = raw_text.strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            raise AnamnesisError(
                None, "invalid JSON response from server",
                self._scrub(text[:500])) from None

    # --- память ------------------------------------------------------------

    def health(self) -> Any:
        """GET /health — публичная проверка состояния (без токена на сервере)."""
        return self._request("GET", "/health")

    def remember(self, text: str, topic: str = "general", kind: str = "fact",
                 tags: str = "", source: str = "sdk", pinned: bool = False,
                 **extra: Any) -> Any:
        """POST /remember. Дополнительные поля API передаются через ``**extra``
        (``priority``, ``ttl_days``, ``expires_at``, ``source_path``, ...).
        """
        body: dict[str, Any] = {
            "text": text,
            "topic": topic,
            "kind": kind,
            "tags": tags,
            "source": source,
            "pinned": pinned,
        }
        for key, value in extra.items():
            if value is not None:
                body[key] = value
        return self._request("POST", "/remember", body=body)

    def remember_bulk(self, items: Any) -> Any:
        """POST /remember_bulk: ``items`` — список словарей в формате RememberIn."""
        normalized: list[dict[str, Any]] = []
        if isinstance(items, (str, bytes, Mapping)) or not hasattr(items, "__iter__"):
            raise TypeError("items must be an iterable of mappings, e.g. [{'text': '...'}]")
        for index, item in enumerate(items):
            if not isinstance(item, Mapping):
                raise TypeError(
                    f"items[{index}] must be a mapping, got {type(item).__name__}")
            normalized.append(dict(item))
        return self._request("POST", "/remember_bulk", body={"items": normalized})

    def recall(self, query: str = "", **params: Any) -> Any:
        """GET /recall: ``query`` -> ``q``; остальные параметры (``limit``,
        ``budget``, ``as_of``, ...) передаются как есть; ``None`` пропускается.
        """
        query_params: dict[str, Any] = {"q": query}
        query_params.update(params)
        return self._request("GET", "/recall", params=query_params)

    def context_response(self, budget: Optional[int] = 800) -> dict[str, Any]:
        """GET /context — полный ответ словарём (``context`` и метаданные)."""
        return self._request("GET", "/context", params={"budget": budget})

    def context(self, budget: Optional[int] = 800) -> str:
        """GET /context — только строка ``context`` (пустая, если её нет)."""
        data = self.context_response(budget=budget)
        value = data.get("context", "") if isinstance(data, Mapping) else ""
        if value is None:
            return ""
        return value if isinstance(value, str) else str(value)

    def forget(self, id: Optional[int] = None, topic: Optional[str] = None) -> Any:
        """DELETE /forget?id=... | ?topic=...; что именно удалять, решает сервер."""
        return self._request("DELETE", "/forget", params={"id": id, "topic": topic})

    def stats(self) -> Any:
        """GET /stats — сводка по фактам и темам."""
        return self._request("GET", "/stats")

    # --- граф --------------------------------------------------------------

    def graph_search(self, query: str, limit: int = 20, kind: Optional[str] = None) -> Any:
        """GET /graph/search?q=&limit=[&kind=]."""
        return self._request("GET", "/graph/search",
                             params={"q": query, "limit": limit, "kind": kind})

    def graph_node(self, node_id: Any) -> Any:
        """GET /graph/node/{id}."""
        return self._request("GET", f"/graph/node/{_quote_segment(node_id)}")

    def graph_neighbors(self, node_id: Any, hops: int = 1, limit: int = 50,
                        directed: bool = False,
                        relation: Optional[str] = None) -> Any:
        """GET /graph/neighbors?id=&hops=&limit=&directed=[&relation=]."""
        return self._request("GET", "/graph/neighbors", params={
            "id": node_id, "hops": hops, "limit": limit,
            "directed": bool(directed), "relation": relation,
        })

    def graph_path(self, src: Any, dst: Any, max_hops: int = 4,
                   directed: bool = False, relation: Optional[str] = None) -> Any:
        """GET /graph/path?src=&dst=&max_hops=&directed=[&relation=]."""
        return self._request("GET", "/graph/path", params={
            "src": src, "dst": dst, "max_hops": max_hops,
            "directed": bool(directed), "relation": relation,
        })

    def graph_facts(self, node_id: Any, limit: int = 50,
                    include_invalid: Optional[bool] = None) -> Any:
        """GET /graph/facts?id=&limit=[&include_invalid=]."""
        return self._request("GET", "/graph/facts", params={
            "id": node_id, "limit": limit, "include_invalid": include_invalid,
        })

    def graph_stats(self) -> Any:
        """GET /graph/stats."""
        return self._request("GET", "/graph/stats")

    def conflicts(self, status: Optional[str] = "open", limit: int = 20) -> Any:
        """GET /conflicts?status=&limit= (``status=None`` — без фильтра)."""
        return self._request("GET", "/conflicts",
                             params={"status": status, "limit": limit})

    # --- код ---------------------------------------------------------------

    def code_index(self, repo: str, files: Any, prune: bool = False,
                   force: bool = False) -> Any:
        """POST /code/index: ``files`` — список ``{"path": ..., "text": ...}``."""
        if isinstance(files, (str, bytes, Mapping)) or not hasattr(files, "__iter__"):
            raise TypeError("files must be an iterable of mappings, e.g. [{'path': 'a.py', 'text': '...'}]")
        normalized: list[dict[str, Any]] = []
        for index, item in enumerate(files):
            if not isinstance(item, Mapping):
                raise TypeError(
                    f"files[{index}] must be a mapping, got {type(item).__name__}")
            normalized.append(dict(item))
        body: dict[str, Any] = {
            "repo": repo,
            "files": normalized,
            "prune": bool(prune),
        }
        if force:
            # force — необязательное поле: не шлём его, когда оно false.
            body["force"] = True
        return self._request("POST", "/code/index", body=body)

    def code_repos(self) -> Any:
        """GET /code/repos."""
        return self._request("GET", "/code/repos")

    def code_status(self) -> Any:
        """GET /code/status."""
        return self._request("GET", "/code/status")

    def code_outline(self, repo: str, path: Optional[str] = None) -> Any:
        """GET /code/outline?repo=&path=."""
        return self._request("GET", "/code/outline",
                             params={"repo": repo, "path": path})

    def code_search(self, repo: str, query: str, kind: Optional[str] = None,
                    limit: int = 20) -> Any:
        """GET /code/search?repo=&q=&kind=&limit=."""
        return self._request("GET", "/code/search", params={
            "repo": repo, "q": query, "kind": kind, "limit": limit,
        })

    def code_definition(self, repo: str, name: str, path: Optional[str] = None,
                        limit: int = 10) -> Any:
        """GET /code/definition?repo=&name=&path=&limit=."""
        return self._request("GET", "/code/definition", params={
            "repo": repo, "name": name, "path": path, "limit": limit,
        })

    def code_references(self, repo: str, name: Optional[str] = None,
                        symbol_id: Optional[Any] = None, path: Optional[str] = None,
                        limit: int = 50) -> Any:
        """GET /code/references?repo=&symbol_id=&name=&path=&limit=."""
        return self._request("GET", "/code/references", params={
            "repo": repo, "symbol_id": symbol_id, "name": name,
            "path": path, "limit": limit,
        })

    def code_callgraph(self, repo: str, symbol: str, path: Optional[str] = None,
                       direction: str = "both", depth: int = 2) -> Any:
        """GET /code/callgraph?repo=&symbol=&path=&direction=&depth=."""
        return self._request("GET", "/code/callgraph", params={
            "repo": repo, "symbol": symbol, "path": path,
            "direction": direction, "depth": depth,
        })

    def code_impact(self, repo: str, symbol: str, path: Optional[str] = None,
                    depth: int = 2, limit: int = 100) -> Any:
        """GET /code/impact?repo=&symbol=&path=&depth=&limit=."""
        return self._request("GET", "/code/impact", params={
            "repo": repo, "symbol": symbol, "path": path,
            "depth": depth, "limit": limit,
        })

    def code_context(self, repo: str, query: str, budget: int = 800) -> Any:
        """GET /code/context?repo=&q=&budget=."""
        return self._request("GET", "/code/context", params={
            "repo": repo, "q": query, "budget": budget,
        })

    def code_delete_repo(self, name: str) -> Any:
        """DELETE /code/repo?name= — удалить индекс репозитория."""
        return self._request("DELETE", "/code/repo", params={"name": name})

    # --- платформа ---------------------------------------------------------

    def whoami(self) -> Any:
        """GET /platform/whoami."""
        return self._request("GET", "/platform/whoami")

    def list_tenants(self) -> Any:
        """GET /platform/tenants."""
        return self._request("GET", "/platform/tenants")

    def create_tenant(self, slug: str, name: str = "") -> Any:
        """POST /platform/tenants {slug, name?}."""
        body: dict[str, Any] = {"slug": slug}
        if name is not None and name != "":
            body["name"] = name
        return self._request("POST", "/platform/tenants", body=body)

    def update_tenant(self, slug: str, **fields: Any) -> Any:
        """PATCH /platform/tenants/{slug} {name?, status?}."""
        body = {key: value for key, value in fields.items() if value is not None}
        return self._request(
            "PATCH", f"/platform/tenants/{_quote_segment(slug)}", body=body)

    def create_token(self, tenant: Optional[str] = None, name: str = "",
                     role: Optional[str] = "editor", scopes: Optional[Any] = None,
                     expires_at: Optional[str] = None) -> Any:
        """POST /platform/tokens.

        В ответе есть ``token`` — сервер показывает его один раз; не логируйте
        и не печатайте результат этого метода целиком.
        """
        body: dict[str, Any] = {}
        if tenant is not None:
            body["tenant"] = tenant
        if name:
            body["name"] = name
        if role is not None:
            body["role"] = role
        if scopes is not None:
            body["scopes"] = list(scopes) if isinstance(scopes, (list, tuple, set)) else scopes
        if expires_at is not None:
            body["expires_at"] = expires_at
        return self._request("POST", "/platform/tokens", body=body)

    def list_tokens(self, tenant: Optional[str] = None,
                    include_revoked: bool = False) -> Any:
        """GET /platform/tokens?tenant=&include_revoked=."""
        return self._request("GET", "/platform/tokens", params={
            "tenant": tenant, "include_revoked": bool(include_revoked),
        })

    def revoke_token(self, token_id: Any) -> Any:
        """DELETE /platform/tokens/{id}."""
        return self._request(
            "DELETE", f"/platform/tokens/{_quote_segment(token_id)}")
