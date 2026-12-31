"""MCP-инструменты профиля, таймлайна и MemFS (без сети)."""
import base64
import json

import pytest

import anamnesis_mcp as mcp


def test_new_mcp_tools_are_advertised():
    names = {t["name"] for t in mcp.TOOLS}
    assert {"memory_profile", "memory_timeline", "memory_fs"} <= names
    fs = [t for t in mcp.TOOLS if t["name"] == "memory_fs"][0]
    schema = fs["inputSchema"]["properties"]
    assert "rollback" in schema["action"]["enum"]
    assert "import" in schema["action"]["enum"]
    assert schema["format"]["enum"] == ["json", "tar", "tar.gz", "zip", "git-bare-tar"]


def test_profile_and_timeline_dispatch(monkeypatch):
    calls = []

    def fake(method, path, body=None, params=None):
        calls.append((method, path, body, params))
        return {"ok": True}

    monkeypatch.setattr(mcp, "_call", fake)
    mcp._dispatch("memory_profile", {"action": "set", "topic": "user",
                                     "sub_topic": "city", "value": "Лион",
                                     "confidence": 0.8})
    assert calls[-1] == ("POST", "/profile/slot", {
        "topic": "user", "sub_topic": "city", "value": "Лион",
        "confidence": 0.8}, None)
    mcp._dispatch("memory_profile", {"action": "list", "topic_prefix": "u",
                                     "limit": 5})
    assert calls[-1][0:2] == ("GET", "/profile")
    assert calls[-1][3] == {"limit": 5, "topic_prefix": "u"}
    mcp._dispatch("memory_profile", {"action": "clear", "all": True})
    assert calls[-1][0:2] == ("DELETE", "/profile") and calls[-1][3] == {"all": "true"}
    mcp._dispatch("memory_timeline", {"action": "add", "occurred_at": "2026-03-01",
                                      "title": "T", "fact_ids": [1]})
    assert calls[-1][0:2] == ("POST", "/timeline")
    assert calls[-1][2]["fact_ids"] == [1] and calls[-1][2]["detail"] == ""
    mcp._dispatch("memory_timeline", {"action": "list", "from": "2026-01-01",
                                      "fact_id": 3, "limit": 10})
    assert calls[-1][0:2] == ("GET", "/timeline")
    assert calls[-1][3] == {"from": "2026-01-01", "fact_id": 3, "limit": 10}
    mcp._dispatch("memory_timeline", {"action": "update", "id": 4,
                                      "title": "New", "fact_ids": []})
    assert calls[-1][0:2] == ("PATCH", "/timeline/event")
    assert calls[-1][3] == {"id": 4}
    assert calls[-1][2] == {"title": "New", "fact_ids": []}


def test_memfs_dispatch_json_and_binary_export(monkeypatch):
    calls = []

    def fake(method, path, body=None, params=None):
        calls.append((method, path, body, params))
        return {"ok": True, "items": []}

    def fake_raw(method, path, body=None, params=None,
                 raw_body=None, content_type=None):
        calls.append((method, path, body, params, raw_body, content_type))
        if method == "POST":
            return b'{"ok": true, "action": "imported"}', {
                "content-type": "application/json"}
        return b"tar-bytes", {"content-type": "application/gzip",
                              "content-disposition": 'attachment; filename="x.git.tar.gz"',
                              "x-memfs-commit": "7", "x-memfs-tree-hash": "abc"}

    monkeypatch.setattr(mcp, "_call", fake)
    monkeypatch.setattr(mcp, "_call_raw", fake_raw)
    mcp._dispatch("memory_fs", {"action": "write", "path": "topics/a.md",
                                "content": "x", "base_rev": 2, "message": "m"})
    assert calls[-1][0:2] == ("PUT", "/memfs/file")
    assert calls[-1][3] == {"path": "topics/a.md"}
    assert calls[-1][2] == {"content": "x", "force": False, "base_rev": 2, "message": "m"}
    mcp._dispatch("memory_fs", {"action": "import", "files": [
        {"path": "topics/b.md", "content": "y"}], "mode": "replace",
        "dry_run": True})
    assert calls[-1][0:2] == ("POST", "/memfs/import")
    assert calls[-1][2]["mode"] == "replace" and calls[-1][2]["dry_run"] is True
    mcp._dispatch("memory_fs", {"action": "export", "format": "git-bare-tar"})
    raw_call = calls[-1]
    assert raw_call[0:2] == ("GET", "/memfs/export")
    assert raw_call[3] == {"format": "git-bare-tar", "scope": "docs"}
    result = json.loads(mcp._dispatch("memory_fs", {
        "action": "export", "format": "git-bare-tar"}))
    assert result["bytes"] == 9
    assert base64.b64decode(result["base64"]) == b"tar-bytes"
    assert result["filename"] == "x.git.tar.gz"
    assert result["commit"] == "7" and result["tree_hash"] == "abc"
    mcp._dispatch("memory_fs", {"action": "import", "archive_base64":
                                base64.b64encode(b"zip-bytes").decode("ascii"),
                                "content_type": "application/zip", "force": True})
    assert calls[-1][4] == b"zip-bytes" and calls[-1][5] == "application/zip"
    assert calls[-1][3]["force"] is True


def test_memory_scope_tools_advertised():
    tools = {t["name"]: t["inputSchema"]["properties"] for t in mcp.TOOLS}
    search = tools["memory_search"]
    for key in ("agent_id", "episode_id", "kind", "tags", "source",
                "created_from", "created_to", "occurred_from", "occurred_to",
                "metadata"):
        assert key in search, key
    assert "metadata" in tools["memory_write"]
    assert "episode_id" in tools["memory_write"]
    assert "agent_id" in tools["memory_forget"]
    assert "episode_id" in tools["memory_forget"]
    assert "min_score" in search and "track_hits" in search
    fb_tool = next(t for t in mcp.TOOLS if t["name"] == "memory_feedback")
    assert fb_tool["inputSchema"]["required"] == ["id", "verdict"]
    assert fb_tool["inputSchema"]["properties"]["verdict"]["enum"] == [
        "useful", "wrong"]


def test_memory_scope_dispatch(monkeypatch):
    calls = []

    def fake(method, path, body=None, params=None):
        calls.append((method, path, body, params))
        if path == "/recall":
            return {"context": "ctx", "tokens_est": 1, "vectors": 0}
        if path == "/remember":
            return {"id": 7, "action": "created"}
        return {"ok": True, "deleted": 2, "count": 2}

    monkeypatch.setattr(mcp, "_call", fake)
    text = mcp._dispatch("memory_search", {
        "query": "q", "agent_id": "alpha", "episode_id": "ep-1",
        "kind": "fact", "tags": ["red", "blue"], "source": "agent",
        "created_from": "2026-01-01", "created_to": "2026-02-01T00:00:00Z",
        "occurred_from": "2026-01-02", "occurred_to": "2026-01-03",
        "metadata": {"env": "prod", "n": 5, "flag": True, "s": "true",
                     "none": None}})
    assert text.startswith("ctx")
    assert calls[-1][0:2] == ("GET", "/recall")
    params = calls[-1][3]
    assert params["agent_id"] == "alpha" and params["episode_id"] == "ep-1"
    assert params["kind"] == "fact" and params["source"] == "agent"
    assert params["tags"] == ["red", "blue"]
    assert params["created_from"] == "2026-01-01"
    assert params["created_to"] == "2026-02-01T00:00:00Z"
    # Строка "true" остаётся строкой: сервер разбирает значение как JSON.
    assert params["metadata.env"] == '"prod"'
    assert params["metadata.n"] == "5"
    assert params["metadata.flag"] == "true"
    assert params["metadata.s"] == '"true"'
    assert params["metadata.none"] == "null"
    # Без фильтров тело запроса прежнее — старые клиенты не ломаются.
    mcp._dispatch("memory_search", {"query": "q"})
    assert calls[-1][3] == {"q": "q", "limit": 6, "budget": 800}
    mcp._dispatch("memory_search", {"query": "q", "min_score": 0.05,
                                    "track_hits": True})
    assert calls[-1][3] == {"q": "q", "limit": 6, "budget": 800,
                            "min_score": 0.05, "track_hits": "true"}
    with pytest.raises(ValueError):
        mcp._dispatch("memory_search", {"query": "q", "metadata": {"x": [1]}})
    with pytest.raises(ValueError):
        mcp._dispatch("memory_search", {"query": "q", "metadata": "x"})

    def fake_feedback(method, path, body=None, params=None):
        calls.append((method, path, body, params))
        return {"ok": True, "id": body["id"], "verdict": body["verdict"],
                "useful_count": 1, "wrong_count": 0, "feedback_multiplier": 1.25}

    monkeypatch.setattr(mcp, "_call", fake_feedback)
    out = mcp._dispatch("memory_feedback", {"id": 7, "verdict": "useful"})
    assert calls[-1] == ("POST", "/feedback",
                         {"id": 7, "verdict": "useful"}, None)
    assert "useful=1" in out and "1.25" in out
    with pytest.raises(ValueError):
        mcp._dispatch("memory_feedback", {"id": 7, "verdict": "maybe"})
    with pytest.raises(ValueError):
        mcp._dispatch("memory_feedback", {"verdict": "useful"})
    monkeypatch.setattr(mcp, "_call", fake)

    assert mcp._dispatch("memory_write", {
        "text": "T", "agent_id": "alpha", "episode_id": "ep",
        "metadata": {"env": "prod"}}).startswith("stored id=7")
    body = calls[-1][2]
    assert calls[-1][0:2] == ("POST", "/remember")
    assert body["agent_id"] == "alpha" and body["episode_id"] == "ep"
    assert body["metadata"] == {"env": "prod"}
    mcp._dispatch("memory_write", {"text": "T"})
    body = calls[-1][2]
    assert "agent_id" not in body and "episode_id" not in body
    assert "metadata" not in body

    assert "deleted 2" in mcp._dispatch("memory_forget", {"agent_id": "alpha"})
    assert calls[-1][0:2] == ("DELETE", "/forget")
    assert calls[-1][3] == {"agent_id": "alpha"}
    assert "would delete 2" in mcp._dispatch(
        "memory_forget", {"episode_id": "ep", "dry_run": True})
    assert calls[-1][3] == {"episode_id": "ep", "dry_run": "true"}
    with pytest.raises(ValueError):
        mcp._dispatch("memory_forget", {})


def test_call_url_encodes_repeated_tags_and_metadata(monkeypatch):
    seen = []

    class _Resp:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(req, timeout=0):
        seen.append(req.full_url)
        return _Resp()

    monkeypatch.setattr(mcp.urllib.request, "urlopen", fake_urlopen)
    mcp._call("GET", "/recall", params={
        "q": "x y", "tags": ["a", "b"], "metadata.env": '"prod"',
        "metadata.n": "5"})
    url = seen[-1]
    assert "/recall?" in url
    assert "tags=a&tags=b" in url, url
    assert "metadata.env=%22prod%22" in url, url
    assert "metadata.n=5" in url, url
    assert "q=x+y" in url or "q=x%20y" in url, url


def test_work_mcp_tools_advertised():
    tools = {t["name"]: t for t in mcp.TOOLS}
    assert {"work_ready", "work_create", "work_update", "work_checkpoint",
            "work_link_session"} <= set(tools)
    assert tools["work_ready"]["inputSchema"]["properties"]["project"]
    assert "title" in tools["work_create"]["inputSchema"]["required"]
    assert "task_id" in tools["work_update"]["inputSchema"]["required"]
    assert tools["work_checkpoint"]["inputSchema"]["properties"]["data"]["type"] == "object"
    assert tools["work_link_session"]["inputSchema"]["properties"]["role"]["enum"] == [
        "primary", "supporting"]


def test_work_mcp_tools_dispatch(monkeypatch):
    calls = []

    def fake(method, path, body=None, params=None):
        calls.append((method, path, body, params))
        return {"ok": True, "items": [], "task": {"id": 1}}

    monkeypatch.setattr(mcp, "_call", fake)
    mcp._dispatch("work_ready", {"project": "alpha", "kind": "task",
                                 "assignee_agent": "", "agent_id": "agent-1",
                                 "parent_id": 3, "limit": 5, "offset": 2})
    assert calls[-1] == ("GET", "/work/ready", None, {
        "project": "alpha", "kind": "task", "agent_id": "agent-1",
        "parent_id": 3, "limit": 5, "offset": 2})
    mcp._dispatch("work_create", {"project": "alpha", "title": "Сделать",
                                  "kind": "bug", "priority": 7,
                                  "unknown": "ignored"})
    assert calls[-1][0:2] == ("POST", "/work/tasks")
    assert calls[-1][2] == {"project": "alpha", "kind": "bug",
                            "title": "Сделать", "priority": 7}
    with pytest.raises(ValueError):
        mcp._dispatch("work_create", {"project": "alpha"})
    mcp._dispatch("work_update", {"task_id": 4, "title": "Новое",
                                  "parent_id": None, "version": 2,
                                  "unknown": "ignored"})
    assert calls[-1] == ("PATCH", "/work/tasks/4", {
        "parent_id": None, "title": "Новое", "version": 2}, None)
    with pytest.raises(ValueError):
        mcp._dispatch("work_update", {"title": "x"})
    mcp._dispatch("work_checkpoint", {
        "task_id": 4, "body": "Проверено", "data": {"note": "x"},
        "current": 2, "total": 5, "episode_id": "ep-7", "version": 3})
    assert calls[-1] == ("POST", "/work/tasks/4/events", {
        "kind": "checkpoint", "body": "Проверено", "episode_id": "ep-7",
        "version": 3, "data": {"note": "x", "current": 2, "total": 5}}, None)
    mcp._dispatch("work_checkpoint", {"task_id": 4, "kind": "progress"})
    assert calls[-1][2] == {"kind": "progress"}
    mcp._dispatch("work_link_session", {
        "task_id": 4, "episode_id": "ep-7", "role": "supporting",
        "agent_id": "agent-1", "title": "Сессия", "version": 3})
    assert calls[-1] == ("POST", "/work/tasks/4/sessions", {
        "episode_id": "ep-7", "role": "supporting", "agent_id": "agent-1",
        "title": "Сессия", "version": 3}, None)
    with pytest.raises(ValueError):
        mcp._dispatch("work_link_session", {"task_id": 4})
    with pytest.raises(ValueError):
        mcp._dispatch("work_checkpoint", {"task_id": 4, "data": []})
