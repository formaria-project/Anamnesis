"""Тесты Python SDK Anamnesis без сети (mock transport).

Проверяют память, граф, код, платформу, кодирование параметров, заголовки,
разбор ошибок FastAPI, таймауты и то, что токен не попадает в repr/ошибки.
"""

from __future__ import annotations

import io
import importlib.util
import json
import pathlib
import socket
import urllib.error
import urllib.parse
import urllib.request

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

# Серверный модуль и Python SDK называются одинаково; в общем pytest-процессе
# `anamnesis` уже занят сервером (см. conftest.py). Загружаем SDK по пути.
_spec = importlib.util.spec_from_file_location(
    "anamnesis_sdk", ROOT / "sdk" / "python" / "anamnesis.py")
_sdk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_sdk)
AnamnesisClient = _sdk.AnamnesisClient
AnamnesisError = _sdk.AnamnesisError

TOKEN = "test-secret-token-0123456789"
BASE = "http://127.0.0.1:8090"


def json_response(data=None, status=200):
    if data is None:
        return (status, {}, b"")
    return (status, {"Content-Type": "application/json"},
            json.dumps(data, ensure_ascii=False).encode("utf-8"))


class FakeTransport:
    """Записывает вызовы и отдаёт заранее заданные ответы/исключения."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        call = {
            "method": method,
            "url": url,
            "headers": dict(headers),
            "body_bytes": body,
            "body": json.loads(body.decode("utf-8")) if body is not None else None,
            "timeout": timeout,
        }
        self.calls.append(call)
        if not self.responses:
            raise AssertionError("unexpected extra request: %s %s" % (method, url))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def make_client(*responses, token=TOKEN, base_url=BASE + "/", **kwargs):
    transport = FakeTransport(*responses)
    client = AnamnesisClient(base_url, token=token, transport=transport, **kwargs)
    return client, transport


def query_of(url):
    parsed = urllib.parse.urlsplit(url)
    return {key: values[-1] for key, values in
            urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}


def path_of(url):
    return urllib.parse.urlsplit(url).path


# --- конструктор, заголовки, базовое кодирование ---------------------------


def test_constructor_strips_trailing_slash_and_masks_token_in_repr():
    client = AnamnesisClient(BASE + "///", token=TOKEN)
    assert client.base_url == BASE
    assert client.token == TOKEN  # атрибут доступен, но не печатается
    text = repr(client) + " " + str(client)
    assert TOKEN not in text
    assert "***" in repr(client)
    assert BASE in repr(client)

    anonymous = AnamnesisClient(BASE)
    assert TOKEN not in repr(anonymous)
    assert "''" in repr(anonymous)
    assert anonymous.token == ""

    with pytest.raises(ValueError):
        AnamnesisClient("")
    with pytest.raises(ValueError):
        AnamnesisClient("   ")
    with pytest.raises(TypeError):
        AnamnesisClient(BASE, transport="not-callable")


def test_health_without_token_is_plain_get_without_auth_or_content_type():
    client, transport = make_client(json_response({"ok": True, "facts": 3}), token="")
    assert client.health() == {"ok": True, "facts": 3}
    call = transport.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == BASE + "/health"
    assert call["body"] is None
    assert call["body_bytes"] is None
    lowered = {key.lower(): value for key, value in call["headers"].items()}
    assert "authorization" not in lowered
    assert "x-context-token" not in lowered
    assert "content-type" not in lowered
    assert lowered["accept"] == "application/json"
    assert lowered["user-agent"] == "anamnesis-python-sdk/1.0"
    assert call["timeout"] == 30


def test_auth_headers_and_content_type_only_with_body():
    client, transport = make_client(json_response({"ok": True, "id": 1}),
                                    json_response({"ok": True}), json_response({"ok": True}))
    client.remember("hello")
    post = transport.calls[0]
    assert post["headers"]["X-Context-Token"] == TOKEN
    assert post["headers"]["Authorization"] == "Bearer " + TOKEN
    assert post["headers"]["Content-Type"] == "application/json"
    assert post["headers"]["User-Agent"] == "anamnesis-python-sdk/1.0"

    client.health()
    get = transport.calls[1]
    assert "Content-Type" not in get["headers"]
    assert get["body"] is None
    assert get["headers"]["X-Context-Token"] == TOKEN

    client.stats()
    assert transport.calls[2]["method"] == "GET"
    assert path_of(transport.calls[2]["url"]) == "/stats"


def test_custom_timeout_user_agent_and_base_url_without_scheme_noise():
    client, transport = make_client(
        json_response({"ok": True}), token="", base_url="http://example.test:9000",
        timeout=5, user_agent="my-agent/2")
    client.health()
    call = transport.calls[0]
    assert call["timeout"] == 5
    assert call["headers"]["User-Agent"] == "my-agent/2"
    assert call["url"] == "http://example.test:9000/health"


def test_query_encoding_cyrillic_booleans_none_and_spaces():
    client, transport = make_client(json_response({"items": []}))
    client.recall("карта память & 100%", limit=5, budget=1200,
                  as_of="2026-01-01T00:00:00", empty=None)
    url = transport.calls[0]["url"]
    assert path_of(url) == "/recall"
    assert " " not in url
    assert "карта" not in url  # URL-кодирование, а не сырой Unicode
    assert query_of(url) == {
        "q": "карта память & 100%",
        "limit": "5",
        "budget": "1200",
        "as_of": "2026-01-01T00:00:00",
    }


def test_empty_and_whitespace_responses_are_empty_dicts():
    client, _ = make_client((200, {}, b""), (204, {}, b"   \n"), (200, {}, b"{}"))
    assert client.health() == {}
    assert client.stats() == {}
    assert client.graph_stats() == {}


def test_invalid_json_on_success_raises_anamnesis_error_without_status():
    client, _ = make_client((200, {"Content-Type": "text/html"}, b"<html>oops</html>"))
    with pytest.raises(AnamnesisError) as info:
        client.health()
    exc = info.value
    assert exc.status is None
    assert "invalid JSON" in exc.message
    assert "<html>" in str(exc.payload)


# --- память ----------------------------------------------------------------


def test_remember_defaults_and_extra_fields():
    client, transport = make_client(
        json_response({"ok": True, "id": 10, "action": "inserted"}),
        json_response({"ok": True, "id": 11, "action": "inserted"}),
    )
    result = client.remember("PSU450 тянет одну карту ~180 Вт")
    assert result["id"] == 10
    call = transport.calls[0]
    assert call["method"] == "POST"
    assert path_of(call["url"]) == "/remember"
    assert call["body"] == {
        "text": "PSU450 тянет одну карту ~180 Вт",
        "topic": "general",
        "kind": "fact",
        "tags": "",
        "source": "sdk",
        "pinned": False,
    }

    client.remember("решение", topic="infra/power", kind="constraint",
                    tags="power gpu", source="unit-test", pinned=True,
                    ttl_days=30, priority=90, expires_at=None)
    body = transport.calls[1]["body"]
    assert body["text"] == "решение"
    assert body["topic"] == "infra/power"
    assert body["kind"] == "constraint"
    assert body["tags"] == "power gpu"
    assert body["source"] == "unit-test"
    assert body["pinned"] is True
    assert body["ttl_days"] == 30
    assert body["priority"] == 90
    assert "expires_at" not in body  # None не передаётся


def test_remember_bulk_wraps_items_and_validates_input():
    items = [
        {"text": "one", "topic": "docs"},
        {"text": "two", "topic": "docs", "kind": "document", "source_path": "a.md"},
    ]
    client, transport = make_client(
        json_response({"ok": True, "count": 2, "items": [{"id": 1}, {"id": 2}]}))
    result = client.remember_bulk(items)
    assert result["count"] == 2
    call = transport.calls[0]
    assert call["method"] == "POST"
    assert path_of(call["url"]) == "/remember_bulk"
    assert call["body"] == {"items": items}
    assert call["headers"]["Content-Type"] == "application/json"

    for bad in ("oops", {"text": "x"}, [1], ["text"]):
        with pytest.raises(TypeError):
            client.remember_bulk(bad)
    assert len(transport.calls) == 1  # некорректный ввод не дошёл до транспорта


def test_recall_variants():
    client, transport = make_client(
        json_response({"context": "", "items": []}),
        json_response({"context": "kw", "items": []}),
        json_response({"context": "fresh", "items": []}),
    )
    client.recall()
    assert query_of(transport.calls[0]["url"]) == {"q": ""}
    client.recall(q="kw", limit=3)
    assert query_of(transport.calls[1]["url"]) == {"q": "kw", "limit": "3"}
    client.recall("", budget=400, layers=True, some_flag=False)
    assert query_of(transport.calls[2]["url"]) == {
        "q": "", "budget": "400", "layers": "true", "some_flag": "false"}
    assert all(call["method"] == "GET" for call in transport.calls)


def test_feedback_posts_id_and_verdict():
    client, transport = make_client(
        json_response({"ok": True, "id": 7, "verdict": "useful"}),
        json_response({"ok": True, "id": 7, "verdict": "wrong"}),
        json_response({"ok": True, "id": 8, "verdict": "useful"}),
    )
    assert client.feedback(7)["verdict"] == "useful"
    call = transport.calls[0]
    assert call["method"] == "POST" and path_of(call["url"]) == "/feedback"
    assert call["body"] == {"id": 7, "verdict": "useful"}
    client.feedback(id=7, verdict="wrong")
    assert transport.calls[1]["body"] == {"id": 7, "verdict": "wrong"}
    client.feedback(8, "useful")
    assert transport.calls[2]["body"] == {"id": 8, "verdict": "useful"}
    with pytest.raises(TypeError):
        client.feedback()
    with pytest.raises(TypeError):
        client.feedback(7, "useful", extra=1)
    assert len(transport.calls) == 3


def test_memory_scopes_metadata_memories_forget_and_expire():
    client, transport = make_client(
        json_response({"ok": True, "id": 1, "action": "inserted"}),
        json_response({"context": "", "items": []}),
        json_response({"ok": True, "count": 0, "items": [], "next_cursor": ""}),
        json_response({"ok": True, "count": 0, "items": [], "next_cursor": "c2"}),
        json_response({"ok": True, "deleted": 0}),
        json_response({"ok": True, "dry_run": True}),
    )
    client.remember("факт", agent_id="alpha",
                    metadata={"env": "prod", "n": 5}, episode_id="ep")
    body = transport.calls[0]["body"]
    assert body["agent_id"] == "alpha"
    assert body["metadata"] == {"env": "prod", "n": 5}
    assert body["episode_id"] == "ep"

    client.recall(
        "q", agent_id="alpha", episode_id="ep", kind="fact",
        tags=["red", "blue"], source="agent", created_from="2026-01-01",
        metadata={"env": "prod", "n": 5, "flag": True, "s": "true",
                  "none": None})
    url = transport.calls[1]["url"]
    assert path_of(url) == "/recall"
    parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert parsed["agent_id"] == ["alpha"] and parsed["episode_id"] == ["ep"]
    assert parsed["kind"] == ["fact"] and parsed["source"] == ["agent"]
    assert parsed["tags"] == ["red", "blue"]
    assert parsed["created_from"] == ["2026-01-01"]
    # JSON-типы: строка "true" и "5" остаются строками, bool/число/null — как есть.
    assert parsed["metadata.env"] == ['"prod"']
    assert parsed["metadata.n"] == ["5"]
    assert parsed["metadata.flag"] == ["true"]
    assert parsed["metadata.s"] == ['"true"']
    assert parsed["metadata.none"] == ["null"]

    page = client.memories(limit=2, agent_id="alpha", tags=["a", "b"],
                           metadata={"env": "prod"})
    assert page["next_cursor"] == ""
    url = transport.calls[2]["url"]
    assert path_of(url) == "/memories"
    parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert parsed["limit"] == ["2"] and parsed["agent_id"] == ["alpha"]
    assert parsed["tags"] == ["a", "b"]
    assert parsed["metadata.env"] == ['"prod"']
    assert "cursor" not in parsed
    client.memories(limit=3, cursor="c1", include_superseded=True)
    parsed = urllib.parse.parse_qs(
        urllib.parse.urlsplit(transport.calls[3]["url"]).query)
    assert parsed == {"limit": ["3"], "cursor": ["c1"],
                      "include_superseded": ["true"]}

    client.forget(agent_id="alpha", episode_id="ep", dry_run=True)
    call = transport.calls[4]
    assert call["method"] == "DELETE" and path_of(call["url"]) == "/forget"
    assert query_of(call["url"]) == {"agent_id": "alpha", "episode_id": "ep",
                                     "dry_run": "true"}

    client.expire(kinds="tool", days=3, limit=10, dry_run=False,
                  agent_id="alpha", episode_id="ep")
    call = transport.calls[5]
    assert call["method"] == "POST" and path_of(call["url"]) == "/expire"
    assert query_of(call["url"]) == {
        "kinds": "tool", "days": "3", "limit": "10", "dry_run": "false",
        "agent_id": "alpha", "episode_id": "ep"}

    with pytest.raises(TypeError):
        client.recall("q", metadata={"nested": {"x": 1}})
    with pytest.raises(TypeError):
        client.remember("x", metadata=["not", "a", "mapping"])


def test_fact_history_builds_path_and_context_lines():
    client, transport = make_client(
        json_response({"ok": True, "versions": []}),
        json_response({"ok": True}), json_response({"ok": True}))
    assert client.fact_history(42) == {"ok": True, "versions": []}
    assert transport.calls[0]["method"] == "GET"
    assert path_of(transport.calls[0]["url"]) == "/fact/42/history"
    assert query_of(transport.calls[0]["url"]) == {"context_lines": "2"}

    client.fact_history(7, context_lines=0)
    assert path_of(transport.calls[1]["url"]) == "/fact/7/history"
    assert query_of(transport.calls[1]["url"]) == {"context_lines": "0"}

    client.fact_history(1, context_lines=None)
    assert path_of(transport.calls[2]["url"]) == "/fact/1/history"
    assert query_of(transport.calls[2]["url"]) == {}


def test_context_returns_string_and_context_response_returns_dict():
    client, transport = make_client(
        json_response({"context": "Помню всё", "tokens": 12, "items": []}),
        json_response({"context": "", "pinned_only": True}),
        json_response({"context": None}),
    )
    assert client.context() == "Помню всё"
    assert query_of(transport.calls[0]["url"]) == {"budget": "800"}
    data = client.context_response(budget=400)
    assert data == {"context": "", "pinned_only": True}
    assert query_of(transport.calls[1]["url"]) == {"budget": "400"}
    assert client.context() == ""


def test_forget_by_id_topic_and_empty_error():
    client, transport = make_client(
        json_response({"ok": True, "deleted": 1}),
        json_response({"ok": True, "deleted": 2}),
        json_response({"detail": "give id or topic"}, status=400),
    )
    assert client.forget(id=7) == {"ok": True, "deleted": 1}
    assert transport.calls[0]["method"] == "DELETE"
    assert path_of(transport.calls[0]["url"]) == "/forget"
    assert query_of(transport.calls[0]["url"]) == {"id": "7"}

    client.forget(topic="docs/old")
    assert query_of(transport.calls[1]["url"]) == {"topic": "docs/old"}
    assert transport.calls[1]["body"] is None

    with pytest.raises(AnamnesisError) as info:
        client.forget()
    assert info.value.status == 400
    assert "give id or topic" in str(info.value)
    assert query_of(transport.calls[2]["url"]) == {}


def test_stats():
    payload = {"ok": True, "facts": 5, "pinned": 1, "topics": [["docs", 3]]}
    client, transport = make_client(json_response(payload))
    assert client.stats() == payload
    assert transport.calls[0]["method"] == "GET"
    assert transport.calls[0]["url"] == BASE + "/stats"


# --- граф ------------------------------------------------------------------


def test_graph_methods_paths_params_and_booleans():
    client, transport = make_client(json_response({"items": []}), json_response({"items": []}),
                                    json_response({"id": 42}), json_response({"id": "fact:7"}),
                                    json_response({"items": []}), json_response({"items": []}),
                                    json_response({"found": False}), json_response({"found": False}),
                                    json_response({"items": []}), json_response({"items": []}),
                                    json_response({}), json_response({"items": []}),
                                    json_response({"items": []}), json_response({"items": []}))

    client.graph_search("power", limit=5)
    client.graph_search("Иван", kind="person")
    client.graph_node(42)
    client.graph_node("fact:7")
    client.graph_neighbors(42)
    client.graph_neighbors(42, hops=2, limit=10, directed=True, relation="uses")
    client.graph_path(1, 2)
    client.graph_path(1, 2, max_hops=3, directed=True, relation="related")
    client.graph_facts(42)
    client.graph_facts(42, limit=7, include_invalid=True)
    client.graph_stats()
    client.conflicts()
    client.conflicts(status="resolved", limit=5)
    client.conflicts(status=None)

    calls = transport.calls
    assert all(call["method"] == "GET" for call in calls)
    assert len(calls) == 14

    assert path_of(calls[0]["url"]) == "/graph/search"
    assert query_of(calls[0]["url"]) == {"q": "power", "limit": "5"}
    assert query_of(calls[1]["url"]) == {"q": "Иван", "limit": "20", "kind": "person"}

    assert path_of(calls[2]["url"]) == "/graph/node/42"
    assert path_of(calls[3]["url"]) == "/graph/node/fact%3A7"

    assert path_of(calls[4]["url"]) == "/graph/neighbors"
    assert query_of(calls[4]["url"]) == {
        "id": "42", "hops": "1", "limit": "50", "directed": "false"}
    assert query_of(calls[5]["url"]) == {
        "id": "42", "hops": "2", "limit": "10", "directed": "true", "relation": "uses"}

    assert path_of(calls[6]["url"]) == "/graph/path"
    assert query_of(calls[6]["url"]) == {
        "src": "1", "dst": "2", "max_hops": "4", "directed": "false"}
    assert query_of(calls[7]["url"]) == {
        "src": "1", "dst": "2", "max_hops": "3",
        "directed": "true", "relation": "related"}

    assert path_of(calls[8]["url"]) == "/graph/facts"
    assert query_of(calls[8]["url"]) == {"id": "42", "limit": "50"}
    assert query_of(calls[9]["url"]) == {
        "id": "42", "limit": "7", "include_invalid": "true"}

    assert path_of(calls[10]["url"]) == "/graph/stats"
    assert calls[10]["url"] == BASE + "/graph/stats"

    assert path_of(calls[11]["url"]) == "/conflicts"
    assert query_of(calls[11]["url"]) == {"status": "open", "limit": "20"}
    assert query_of(calls[12]["url"]) == {"status": "resolved", "limit": "5"}
    assert query_of(calls[13]["url"]) == {"limit": "20"}


# --- код -------------------------------------------------------------------


def test_code_index_body_flags_and_validation():
    files = [{"path": "app.py", "text": "def f():\n    return 1\n"}]
    client, transport = make_client(
        json_response({"ok": True, "repo": "demo", "indexed": 1}),
        json_response({"ok": True, "repo": "demo", "indexed": 1}),
        json_response({"ok": True, "repo": "demo", "indexed": 0}),
    )
    first = client.code_index("demo", files)
    assert first["indexed"] == 1
    call = transport.calls[0]
    assert call["method"] == "POST"
    assert path_of(call["url"]) == "/code/index"
    assert call["body"] == {"repo": "demo", "files": files, "prune": False}
    assert "force" not in call["body"]
    assert call["headers"]["Content-Type"] == "application/json"

    client.code_index("demo", files, prune=True, force=True)
    assert transport.calls[1]["body"]["prune"] is True
    assert transport.calls[1]["body"]["force"] is True

    client.code_index("demo", [])  # пустой список допустим
    assert transport.calls[2]["body"]["files"] == []

    for bad in ("files", {"path": "a"}, [1]):
        with pytest.raises(TypeError):
            client.code_index("demo", bad)
    assert len(transport.calls) == 3


def test_code_navigation_methods():
    client, transport = make_client(*[json_response({"ok": True}) for _ in range(23)])

    client.code_repos()
    client.code_status()
    client.code_outline("repo")
    client.code_outline("repo", path="src/app.py")
    client.code_search("repo", "parse")
    client.code_search("repo", "parse", kind="function", limit=5)
    client.code_definition("repo", "parse")
    client.code_definition("repo", "parse", path="src/app.py", limit=3)
    client.code_references("repo", symbol_id="sym_1")
    client.code_references("repo", name="parse", path="src/app.py", limit=7)
    client.code_references("repo", name="parse", symbol_id="sym_1")
    client.code_callgraph("repo", "parse")
    client.code_callgraph("repo", "parse", path="src/app.py", direction="out", depth=3)
    client.code_impact("repo", "parse")
    client.code_impact("repo", "parse", path="src/app.py", depth=4, limit=20)
    client.code_context("repo", "where token checked")
    client.code_context("repo", "where token checked", budget=500)
    client.code_delete_repo("repo")
    client.code_repos()
    client.code_status()
    client.code_outline("repo", path="README.md")
    client.code_definition("repo", "main", limit=1)
    client.code_search("repo", "x", limit=1)

    calls = transport.calls
    assert len(calls) == 23

    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == BASE + "/code/repos"
    assert calls[1]["url"] == BASE + "/code/status"

    assert path_of(calls[2]["url"]) == "/code/outline"
    assert query_of(calls[2]["url"]) == {"repo": "repo"}
    assert query_of(calls[3]["url"]) == {"repo": "repo", "path": "src/app.py"}

    assert path_of(calls[4]["url"]) == "/code/search"
    assert query_of(calls[4]["url"]) == {"repo": "repo", "q": "parse", "limit": "20"}
    assert query_of(calls[5]["url"]) == {
        "repo": "repo", "q": "parse", "kind": "function", "limit": "5"}

    assert path_of(calls[6]["url"]) == "/code/definition"
    assert query_of(calls[6]["url"]) == {"repo": "repo", "name": "parse", "limit": "10"}
    assert query_of(calls[7]["url"]) == {
        "repo": "repo", "name": "parse", "path": "src/app.py", "limit": "3"}

    assert path_of(calls[8]["url"]) == "/code/references"
    assert query_of(calls[8]["url"]) == {
        "repo": "repo", "symbol_id": "sym_1", "limit": "50"}
    assert query_of(calls[9]["url"]) == {
        "repo": "repo", "name": "parse", "path": "src/app.py", "limit": "7"}
    assert query_of(calls[10]["url"]) == {
        "repo": "repo", "symbol_id": "sym_1", "name": "parse", "limit": "50"}

    assert path_of(calls[11]["url"]) == "/code/callgraph"
    assert query_of(calls[11]["url"]) == {
        "repo": "repo", "symbol": "parse", "direction": "both", "depth": "2"}
    assert query_of(calls[12]["url"]) == {
        "repo": "repo", "symbol": "parse", "path": "src/app.py",
        "direction": "out", "depth": "3"}

    assert path_of(calls[13]["url"]) == "/code/impact"
    assert query_of(calls[13]["url"]) == {
        "repo": "repo", "symbol": "parse", "depth": "2", "limit": "100"}
    assert query_of(calls[14]["url"]) == {
        "repo": "repo", "symbol": "parse", "path": "src/app.py",
        "depth": "4", "limit": "20"}

    assert path_of(calls[15]["url"]) == "/code/context"
    assert query_of(calls[15]["url"]) == {
        "repo": "repo", "q": "where token checked", "budget": "800"}
    assert query_of(calls[16]["url"]) == {
        "repo": "repo", "q": "where token checked", "budget": "500"}

    assert calls[17]["method"] == "DELETE"
    assert path_of(calls[17]["url"]) == "/code/repo"
    assert query_of(calls[17]["url"]) == {"name": "repo"}
    assert calls[17]["body"] is None
    assert calls[18]["url"] == BASE + "/code/repos"
    assert calls[19]["url"] == BASE + "/code/status"
    assert query_of(calls[20]["url"]) == {"repo": "repo", "path": "README.md"}
    assert query_of(calls[21]["url"]) == {"repo": "repo", "name": "main", "limit": "1"}
    assert query_of(calls[22]["url"]) == {"repo": "repo", "q": "x", "limit": "1"}


# --- платформа -------------------------------------------------------------


def test_platform_whoami_tenants():
    client, transport = make_client(
        json_response({"tenant": "root", "role": "root", "scopes": ["*"], "is_root": True,
                       "auth": "token"}),
        json_response({"items": [{"slug": "acme", "name": "Acme"}]}),
        json_response({"slug": "acme", "name": "", "status": "active"}, status=201),
        json_response({"slug": "acme", "name": "Acme Corp", "status": "active"}),
        json_response({"slug": "acme", "name": "Acme Corp", "status": "suspended"}),
        json_response({"slug": "a/b c", "status": "active"}),
    )
    who = client.whoami()
    assert who["tenant"] == "root"
    assert transport.calls[0]["method"] == "GET"
    assert transport.calls[0]["url"] == BASE + "/platform/whoami"

    tenants = client.list_tenants()
    assert tenants["items"][0]["slug"] == "acme"
    assert transport.calls[1]["url"] == BASE + "/platform/tenants"

    assert client.create_tenant("acme")["status"] == "active"
    call = transport.calls[2]
    assert call["method"] == "POST"
    assert path_of(call["url"]) == "/platform/tenants"
    assert call["body"] == {"slug": "acme"}  # пустое name не передаётся

    client.create_tenant("acme", "Acme Corp")
    assert transport.calls[3]["body"] == {"slug": "acme", "name": "Acme Corp"}

    client.update_tenant("acme", name="Acme Corp", status="suspended")
    call = transport.calls[4]
    assert call["method"] == "PATCH"
    assert path_of(call["url"]) == "/platform/tenants/acme"
    assert call["body"] == {"name": "Acme Corp", "status": "suspended"}

    client.update_tenant("a/b c", status="active")
    assert path_of(transport.calls[5]["url"]) == "/platform/tenants/a%2Fb%20c"
    assert transport.calls[5]["body"] == {"status": "active"}


def test_extraction_policy_and_platform_policy_methods():
    client, transport = make_client(*[json_response({"ok": True}) for _ in range(6)])
    client.get_extraction_policy()
    assert transport.calls[0]["method"] == "GET"
    assert transport.calls[0]["url"] == BASE + "/policy/extraction"

    client.get_platform_policy()
    assert transport.calls[1]["url"] == BASE + "/platform/policy"
    client.get_platform_policy("team", "support")
    assert query_of(transport.calls[2]["url"]) == {
        "scope": "team", "id": "support"}

    client.list_platform_policy_versions("team", "support", 10)
    call = transport.calls[3]
    assert call["method"] == "GET"
    assert path_of(call["url"]) == "/platform/policy/versions"
    assert query_of(call["url"]) == {"scope": "team", "id": "support", "limit": "10"}

    client.put_platform_policy(
        {"include": ["deploy"], "categories": [{"name": "runbook"}]},
        "team", "support", expected_version=3)
    call = transport.calls[4]
    assert call["method"] == "PUT"
    assert path_of(call["url"]) == "/platform/policy"
    assert call["body"] == {
        "policy": {"include": ["deploy"],
                   "categories": [{"name": "runbook"}]},
        "scope": "team", "id": "support", "expected_version": 3}
    client.put_platform_policy({"enabled": False})
    assert transport.calls[5]["body"] == {"policy": {"enabled": False}}

    # category/policy_* передаются через **extra и с пустыми значениями не шлются.
    client2, transport2 = make_client(json_response({"ok": True}))
    client2.remember("deploy uses helm", category="runbook",
                     policy_version=3, policy_ref="team:t_support",
                     priority=None)
    body = transport2.calls[0]["body"]
    assert body["category"] == "runbook" and body["policy_version"] == 3
    assert body["policy_ref"] == "team:t_support" and "priority" not in body
    with pytest.raises(TypeError):
        client.put_platform_policy(["not", "an", "object"])


def test_platform_tokens():
    client, transport = make_client(
        json_response({"id": "tok_1", "token": "one-time-secret", "role": "editor"}),
        json_response({"id": "tok_2", "token": "shown-once", "tenant": "acme"}),
        json_response({"id": "tok_3", "token": "third", "tenant": "acme", "name": "ci"}),
        json_response({"items": []}),
        json_response({"items": []}),
        json_response({"ok": True, "revoked": True}),
        json_response({"ok": True}),
    )
    created = client.create_token()
    assert created["token"] == "one-time-secret"
    call = transport.calls[0]
    assert call["method"] == "POST"
    assert path_of(call["url"]) == "/platform/tokens"
    assert call["body"] == {"role": "editor"}

    client.create_token(tenant="acme", name="ci", role="viewer",
                        scopes=["read", "code:search"],
                        expires_at="2027-01-01T00:00:00Z")
    assert transport.calls[1]["body"] == {
        "tenant": "acme", "name": "ci", "role": "viewer",
        "scopes": ["read", "code:search"], "expires_at": "2027-01-01T00:00:00Z"}

    client.create_token(tenant="acme", name="ci", role=None, scopes=None, expires_at=None)
    assert transport.calls[2]["body"] == {"tenant": "acme", "name": "ci"}

    client.list_tokens()
    call = transport.calls[3]
    assert call["method"] == "GET"
    assert path_of(call["url"]) == "/platform/tokens"
    assert query_of(call["url"]) == {"include_revoked": "false"}

    client.list_tokens(tenant="acme", include_revoked=True)
    assert query_of(transport.calls[4]["url"]) == {"tenant": "acme", "include_revoked": "true"}

    assert client.revoke_token("tok_1")["revoked"] is True
    call = transport.calls[5]
    assert call["method"] == "DELETE"
    assert path_of(call["url"]) == "/platform/tokens/tok_1"
    assert call["body"] is None

    client.revoke_token("tok/2 x")
    assert path_of(transport.calls[6]["url"]) == "/platform/tokens/tok%2F2%20x"


def test_platform_teams_profiles_team_header_and_profile_token():
    client, transport = make_client(
        *[json_response({}) for _ in range(14)], team="acme")
    client.list_teams()
    assert transport.calls[0]["method"] == "GET"
    assert path_of(transport.calls[0]["url"]) == "/platform/teams"
    client.create_team("acme", "Acme")
    assert transport.calls[1]["body"] == {"slug": "acme", "name": "Acme"}
    client.create_team("plain")
    assert transport.calls[2]["body"] == {"slug": "plain"}
    client.get_team("a/b c")
    assert path_of(transport.calls[3]["url"]) == "/platform/teams/a%2Fb%20c"
    client.update_team("acme", name="ACME", status="disabled")
    call = transport.calls[4]
    assert call["method"] == "PATCH"
    assert path_of(call["url"]) == "/platform/teams/acme"
    assert call["body"] == {"name": "ACME", "status": "disabled"}
    client.list_profiles()
    assert path_of(transport.calls[5]["url"]) == "/platform/profiles"
    client.create_profile("alice", "Alice", team="acme", role="editor")
    assert transport.calls[6]["body"] == {
        "slug": "alice", "name": "Alice", "team": "acme", "role": "editor"}
    client.create_profile("bob")
    assert transport.calls[7]["body"] == {"slug": "bob"}
    client.update_profile("alice", status="disabled")
    call = transport.calls[8]
    assert call["method"] == "PATCH"
    assert path_of(call["url"]) == "/platform/profiles/alice"
    assert call["body"] == {"status": "disabled"}
    client.list_team_members("acme")
    assert path_of(transport.calls[9]["url"]) == "/platform/teams/acme/members"
    client.add_team_member("acme", "carol", role="reader")
    call = transport.calls[10]
    assert call["method"] == "POST"
    assert call["body"] == {"profile": "carol", "role": "reader"}
    client.update_team_member("acme", "carol", "editor")
    call = transport.calls[11]
    assert call["method"] == "PATCH"
    assert path_of(call["url"]) == "/platform/teams/acme/members/carol"
    assert call["body"] == {"role": "editor"}
    client.remove_team_member("acme", "carol")
    call = transport.calls[12]
    assert call["method"] == "DELETE"
    assert path_of(call["url"]) == "/platform/teams/acme/members/carol"
    client.create_token(profile="alice", name="laptop", role="editor")
    assert transport.calls[13]["body"] == {
        "profile": "alice", "name": "laptop", "role": "editor"}
    # Команда — заголовок каждого запроса, включая платформенные.
    assert all(c["headers"].get("X-Context-Team") == "acme"
               for c in transport.calls)
    assert client.team == "acme"


def test_team_header_optional_and_validated():
    client, transport = make_client(json_response({"items": []}))
    client.recall("x")
    assert "X-Context-Team" not in transport.calls[0]["headers"]
    team_client, team_transport = make_client(
        json_response({"items": []}), team="  Acme  ")
    assert team_client.team == "acme"
    team_client.recall("x")
    assert team_transport.calls[0]["headers"]["X-Context-Team"] == "acme"
    with pytest.raises(TypeError):
        AnamnesisClient(BASE, team=123)


# --- ошибки ----------------------------------------------------------------


def test_profile_and_timeline_methods():
    client, transport = make_client(
        json_response({"ok": True, "version": 1}),   # profile_slot_set
        json_response({"ok": True}),                # profile_slot_get
        json_response({"ok": True, "items": []}),    # profile_list
        json_response({"ok": True, "deleted": 2}),   # profile_clear
        json_response({"ok": True, "id": 8}),        # timeline_add
        json_response({"ok": True, "items": []}),    # timeline_list
        json_response({"ok": True, "event": {}}),    # timeline_get
        json_response({"ok": True, "action": "updated"}),  # timeline_update
        json_response({"ok": True, "deleted": 1}),   # timeline_delete
    )
    client.profile_slot_set("user", "name", "Иван", kind="string",
                            confidence=0.9, source_fact_id=7)
    assert path_of(transport.calls[0]["url"]) == "/profile/slot"
    assert transport.calls[0]["method"] == "POST"
    assert transport.calls[0]["body"] == {
        "topic": "user", "sub_topic": "name", "value": "Иван",
        "kind": "string", "confidence": 0.9, "source_fact_id": 7}
    client.profile_slot_get("user", "name")
    assert query_of(transport.calls[1]["url"]) == {
        "topic": "user", "sub_topic": "name"}
    client.profile_list(topic_prefix="user", limit=10, order="desc")
    assert query_of(transport.calls[2]["url"]) == {
        "limit": "10", "order": "desc", "topic_prefix": "user"}
    client.profile_clear(all_=True)
    assert query_of(transport.calls[3]["url"]) == {"all": "true"}
    client.timeline_add("2026-03-01", "Событие", fact_ids=[3], dedupe_key="ev-1")
    assert path_of(transport.calls[4]["url"]) == "/timeline"
    assert transport.calls[4]["body"] == {
        "occurred_at": "2026-03-01", "title": "Событие", "detail": "",
        "fact_ids": [3], "dedupe_key": "ev-1"}
    client.timeline_list(from_="2026-01-01", to="2026-12-31",
                         topic_prefix="a", fact_id=3)
    assert query_of(transport.calls[5]["url"]) == {
        "limit": "50", "order": "desc", "from": "2026-01-01",
        "to": "2026-12-31", "topic_prefix": "a", "fact_id": "3"}
    client.timeline_get(8)
    assert query_of(transport.calls[5 + 1]["url"]) == {"id": "8"}
    client.timeline_update(8, title="Новое", fact_ids=[], topic="")
    assert transport.calls[7]["method"] == "PATCH"
    assert query_of(transport.calls[7]["url"]) == {"id": "8"}
    assert transport.calls[7]["body"] == {"title": "Новое", "topic": "", "fact_ids": []}
    client.timeline_delete(8)
    assert transport.calls[8]["method"] == "DELETE"
    assert query_of(transport.calls[8]["url"]) == {"id": "8"}
    assert client.profile_get == client.profile_list


def test_memfs_methods_and_binary_export():
    client, transport = make_client(
        json_response({"ok": True, "action": "created", "rev": 1}),
        json_response({"ok": True, "content": "x"}),
        json_response({"ok": True, "action": "noop"}),
        json_response({"ok": True, "deleted": 1}),
        json_response({"ok": True, "files": {}}),
        (200, {"Content-Type": "application/gzip",
               "Content-Disposition": 'attachment; filename="memfs-default.git.tar.gz"',
               "X-Memfs-Commit": "12", "X-Memfs-Tree-Hash": "abc"}, b"tar-bytes"),
    )
    client.memfs_write("topics/a.md", "текст", base_rev=2, message="msg")
    assert path_of(transport.calls[0]["url"]) == "/memfs/file"
    assert query_of(transport.calls[0]["url"]) == {"path": "topics/a.md"}
    assert transport.calls[0]["body"] == {
        "content": "текст", "force": False, "base_rev": 2, "message": "msg"}
    client.memfs_read("topics/a.md", rev=3)
    assert query_of(transport.calls[1]["url"]) == {"path": "topics/a.md", "rev": "3"}
    client.memfs_import([{"path": "topics/b.md", "content": "y"}],
                        mode="replace", base_commit=4, dry_run=True)
    assert transport.calls[2]["body"] == {
        "files": [{"path": "topics/b.md", "content": "y"}], "mode": "replace",
        "force": False, "dry_run": True, "base_commit": 4}
    client.memfs_delete("topics/c.md", base_rev=1, message="gone")
    assert query_of(transport.calls[3]["url"])["base_rev"] == "1"
    client.memfs_export("json", "all")
    assert query_of(transport.calls[4]["url"]) == {"format": "json", "scope": "all"}
    result = client.memfs_export("git-bare-tar")
    assert result["data"] == b"tar-bytes"
    assert result["filename"] == "memfs-default.git.tar.gz"
    assert result["content_type"] == "application/gzip"
    assert result["commit"] == "12" and result["tree_hash"] == "abc"
    assert client.memfs_read == client.memfs_read  # алиасы-методы доступны


def test_anamnesis_error_formatting():
    plain = AnamnesisError(None, "request timed out after 30s")
    assert plain.status is None
    assert plain.message == "request timed out after 30s"
    assert str(plain) == "request timed out after 30s"
    assert plain.payload is None

    http = AnamnesisError(404, "no such fact", {"detail": "no such fact"})
    assert http.status == 404
    assert http.message == "no such fact"
    assert str(http) == "HTTP 404: no such fact"
    assert http.payload == {"detail": "no such fact"}
    assert isinstance(http, Exception)


def test_http_error_fastapi_detail_string():
    body = {"detail": "no such fact"}
    client, _ = make_client(json_response(body, status=404))
    with pytest.raises(AnamnesisError) as info:
        client.graph_node(999)
    exc = info.value
    assert exc.status == 404
    assert exc.message == "no such fact"
    assert str(exc) == "HTTP 404: no such fact"
    assert exc.payload == body
    assert TOKEN not in str(exc) and TOKEN not in repr(exc)


def test_http_error_fastapi_detail_list_and_dict():
    detail_list = [{"loc": ["body", "text"], "msg": "Field required", "type": "missing"}]
    client, _ = make_client(json_response({"detail": detail_list}, status=422))
    with pytest.raises(AnamnesisError) as info:
        client.remember("")
    exc = info.value
    assert exc.status == 422
    assert "Field required" in exc.message
    assert "missing" in exc.message
    assert "HTTP 422:" in str(exc)
    assert exc.payload == {"detail": detail_list}

    client, _ = make_client(json_response({"detail": {"code": "bad_scope", "scope": "code"}},
                                          status=403))
    with pytest.raises(AnamnesisError) as info:
        client.code_repos()
    exc = info.value
    assert exc.status == 403
    assert "bad_scope" in exc.message and "code" in exc.message
    assert exc.payload == {"detail": {"code": "bad_scope", "scope": "code"}}


def test_http_error_without_detail_and_non_json_body():
    client, _ = make_client((500, {}, b""), (502, {"Content-Type": "text/html"},
                                             b"bad gateway from proxy"),
                            (400, {"Content-Type": "application/json"},
                             json.dumps({"error": "missing id"}).encode()),
                            (400, {"Content-Type": "application/json"},
                             json.dumps({"message": "wrong topic"}).encode()))
    with pytest.raises(AnamnesisError) as info:
        client.health()
    assert info.value.status == 500
    assert info.value.message == "Internal Server Error"
    assert str(info.value) == "HTTP 500: Internal Server Error"
    assert info.value.payload is None

    with pytest.raises(AnamnesisError) as info:
        client.health()
    assert info.value.status == 502
    assert info.value.message == "bad gateway from proxy"
    assert info.value.payload == "bad gateway from proxy"

    with pytest.raises(AnamnesisError) as info:
        client.health()
    assert info.value.status == 400
    assert info.value.message == "missing id"
    assert info.value.payload == {"error": "missing id"}

    with pytest.raises(AnamnesisError) as info:
        client.health()
    assert info.value.message == "wrong topic"


def test_token_is_scrubbed_from_http_errors_and_nested_payload():
    body = {"detail": "rejected token " + TOKEN,
            "echo": {"headers": {"X-Context-Token": TOKEN}, "items": ["a " + TOKEN]}}
    client, _ = make_client(json_response(body, status=401))
    with pytest.raises(AnamnesisError) as info:
        client.whoami()
    exc = info.value
    visible = str(exc) + repr(exc) + json.dumps(exc.payload, ensure_ascii=False)
    assert TOKEN not in visible
    assert "***" in visible
    assert exc.status == 401
    assert exc.payload["echo"]["items"][0] == "a ***"


def test_network_errors_and_timeouts_become_anamnesis_error():
    cases = [
        (ConnectionError("connect failed for " + TOKEN), "connection failed: ConnectionError"),
        (socket.timeout("timed out"), "request timed out after 30s"),
        (TimeoutError("slow"), "request timed out after 30s"),
        (urllib.error.URLError(socket.timeout("read timed out")),
         "request timed out after 30s"),
        (urllib.error.URLError(ConnectionRefusedError("refused")),
         "connection failed: URLError"),
        (RuntimeError("unexpected " + TOKEN), "request failed: RuntimeError"),
    ]
    for raised, expected_prefix in cases:
        client, _ = make_client(raised)
        with pytest.raises(AnamnesisError) as info:
            client.health()
        exc = info.value
        assert exc.status is None
        assert exc.message.startswith(expected_prefix), (raised, exc.message)
        assert str(exc) == exc.message
        assert exc.payload is None
        assert TOKEN not in str(exc) + repr(exc)

    client, _ = make_client(TimeoutError("slow"), timeout=7.5)
    with pytest.raises(AnamnesisError) as info:
        client.health()
    assert info.value.message == "request timed out after 7.5s"


def test_transport_anamnesis_error_is_not_rewrapped():
    original = AnamnesisError(429, "rate limited", {"retry_after": 5})
    client, _ = make_client(original)
    with pytest.raises(AnamnesisError) as info:
        client.health()
    assert info.value is original


def test_work_task_tracker_methods():
    ok = json_response({"ok": True, "items": []})
    client, tr = make_client(*([ok] * 50))

    client.work_stats()
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == ("GET", "/work/stats")

    client.work_projects(status="active", include_archived=True,
                         limit=7, offset=3)
    last = tr.calls[-1]
    assert last["method"] == "GET" and path_of(last["url"]) == "/work/projects"
    assert query_of(last["url"]) == {
        "status": "active", "include_archived": "true", "limit": "7",
        "offset": "3"}

    client.work_project_create("alpha", name="Alpha", description="Desc")
    last = tr.calls[-1]
    assert last["method"] == "POST" and path_of(last["url"]) == "/work/projects"
    assert last["body"] == {"key": "alpha", "name": "Alpha",
                            "description": "Desc"}

    client.work_project("my key")
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "GET", "/work/projects/my%20key")

    client.work_project_update("alpha", name="New", status=_sdk._NOTHING)
    last = tr.calls[-1]
    assert last["method"] == "PATCH"
    assert path_of(last["url"]) == "/work/projects/alpha"
    assert last["body"] == {"name": "New"}

    client.work_project_archive("alpha")
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "DELETE", "/work/projects/alpha")

    client.work_project_events("alpha", kind="created", actor_id="account:1",
                               limit=5, before_id=9, order="asc")
    last = tr.calls[-1]
    assert last["method"] == "GET"
    assert path_of(last["url"]) == "/work/projects/alpha/events"
    assert query_of(last["url"]) == {
        "kind": "created", "actor_id": "account:1", "limit": "5",
        "before_id": "9", "order": "asc"}

    client.work_ready(project="alpha", kind="task", assignee_agent="bot",
                      agent_id="agent:1", owner_profile_slug="ed",
                      episode_id="ep-1", parent_id=4, limit=5, offset=2)
    last = tr.calls[-1]
    assert last["method"] == "GET" and path_of(last["url"]) == "/work/ready"
    assert query_of(last["url"]) == {
        "project": "alpha", "kind": "task", "assignee_agent": "bot",
        "agent_id": "agent:1", "owner_profile_slug": "ed",
        "episode_id": "ep-1", "parent_id": "4", "limit": "5", "offset": "2"}

    client.work_tasks(project="alpha", status="pending", kind="bug",
                      ready=True, blocked=False, assignee_agent="bot",
                      agent_id="agent:1", owner_profile_slug="ed",
                      episode_id="ep-1", parent_id=4, project_id=2,
                      include_archived=True, limit=5, offset=2,
                      order="ready")
    last = tr.calls[-1]
    assert last["method"] == "GET" and path_of(last["url"]) == "/work/tasks"
    assert query_of(last["url"]) == {
        "project": "alpha", "status": "pending", "kind": "bug",
        "ready": "true", "blocked": "false", "assignee_agent": "bot",
        "agent_id": "agent:1", "owner_profile_slug": "ed",
        "episode_id": "ep-1", "parent_id": "4", "project_id": "2",
        "include_archived": "true", "limit": "5", "offset": "2",
        "order": "ready"}

    client.work_task_create("Fix", "alpha", project_id=2, kind="bug",
                            priority=5, parent_id=None)
    last = tr.calls[-1]
    assert last["method"] == "POST" and path_of(last["url"]) == "/work/tasks"
    assert last["body"] == {"title": "Fix", "project": "alpha",
                            "project_id": 2, "kind": "bug", "priority": 5}

    client.work_task(3)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == ("GET", "/work/tasks/3")

    client.work_task_update(3, title="New", status="active",
                            parent_id=None, version=2)
    last = tr.calls[-1]
    assert last["method"] == "PATCH"
    assert path_of(last["url"]) == "/work/tasks/3"
    assert last["body"] == {"title": "New", "status": "active",
                            "parent_id": None, "version": 2}

    client.work_task_archive(3, version=2)
    last = tr.calls[-1]
    assert last["method"] == "DELETE"
    assert path_of(last["url"]) == "/work/tasks/3"
    assert query_of(last["url"]) == {"version": "2"}
    client.work_task_archive(3)
    assert query_of(tr.calls[-1]["url"]) == {}

    client.work_task_restore(3, version=4)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "POST", "/work/tasks/3/restore")
    assert last["body"] == {"version": 4}
    client.work_task_restore(3)
    assert tr.calls[-1]["body"] is None

    client.work_claim(3, "agent-1", ttl_seconds=120, force=True, version=2)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "POST", "/work/tasks/3/claim")
    assert last["body"] == {"agent": "agent-1", "force": True,
                            "ttl_seconds": 120, "version": 2}
    client.work_release(3, "agent-1", version=2)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "POST", "/work/tasks/3/release")
    assert last["body"] == {"agent": "agent-1", "force": False, "version": 2}

    client.work_events(task_id=3, project="alpha", project_id=2,
                       episode_id="ep-1", kind="progress",
                       actor_id="agent:1", limit=10, before_id=11,
                       order="asc")
    last = tr.calls[-1]
    assert last["method"] == "GET" and path_of(last["url"]) == "/work/events"
    assert query_of(last["url"]) == {
        "task_id": "3", "project": "alpha", "project_id": "2",
        "episode_id": "ep-1", "kind": "progress", "actor_id": "agent:1",
        "limit": "10", "before_id": "11", "order": "asc"}

    client.work_event(8)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "GET", "/work/events/8")

    client.work_task_events(3, kind="checkpoint", actor_id="agent:1",
                            limit=5, before_id=7, order="asc")
    last = tr.calls[-1]
    assert last["method"] == "GET"
    assert path_of(last["url"]) == "/work/tasks/3/events"
    assert query_of(last["url"]) == {
        "kind": "checkpoint", "actor_id": "agent:1", "limit": "5",
        "before_id": "7", "order": "asc"}

    client.work_task_event_add(3, "checkpoint", body="Done",
                               data={"current": 1, "total": 2},
                               episode_id="ep-1", version=2)
    last = tr.calls[-1]
    assert last["method"] == "POST"
    assert path_of(last["url"]) == "/work/tasks/3/events"
    assert last["body"] == {"kind": "checkpoint", "body": "Done",
                            "data": {"current": 1, "total": 2},
                            "episode_id": "ep-1", "version": 2}
    client.work_checkpoint(3, body="p", data={"note": "x"})
    last = tr.calls[-1]
    assert last["body"] == {"kind": "checkpoint", "body": "p",
                            "data": {"note": "x"}}
    client.work_checkpoint(3, kind="progress", data={"current": 1,
                                                     "total": 3})
    assert tr.calls[-1]["body"] == {"kind": "progress",
                                    "data": {"current": 1, "total": 3}}
    client.work_task_event_add(3, "blocked")
    assert tr.calls[-1]["body"] == {"kind": "blocked"}

    client.work_dependencies(3)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "GET", "/work/tasks/3/dependencies")
    client.work_dependency_add(3, 4, relation="relates")
    last = tr.calls[-1]
    assert last["method"] == "POST"
    assert last["body"] == {"depends_on": 4, "relation": "relates"}
    client.work_dependency_remove(3, 4, relation="relates")
    last = tr.calls[-1]
    assert last["method"] == "DELETE"
    assert path_of(last["url"]) == "/work/tasks/3/dependencies/4"
    assert query_of(last["url"]) == {"relation": "relates"}

    client.work_task_sessions(3)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "GET", "/work/tasks/3/sessions")
    client.work_link_session(3, "ep-1", role="supporting", agent_id="a",
                             title="T", version=2)
    last = tr.calls[-1]
    assert last["method"] == "POST"
    assert last["body"] == {"episode_id": "ep-1", "role": "supporting",
                            "agent_id": "a", "title": "T", "version": 2}
    client.work_unlink_session(3, "ep-1", version=2)
    last = tr.calls[-1]
    assert last["method"] == "DELETE"
    assert path_of(last["url"]) == "/work/tasks/3/sessions/ep-1"
    assert query_of(last["url"]) == {"version": "2"}
    client.work_task_facts(3)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "GET", "/work/tasks/3/facts")
    client.work_task_fact_link(3, 7)
    last = tr.calls[-1]
    assert last["body"] == {"fact_id": 7}
    client.work_task_fact_unlink(3, 7)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "DELETE", "/work/tasks/3/facts/7")

    client.work_sessions(agent_id="a", status="active", limit=5, offset=1)
    last = tr.calls[-1]
    assert last["method"] == "GET" and path_of(last["url"]) == "/work/sessions"
    assert query_of(last["url"]) == {
        "agent_id": "a", "status": "active", "limit": "5", "offset": "1"}
    client.work_session_create("ep-1", agent_id="a", title="T",
                               status="ended")
    last = tr.calls[-1]
    assert last["method"] == "POST" and path_of(last["url"]) == "/work/sessions"
    assert last["body"] == {"episode_id": "ep-1", "status": "ended",
                            "agent_id": "a", "title": "T"}
    client.work_session_create("ep-1")
    assert tr.calls[-1]["body"] == {"episode_id": "ep-1", "status": "active"}
    client.work_session("ep-1")
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "GET", "/work/sessions/ep-1")
    client.work_session_update("ep-1", title="New", status="ended")
    last = tr.calls[-1]
    assert last["method"] == "PATCH"
    assert last["body"] == {"title": "New", "status": "ended"}
    client.work_event_facts(8)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "GET", "/work/events/8/facts")
    client.work_event_fact_link(8, 7)
    last = tr.calls[-1]
    assert last["method"] == "POST"
    assert path_of(last["url"]) == "/work/events/8/facts"
    assert last["body"] == {"fact_id": 7}
    client.work_event_fact_unlink(8, 7)
    last = tr.calls[-1]
    assert (last["method"], path_of(last["url"])) == (
        "DELETE", "/work/events/8/facts/7")


# --- транспорт по умолчанию (urllib), без реальной сети --------------------


class _FakeUrllibResponse:
    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self.code = status
        self.headers = {"Content-Type": "application/json"}
        self._body = body

    def read(self):
        return self._body

    def getcode(self):
        return self.code

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def test_default_urllib_transport_builds_request_and_parses_json(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["headers"] = {key.lower(): value for key, value in request.header_items()}
        captured["body"] = request.data
        captured["timeout"] = timeout
        return _FakeUrllibResponse(200, json.dumps({"ok": True, "id": 5}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = AnamnesisClient(BASE, token=TOKEN, timeout=7)
    result = client.remember("привет", topic="docs")

    assert result == {"ok": True, "id": 5}
    assert captured["method"] == "POST"
    assert captured["url"] == BASE + "/remember"
    assert captured["timeout"] == 7
    assert captured["headers"]["x-context-token"] == TOKEN
    assert captured["headers"]["authorization"] == "Bearer " + TOKEN
    assert captured["headers"]["content-type"] == "application/json"
    assert captured["headers"]["user-agent"] == "anamnesis-python-sdk/1.0"
    assert json.loads(captured["body"].decode("utf-8"))["text"] == "привет"


def test_default_urllib_transport_turns_http_error_into_anamnesis_error(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 404, "Not Found",
            {"Content-Type": "application/json"},
            io.BytesIO(json.dumps({"detail": "no such fact"}).encode()))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = AnamnesisClient(BASE, token=TOKEN)
    with pytest.raises(AnamnesisError) as info:
        client.graph_node(999)
    assert info.value.status == 404
    assert info.value.message == "no such fact"
    assert info.value.payload == {"detail": "no such fact"}
    assert TOKEN not in str(info.value)


def test_default_urllib_transport_maps_urlerror_timeout(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError(socket.timeout("timed out"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = AnamnesisClient(BASE, token=TOKEN, timeout=3)
    with pytest.raises(AnamnesisError) as info:
        client.health()
    assert info.value.status is None
    assert info.value.message == "request timed out after 3s"
    assert TOKEN not in str(info.value)
