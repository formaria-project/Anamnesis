"""HTTP/MCP API понимания кода: индексация, навигация и изоляция тенантов."""
from __future__ import annotations

import anamnesis

APP_PY = '''"""Application service."""
import os
from helpers import load_profile

MAX_USERS = 50


class BaseService:
    """Base class for services."""

    def start(self):
        return True


class UserService(BaseService):
    """User service."""

    def get_user(self, user_id):
        """Return a user profile."""
        return self._fetch(user_id)

    def _fetch(self, user_id):
        return load_profile(user_id)
'''

HELPERS_PY = '''"""Helpers."""


def load_profile(profile_id):
    """Load a profile by id."""
    return {"id": profile_id}


def format_profile(profile):
    return str(profile)
'''

UTILS_JS = '''export class ApiClient extends BaseClient {
  fetchUser(id) {
    return formatUser(id);
  }
}

export function formatUser(id) {
  return String(id);
}
'''


def _files():
    return [
        {"path": "app.py", "text": APP_PY},
        {"path": "helpers.py", "text": HELPERS_PY},
        {"path": "web/utils.js", "text": UTILS_JS},
    ]


def _index(client, repo="demo", files=None, prune=False, force=False):
    return client.post("/code/index", json={
        "repo": repo, "files": _files() if files is None else files,
        "prune": prune, "force": force,
    })


def _find(items, name, path=None):
    for item in items:
        if item["name"] == name and (path is None or item.get("path") == path):
            return item
    raise AssertionError(f"symbol {name} not found in {[(i['name'], i.get('path')) for i in items]}")


def test_index_outline_search_definition_and_repo_listing(client):
    r = _index(client)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["indexed"] == 3 and j["unchanged"] == 0
    assert j["totals"]["files"] == 3
    assert j["totals"]["symbols"] >= 9
    assert j["totals"]["edges"] >= 5

    # Повторный payload не переиндексируется.
    r2 = _index(client)
    j2 = r2.json()
    assert j2["indexed"] == 0 and j2["unchanged"] == 3

    repos = client.get("/code/repos").json()["items"]
    assert len(repos) == 1 and repos[0]["name"] == "demo"
    assert repos[0]["files"] == 3 and repos[0]["symbols"] == j["totals"]["symbols"]
    st = client.get("/code/status").json()
    assert st["repos"] == 1 and st["files"] == 3 and "python" in st["languages"]
    assert {x["language"] for x in st["by_language"]} == {"python", "javascript"}

    out = client.get("/code/outline", params={"repo": "demo", "path": "app.py"}).json()
    assert out["path"] == "app.py" and out["language"] == "python"
    assert out["parse_error"] == ""
    names = [s["name"] for s in out["symbols"]]
    assert {"BaseService", "UserService", "get_user", "_fetch", "start", "MAX_USERS"} <= set(names)
    get_user = _find(out["symbols"], "get_user")
    user_cls = _find(out["symbols"], "UserService")
    assert get_user["parent_id"] == user_cls["id"]
    assert get_user["qualified_name"] == "UserService.get_user"
    assert get_user["kind"] == "method"
    assert "Return a user profile" in get_user["docstring"]
    assert get_user["start_line"] < get_user["end_line"]
    # outline без path возвращает список файлов
    all_files = client.get("/code/outline", params={"repo": "demo"}).json()
    assert {f["path"] for f in all_files["files"]} == {"app.py", "helpers.py", "web/utils.js"}
    assert client.get("/code/outline", params={"repo": "demo", "path": "nope.py"}).status_code == 404
    assert client.get("/code/outline", params={"repo": "nope"}).status_code == 404

    # camelCase-запрос находит snake_case-символ и наоборот, поиск по kind.
    for q in ("getUser", "userService", "MAX_USERS", "loadProfile"):
        res = client.get("/code/search", params={"repo": "demo", "q": q}).json()
        assert res["items"], q
    found = client.get("/code/search", params={"repo": "demo", "q": "getUser"}).json()["items"]
    assert found[0]["name"] == "get_user" and found[0]["score"] > 0
    methods = client.get("/code/search", params={
        "repo": "demo", "q": "user", "kind": "method"}).json()["items"]
    assert methods and all(x["kind"] == "method" for x in methods)
    js_hits = client.get("/code/search", params={"repo": "demo", "q": "fetch user"}).json()["items"]
    assert any(x["name"] == "fetchUser" and x["language"] == "javascript" for x in js_hits)

    d = client.get("/code/definition", params={"repo": "demo", "name": "load_profile"}).json()
    assert d["count"] == 1
    item = d["items"][0]
    assert item["path"] == "helpers.py" and "return {\"id\": profile_id}" in item["code"]
    assert item["truncated"] is False
    # disambiguation по path и case-insensitive fallback
    q = client.get("/code/definition", params={
        "repo": "demo", "name": "UserService.get_user", "path": "app.py"}).json()
    assert q["items"][0]["name"] == "get_user"
    sym = client.get("/code/symbol", params={"repo": "demo", "id": item["id"]}).json()["symbol"]
    assert sym["qualified_name"] == "load_profile" and "profile_id" in sym["code"]


def test_references_callgraph_impact_and_context(client):
    _index(client)
    refs = client.get("/code/references", params={
        "repo": "demo", "name": "load_profile"}).json()
    assert refs["count"] >= 1
    assert refs["symbol"]["name"] == "load_profile"
    assert any(x["kind"] == "calls" and x["from"] and x["from"]["name"] == "_fetch"
               for x in refs["items"])

    cg = client.get("/code/callgraph", params={
        "repo": "demo", "symbol": "get_user", "direction": "callees", "depth": 2}).json()
    assert cg["root"]["name"] == "get_user"
    by_name = {n["name"]: n for n in cg["nodes"]}
    assert "_fetch" in by_name and by_name["_fetch"]["distance"] == 1
    assert "load_profile" in by_name and by_name["load_profile"]["distance"] == 2
    assert any(e["src_name"].endswith("_fetch") and e["dst_name"].endswith("load_profile")
               for e in cg["edges"])

    callers = client.get("/code/callgraph", params={
        "repo": "demo", "symbol": "load_profile", "direction": "callers", "depth": 2}).json()
    cnames = {n["name"]: n["distance"] for n in callers["nodes"]}
    assert cnames.get("_fetch") == 1 and cnames.get("get_user") == 2

    impact = client.get("/code/impact", params={
        "repo": "demo", "symbol": "load_profile", "depth": 2}).json()
    assert impact["root"]["name"] == "load_profile"
    inames = {n["name"]: n for n in impact["affected"]}
    assert inames["_fetch"]["distance"] == 1 and inames["_fetch"]["direct"] is True
    assert inames["get_user"]["distance"] == 2 and inames["get_user"]["direct"] is False
    assert inames["_fetch"]["via_kind"] == "calls"

    ctx = client.get("/code/context", params={
        "repo": "demo", "q": "loadProfile", "budget": 400}).json()
    assert "load_profile" in ctx["context"] and "```python" in ctx["context"]
    assert ctx["items"] and ctx["tokens_est"] <= 400
    assert ctx["items"][0]["name"] == "load_profile"
    # кривой фильтр/направление/отсутствие символа
    assert client.get("/code/callgraph", params={
        "repo": "demo", "symbol": "load_profile", "direction": "sideways"}).status_code == 400
    assert client.get("/code/definition", params={"repo": "demo", "name": "missing"}).json()["items"] == []
    assert client.get("/code/impact", params={"repo": "demo", "symbol": "missing"}).status_code == 404
    assert client.get("/code/references", params={"repo": "demo"}).status_code == 400


def test_secret_paths_prune_force_and_limits(client, monkeypatch):
    payload = _files() + [
        {"path": ".env", "text": "SECRET_TOKEN=TOPSECRET_VALUE\n"},
        {"path": ".git/config", "text": "[core]\n"},
        {"path": "node_modules/pkg/index.js", "text": "export const secret = 1;\n"},
        {"path": "deploy/private.pem", "text": "-----BEGIN PRIVATE KEY-----\n"},
        {"path": "../escape.py", "text": "def escape():\n    pass\n"},
        {"path": "/abs.py", "text": "x = 1\n"},
    ]
    r = _index(client, repo="secure", files=payload)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["indexed"] == 3
    skipped = {x["path"]: x["reason"] for x in j["skipped"]}
    assert {".env", ".git/config", "node_modules/pkg/index.js", "deploy/private.pem"} <= set(skipped)
    assert len(j["errors"]) == 2
    con = anamnesis._conn()
    try:
        rows = con.execute("SELECT path, content FROM code_file").fetchall()
        assert all("TOPSECRET_VALUE" not in str(row["content"]) for row in rows)
        assert all(row["path"] not in (".env", ".git/config") for row in rows)
    finally:
        con.close()
    assert client.get("/code/definition", params={
        "repo": "secure", "name": "TOPSECRET_VALUE"}).json()["items"] == []

    # prune удаляет отсутствующие файлы и их символы
    r = _index(client, repo="secure", files=[{"path": "app.py", "text": APP_PY}], prune=True)
    j = r.json()
    assert j["removed"] == 2 and j["indexed"] == 0 and j["unchanged"] == 1
    assert client.get("/code/outline", params={
        "repo": "secure", "path": "helpers.py"}).status_code == 404
    assert j["totals"]["files"] == 1
    # после prune старые ссылки не должны указывать на удалённые символы
    refs = client.get("/code/references", params={
        "repo": "secure", "name": "load_profile"}).json()
    assert refs["items"] == []

    # force переиндексирует даже неизменённый файл
    rf = _index(client, repo="secure", files=[{"path": "app.py", "text": APP_PY}], force=True)
    assert rf.json()["indexed"] == 1 and rf.json()["unchanged"] == 0

    # слишком большой файл/пачка
    monkeypatch.setattr(anamnesis, "CODE_MAX_FILE_BYTES", 64)
    big = _index(client, repo="limits", files=[{"path": "big.py", "text": "x = 1\n" * 40}])
    assert big.status_code == 200 and big.json()["indexed"] == 0
    assert big.json()["skipped"][0]["reason"] == "too large"
    monkeypatch.setattr(anamnesis, "CODE_MAX_FILE_BYTES", 262144)
    monkeypatch.setattr(anamnesis, "CODE_MAX_FILES", 1)
    assert _index(client, repo="limits", files=_files()[:2]).status_code == 413
    monkeypatch.setattr(anamnesis, "CODE_MAX_FILES", 2000)
    monkeypatch.setattr(anamnesis, "CODE_MAX_TOTAL_BYTES", 100)
    assert _index(client, repo="limits", files=_files()[:2]).status_code == 413
    monkeypatch.setattr(anamnesis, "CODE_MAX_TOTAL_BYTES", 16777216)

    # валидация имени репозитория, удаление и 404
    assert _index(client, repo="bad name", files=[]).status_code == 400
    assert _index(client, repo="empty", files=[]).status_code == 200
    assert client.delete("/code/repo", params={"name": "empty"}).status_code == 200
    assert client.delete("/code/repo", params={"name": "empty"}).status_code == 404
    assert _index(client, repo="temp", files=_files()).status_code == 200
    d = client.delete("/code/repo", params={"name": "temp"}).json()
    assert d["removed_files"] == 3 and d["removed_symbols"] > 0 and d["removed_edges"] > 0
    names = [x["name"] for x in client.get("/code/repos").json()["items"]]
    assert "temp" not in names and "empty" not in names


def test_code_namespace_is_tenant_isolated(client):
    client.post("/platform/tenants", json={"slug": "acme", "name": "Acme"})
    tok = client.post("/platform/tokens", json={
        "tenant": "acme", "role": "editor", "name": "dev"}).json()["token"]
    h = {"X-Context-Token": tok}
    r = client.post("/code/index", headers=h, json={"repo": "demo", "files": _files()})
    assert r.status_code == 200 and r.json()["indexed"] == 3
    assert client.get("/code/repos", headers=h).json()["items"][0]["name"] == "demo"
    assert client.get("/code/repos").json()["items"] == []
    assert client.get("/code/search", params={"repo": "demo", "q": "loadProfile"}).status_code == 404
    assert client.get("/code/search", headers=h, params={
        "repo": "demo", "q": "loadProfile"}).json()["items"]
    reader = client.post("/platform/tokens", json={
        "tenant": "acme", "role": "reader", "name": "ro"}).json()["token"]
    assert client.get("/code/search", headers={"X-Context-Token": reader}, params={
        "repo": "demo", "q": "loadProfile"}).status_code == 200
    assert client.post("/code/index", headers={"X-Context-Token": reader}, json={
        "repo": "demo", "files": []}).status_code == 403


def test_mcp_code_tools_dispatch(monkeypatch):
    import anamnesis_mcp

    names = {tool["name"] for tool in anamnesis_mcp.TOOLS}
    assert {"code_index", "code_navigate", "platform_whoami"} <= names
    calls = []

    def fake_call(method, path, body=None, params=None):
        calls.append((method, path, body, params))
        return {"ok": True}

    monkeypatch.setattr(anamnesis_mcp, "_call", fake_call)
    anamnesis_mcp._dispatch("code_index", {
        "repo": "demo", "files": [{"path": "a.py", "text": "x=1\n"}], "prune": True})
    assert calls[-1][0] == "POST" and calls[-1][1] == "/code/index"
    assert calls[-1][2]["prune"] is True and calls[-1][2]["files"][0]["path"] == "a.py"
    anamnesis_mcp._dispatch("code_navigate", {
        "action": "callgraph", "repo": "demo", "symbol": "f", "direction": "callers",
        "depth": 3})
    assert calls[-1][1] == "/code/callgraph"
    assert calls[-1][3]["direction"] == "callers" and calls[-1][3]["depth"] == 3
    anamnesis_mcp._dispatch("code_navigate", {
        "action": "context", "repo": "demo", "query": "getUser", "budget": 500})
    assert calls[-1][1] == "/code/context"
    assert calls[-1][3] == {"repo": "demo", "q": "getUser", "budget": 500}
    anamnesis_mcp._dispatch("platform_whoami", {})
    assert calls[-1][1] == "/platform/whoami"
