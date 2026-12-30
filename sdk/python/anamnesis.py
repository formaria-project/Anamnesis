"""Минималистичный Python SDK для HTTP API Anamnesis.

Без внешних зависимостей: только стандартная библиотека Python 3.10+.

Подключение (файл лежит в ``sdk/python/anamnesis.py``)::

    import sys
    sys.path.insert(0, "sdk/python")
    from anamnesis import AnamnesisClient, AnamnesisError

    client = AnamnesisClient("http://127.0.0.1:8090", token="...")
    client.remember("PSU450 тянет одну карту ~180 Вт", topic="infra/power",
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

__version__ = "0.2.0"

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
    """Собрать query string.

    ``None`` пропускается, bool -> ``true``/``false``, список -> повтор ключа.
    Вложенный mapping раскладывается в ``key.subkey=...`` со скалярным
    значением в JSON-записи: так ``metadata={"env": "prod", "n": 5}``
    превращается в ``metadata.env=%22prod%22&metadata.n=5``, и сервер сохраняет
    тип значения (строка ``"true"`` не путается с boolean ``true``).
    """
    if not params:
        return ""
    pairs: list[tuple[str, str]] = []

    def scalar(value: Any) -> str:
        if value is True:
            return "true"
        if value is False:
            return "false"
        if isinstance(value, str):
            return value
        return str(value)

    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, Mapping):
            for subkey, subvalue in value.items():
                if isinstance(subvalue, (Mapping, list, tuple, set)):
                    raise TypeError(
                        f"query parameter {key}.{subkey} must be a scalar")
                try:
                    encoded = json.dumps(subvalue, ensure_ascii=False,
                                         allow_nan=False)
                except (TypeError, ValueError) as exc:
                    raise TypeError(
                        f"query parameter {key}.{subkey} is not JSON-scalar: {exc}"
                    ) from None
                pairs.append((f"{key}.{subkey}", encoded))
        elif isinstance(value, (list, tuple)):
            for item in value:
                if item is None:
                    continue
                pairs.append((str(key), scalar(item)))
        else:
            pairs.append((str(key), scalar(value)))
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
        team: slug общей команды; при непустом значении клиент отправляет
            ``X-Context-Team`` и все data-запросы работают с общим store
            команды. Личные запросы — с ``team=None``/пустой строкой.
    """

    def __init__(
        self,
        base_url: str,
        token: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        transport: Optional[Callable[..., tuple[int, Any, Any]]] = None,
        user_agent: str = DEFAULT_USER_AGENT,
        team: Optional[str] = None,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        if transport is not None and not callable(transport):
            raise TypeError("transport must be callable or None")
        if team is not None and not isinstance(team, str):
            raise TypeError("team must be a string or None")
        self.base_url = base_url.strip().rstrip("/")
        self.token = token or ""
        self.team = (team or "").strip().lower()
        self.timeout = timeout
        self.user_agent = user_agent or ""
        self._transport = transport or self._urllib_transport

    # --- служебное ---------------------------------------------------------

    def __repr__(self) -> str:
        token = "'***'" if self.token else "''"
        return (f"AnamnesisClient(base_url={self.base_url!r}, token={token}, "
                f"timeout={self.timeout!r}, team={self.team!r})")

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
        if self.team:
            headers["X-Context-Team"] = self.team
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

    def _request_raw(self, method: str, path: str,
                     params: Optional[Mapping[str, Any]] = None,
                     body: Any = None) -> tuple[bytes, dict[str, str]]:
        """Как ``_request``, но вернуть сырые байты (для tar/zip/git-экспорта)."""
        method = method.upper()
        url = self._build_url(path, params)
        headers = self._headers(body is not None)
        payload: Optional[bytes] = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False,
                                 separators=(",", ":")).encode("utf-8")
        try:
            status, response_headers, raw = self._transport(
                method, url, headers, payload, self.timeout)
        except AnamnesisError:
            raise
        except Exception as exc:
            raise self._network_error(exc) from None
        raw_bytes = bytes(raw or b"")
        if not (200 <= int(status) < 300):
            text = raw_bytes.decode("utf-8", errors="replace")
            parsed_ok, parsed = _try_parse_json(text)
            message = self._scrub(
                _error_message(int(status), parsed if parsed_ok else None, text))
            raise AnamnesisError(int(status), message,
                                 self._scrub(parsed if parsed_ok else text[:4000]))
        return raw_bytes, {str(k).lower(): str(v)
                           for k, v in (response_headers or {}).items()}

    # --- память ------------------------------------------------------------

    def health(self) -> Any:
        """GET /health — публичная проверка состояния (без токена на сервере)."""
        return self._request("GET", "/health")

    def remember(self, text: str, topic: str = "general", kind: str = "fact",
                 tags: str = "", source: str = "sdk", pinned: bool = False,
                 agent_id: Optional[str] = None,
                 metadata: Optional[Mapping[str, Any]] = None,
                 **extra: Any) -> Any:
        """POST /remember. Дополнительные поля API передаются через ``**extra``
        (``priority``, ``ttl_days``, ``expires_at``, ``source_path``,
        ``episode_id``, ...). ``agent_id`` и плоский ``metadata`` добавляются,
        только если заданы: тело по умолчанию остаётся прежним.
        """
        body: dict[str, Any] = {
            "text": text,
            "topic": topic,
            "kind": kind,
            "tags": tags,
            "source": source,
            "pinned": pinned,
        }
        if agent_id is not None:
            body["agent_id"] = agent_id
        if metadata is not None:
            if not isinstance(metadata, Mapping):
                raise TypeError("metadata must be a mapping of scalar values")
            body["metadata"] = dict(metadata)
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
        ``budget``, ``as_of``, ``agent_id``, ``episode_id``, ``kind``, ``tags``,
        ``source``, ``created_from/to``, ``occurred_from/to``, ...) передаются
        как есть; ``None`` пропускается. ``metadata={"env": "prod", "n": 5}``
        раскладывается в ``metadata.env=...&metadata.n=...`` с JSON-типами.
        """
        query_params: dict[str, Any] = {"q": query}
        query_params.update(params)
        return self._request("GET", "/recall", params=query_params)

    def memories(self, limit: int = 20, cursor: Optional[str] = None,
                 **filters: Any) -> Any:
        """GET /memories: страница фактов и те же фильтры, что у ``recall``.

        Возвращает ``{"ok", "count", "items", "next_cursor"}``; чтобы получить
        следующую страницу, передайте ``cursor=page["next_cursor"]``. Пустой
        ``next_cursor`` означает конец списка. ``metadata`` принимает mapping.
        """
        query_params: dict[str, Any] = {"limit": limit}
        if cursor:
            query_params["cursor"] = cursor
        query_params.update(filters)
        return self._request("GET", "/memories", params=query_params)

    def fact_history(self, fact_id: int, context_lines: int = 2) -> Any:
        """GET /fact/{fact_id}/history: версии факта, замены и unified diff."""
        return self._request(
            "GET", f"/fact/{_quote_segment(fact_id)}/history",
            params={"context_lines": context_lines})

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

    def forget(self, id: Optional[int] = None, topic: Optional[str] = None,
               agent_id: Optional[str] = None, episode_id: Optional[str] = None,
               dry_run: Optional[bool] = None) -> Any:
        """DELETE /forget: ``id``/``topic`` плюс необязательные ``agent_id`` и
        ``episode_id`` как ограничители области. Нужен хотя бы один селектор;
        ``dry_run=True`` только посчитает совпадения. Права проверяет сервер.
        """
        return self._request("DELETE", "/forget", params={
            "id": id, "topic": topic, "agent_id": agent_id,
            "episode_id": episode_id, "dry_run": dry_run})

    def expire(self, kinds: str = "reasoning,tool,code", days: int = 7,
               limit: int = 50000, dry_run: bool = True,
               agent_id: Optional[str] = None,
               episode_id: Optional[str] = None) -> Any:
        """POST /expire: проставить срок следам; ``dry_run=True`` по умолчанию.

        ``agent_id``/``episode_id`` сужают выборку до области; без них — весь
        store токена. Требуется право записи."""
        return self._request("POST", "/expire", params={
            "kinds": kinds, "days": days, "limit": limit,
            "dry_run": dry_run, "agent_id": agent_id,
            "episode_id": episode_id})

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

    # --- профиль и таймлайн ------------------------------------------------

    def profile_slot_get(self, topic: str, sub_topic: str) -> Any:
        """GET /profile/slot?topic=&sub_topic=."""
        return self._request("GET", "/profile/slot", params={
            "topic": topic, "sub_topic": sub_topic})

    def profile_slot_set(self, topic: str, sub_topic: str, value: str,
                         kind: Any = _NOTHING, confidence: Any = _NOTHING,
                         source: Any = _NOTHING,
                         source_fact_id: Any = _NOTHING) -> Any:
        """POST /profile/slot — upsert значения слота профиля.

        Не переданные поля (``_NOTHING``) не отправляются; это важно при
        обновлении существующего слота, чтобы не сбросить его метаданные.
        """
        body: dict[str, Any] = {"topic": topic, "sub_topic": sub_topic,
                                "value": value}
        for key, val in (("kind", kind), ("confidence", confidence),
                         ("source", source), ("source_fact_id", source_fact_id)):
            if val is not _NOTHING:
                body[key] = val
        return self._request("POST", "/profile/slot", body=body)

    def profile_slot_delete(self, topic: str, sub_topic: str) -> Any:
        """DELETE /profile/slot?topic=&sub_topic=."""
        return self._request("DELETE", "/profile/slot", params={
            "topic": topic, "sub_topic": sub_topic})

    def profile_list(self, topic: Optional[str] = None,
                     topic_prefix: Optional[str] = None,
                     kind: Optional[str] = None, limit: int = 200,
                     cursor: Optional[str] = None,
                     order: str = "asc") -> Any:
        """GET /profile — слоты с фильтрами и keyset-курсором."""
        params: dict[str, Any] = {"limit": limit, "order": order}
        for key, value in (("topic", topic), ("topic_prefix", topic_prefix),
                           ("kind", kind), ("cursor", cursor)):
            if value:
                params[key] = value
        return self._request("GET", "/profile", params=params)

    profile_get = profile_list

    def profile_clear(self, topic: Optional[str] = None,
                      all_: bool = False) -> Any:
        """DELETE /profile?topic= или ?all=true."""
        params: dict[str, Any] = {}
        if topic:
            params["topic"] = topic
        if all_:
            params["all"] = "true"
        return self._request("DELETE", "/profile", params=params)

    def timeline_add(self, occurred_at: str, title: str, detail: str = "",
                     granularity: Optional[str] = None,
                     source: Optional[str] = None, topic: Optional[str] = None,
                     fact_ids: Optional[list[int]] = None,
                     dedupe_key: Optional[str] = None) -> Any:
        """POST /timeline — добавить событие хронологии."""
        body: dict[str, Any] = {"occurred_at": occurred_at, "title": title,
                                "detail": detail}
        for key, value in (("granularity", granularity), ("source", source),
                           ("topic", topic), ("fact_ids", fact_ids),
                           ("dedupe_key", dedupe_key)):
            if value is not None:
                body[key] = value
        return self._request("POST", "/timeline", body=body)

    def timeline_list(self, from_: Optional[str] = None,
                      to: Optional[str] = None, q: Optional[str] = None,
                      source: Optional[str] = None, topic: Optional[str] = None,
                      topic_prefix: Optional[str] = None,
                      fact_id: Optional[int] = None, limit: int = 50,
                      cursor: Optional[str] = None, order: str = "desc") -> Any:
        """GET /timeline — пересекающие интервал события, поиск и курсор."""
        params: dict[str, Any] = {"limit": limit, "order": order}
        for key, value in (("from", from_), ("to", to), ("q", q),
                           ("source", source), ("topic", topic),
                           ("topic_prefix", topic_prefix),
                           ("fact_id", fact_id), ("cursor", cursor)):
            if value is not None and value != "":
                params[key] = value
        return self._request("GET", "/timeline", params=params)

    def timeline_get(self, id: int) -> Any:
        """GET /timeline/event?id=."""
        return self._request("GET", "/timeline/event", params={"id": id})

    def timeline_update(self, id: int, **fields: Any) -> Any:
        """PATCH /timeline/event?id= — меняются только переданные поля."""
        body = {key: value for key, value in fields.items() if value is not _NOTHING}
        return self._request("PATCH", "/timeline/event", params={"id": id}, body=body)

    def timeline_delete(self, id: int) -> Any:
        """DELETE /timeline/event?id=."""
        return self._request("DELETE", "/timeline/event", params={"id": id})

    # --- MemFS -------------------------------------------------------------

    def memfs_tree(self, prefix: str = "", include: str = "docs,service",
                   limit: int = 500, offset: int = 0) -> Any:
        """GET /memfs/tree."""
        return self._request("GET", "/memfs/tree", params={
            "prefix": prefix, "include": include, "limit": limit, "offset": offset})

    def memfs_read(self, path: str, rev: Optional[int] = None) -> Any:
        """GET /memfs/file?path=&rev=."""
        params: dict[str, Any] = {"path": path}
        if rev is not None:
            params["rev"] = rev
        return self._request("GET", "/memfs/file", params=params)

    def memfs_write(self, path: str, content: str, base_rev: Optional[int] = None,
                    force: bool = False, message: Optional[str] = None) -> Any:
        """PUT /memfs/file — канонизировать markdown и обновить факты-индекс."""
        body: dict[str, Any] = {"content": content, "force": force}
        if base_rev is not None:
            body["base_rev"] = base_rev
        if message is not None:
            body["message"] = message
        return self._request("PUT", "/memfs/file", params={"path": path}, body=body)

    def memfs_delete(self, path: str, base_rev: Optional[int] = None,
                     force: bool = False, message: str = "") -> Any:
        """DELETE /memfs/file — tombstone с ревизией."""
        params: dict[str, Any] = {"path": path, "force": force, "message": message}
        if base_rev is not None:
            params["base_rev"] = base_rev
        return self._request("DELETE", "/memfs/file", params=params)

    def memfs_history(self, path: str, limit: int = 50, offset: int = 0) -> Any:
        """GET /memfs/history."""
        return self._request("GET", "/memfs/history", params={
            "path": path, "limit": limit, "offset": offset})

    def memfs_diff(self, path: str, from_rev: int = 0, to_rev: int = 0,
                   context_lines: int = 3) -> Any:
        """GET /memfs/diff — unified diff ревизий."""
        return self._request("GET", "/memfs/diff", params={
            "path": path, "from_rev": from_rev, "to_rev": to_rev,
            "context_lines": context_lines})

    def memfs_rollback(self, path: str, to_rev: int,
                       base_rev: Optional[int] = None, force: bool = False,
                       message: Optional[str] = None) -> Any:
        """POST /memfs/rollback — новая ревизия с содержимым старой."""
        body: dict[str, Any] = {"to_rev": to_rev, "force": force}
        if base_rev is not None:
            body["base_rev"] = base_rev
        if message is not None:
            body["message"] = message
        return self._request("POST", "/memfs/rollback", params={"path": path},
                             body=body)

    def memfs_search(self, q: str, path: str = "", limit: int = 20) -> Any:
        """GET /memfs/search — casefold-AND по блокам без эмбеддингов."""
        return self._request("GET", "/memfs/search", params={
            "q": q, "path": path, "limit": limit})

    def memfs_export(self, format: str = "json", scope: str = "docs") -> Any:
        """GET /memfs/export.

        ``format="json"`` возвращает JSON-ответ сервера. Бинарные форматы
        возвращают словарь ``{data, content_type, filename, commit, tree_hash}``.
        """
        params = {"format": format, "scope": scope}
        if format == "json":
            return self._request("GET", "/memfs/export", params=params)
        raw, headers = self._request_raw("GET", "/memfs/export", params=params)
        disposition = headers.get("content-disposition", "")
        filename = ""
        if "filename=" in disposition:
            filename = disposition.split("filename=", 1)[1].strip().strip('"')
        return {"data": raw, "content_type": headers.get("content-type", ""),
                "filename": filename, "commit": headers.get("x-memfs-commit"),
                "tree_hash": headers.get("x-memfs-tree-hash")}

    def memfs_import(self, files: Any, mode: str = "merge",
                     base_commit: Optional[int] = None, force: bool = False,
                     dry_run: bool = False, message: Optional[str] = None) -> Any:
        """POST /memfs/import — атомарный импорт набора markdown-файлов."""
        body: dict[str, Any] = {"files": list(files), "mode": mode,
                                "force": force, "dry_run": dry_run}
        if base_commit is not None:
            body["base_commit"] = base_commit
        if message is not None:
            body["message"] = message
        return self._request("POST", "/memfs/import", body=body)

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
                     expires_at: Optional[str] = None,
                     profile: Optional[str] = None) -> Any:
        """POST /platform/tokens.

        В ответе есть ``token`` — сервер показывает его один раз; не логируйте
        и не печатайте результат этого метода целиком. Вместо ``tenant``
        можно передать ``profile`` — тогда токен привязывается к личному
        store профиля.
        """
        body: dict[str, Any] = {}
        if tenant is not None:
            body["tenant"] = tenant
        if profile is not None and profile != "":
            body["profile"] = profile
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

    def list_teams(self) -> Any:
        """GET /platform/teams: root видит все, профиль — свои команды."""
        return self._request("GET", "/platform/teams")

    def create_team(self, slug: str, name: str = "") -> Any:
        """POST /platform/teams {slug, name?} (root)."""
        body: dict[str, Any] = {"slug": slug}
        if name:
            body["name"] = name
        return self._request("POST", "/platform/teams", body=body)

    def get_team(self, slug: str) -> Any:
        """GET /platform/teams/{slug}."""
        return self._request("GET", f"/platform/teams/{_quote_segment(slug)}")

    def update_team(self, slug: str, **fields: Any) -> Any:
        """PATCH /platform/teams/{slug} {name?, status?} (root)."""
        body = {key: value for key, value in fields.items() if value is not None}
        return self._request(
            "PATCH", f"/platform/teams/{_quote_segment(slug)}", body=body)

    def list_profiles(self) -> Any:
        """GET /platform/profiles (root)."""
        return self._request("GET", "/platform/profiles")

    def create_profile(self, slug: str, name: str = "",
                       team: Optional[str] = None,
                       role: str = "editor") -> Any:
        """POST /platform/profiles {slug, name?, team?, role?} (root)."""
        body: dict[str, Any] = {"slug": slug}
        if name:
            body["name"] = name
        if team:
            body["team"] = team
            body["role"] = role
        return self._request("POST", "/platform/profiles", body=body)

    def update_profile(self, slug: str, **fields: Any) -> Any:
        """PATCH /platform/profiles/{slug} {name?, status?} (root)."""
        body = {key: value for key, value in fields.items() if value is not None}
        return self._request(
            "PATCH", f"/platform/profiles/{_quote_segment(slug)}", body=body)

    def list_team_members(self, team: str) -> Any:
        """GET /platform/teams/{team}/members."""
        return self._request(
            "GET", f"/platform/teams/{_quote_segment(team)}/members")

    def add_team_member(self, team: str, profile: str,
                        role: str = "reader") -> Any:
        """POST /platform/teams/{team}/members {profile, role}."""
        return self._request(
            "POST", f"/platform/teams/{_quote_segment(team)}/members",
            body={"profile": profile, "role": role})

    def update_team_member(self, team: str, profile: str, role: str) -> Any:
        """PATCH /platform/teams/{team}/members/{profile} {role}."""
        return self._request(
            "PATCH",
            f"/platform/teams/{_quote_segment(team)}/members/{_quote_segment(profile)}",
            body={"role": role})

    def remove_team_member(self, team: str, profile: str) -> Any:
        """DELETE /platform/teams/{team}/members/{profile}."""
        return self._request(
            "DELETE",
            f"/platform/teams/{_quote_segment(team)}/members/{_quote_segment(profile)}")
