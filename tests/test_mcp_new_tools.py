"""MCP-инструменты профиля, таймлайна и MemFS (без сети)."""
import base64
import json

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
