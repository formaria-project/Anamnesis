"""MemFS: канонический markdown, факты-индекс, история, rollback, экспорт."""
import asyncio
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import zipfile

import pytest

import memfs


def _doc(blocks, title="Документ", kind="topic"):
    lines = ["---", json.dumps({"schema": memfs.SCHEMA, "kind": kind,
                                "title": title}, ensure_ascii=False), "---", ""]
    for b in blocks:
        meta = {"kind": "fact"}
        meta.update({k: v for k, v in b.items() if k != "text"})
        lines.append("<!-- anamnesis:fact " + json.dumps(
            meta, ensure_ascii=False) + " -->")
        lines.append(b["text"])
        lines.append("")
    return "\n".join(lines)


def _write(client, path, content, **extra):
    r = client.put("/memfs/file", params={"path": path},
                   json={"content": content, **extra})
    return r


def _blocks(client, path):
    content = client.get("/memfs/file", params={"path": path}).json()["content"]
    return memfs.parse_markdown(content, default_kind=memfs.kind_for_path(path))


def test_memfs_write_read_update_facts_history_rollback(client):
    path = "topics/infra/power.md"
    content = _doc([{"text": "Сервер на 203.0.113.5 работает"},
                    {"text": "Мощность 450 Вт", "tags": ["power"]}],
                   title="Питание")
    r = _write(client, path, content)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["action"] == "created" and j["rev"] == 1 and j["blocks"] == 2
    fm, bs = _blocks(client, path)
    assert fm["kind"] == "topic" and fm["title"] == "Питание"
    ids = [b["id"] for b in bs]
    assert all(x.startswith("b") and len(x) == 9 for x in ids)
    canonical = client.get("/memfs/file", params={"path": path}).json()["content"]
    assert client.get("/memfs/file", params={"path": path}).json()["content_hash"] == \
        memfs.content_hash(canonical)
    con = client.app and None
    import anamnesis
    con = anamnesis._conn()
    try:
        rows = con.execute(
            "SELECT * FROM facts WHERE source_path LIKE 'memfs://%' ORDER BY id").fetchall()
        assert len(rows) == 2
        assert all(x["source"] == "memfs" and x["topic"] == "infra/power" for x in rows)
        assert rows[0]["source_path"] == f"memfs://{path}#{ids[0]}"
        old_second_fid = int(rows[1]["id"])
        blocks = con.execute("SELECT * FROM memfs_block ORDER BY position").fetchall()
        assert [b["fact_id"] for b in blocks] == [rows[0]["id"], rows[1]["id"]]
    finally:
        con.close()
    # Recall видит производные факты, а markdown — истина.
    got = client.get("/recall", params={
        "q": "Мощность 450", "track_hits": "false"}).json()["items"]
    assert any("Мощность 450" in x["text"] for x in got)
    # Без base_rev существующий файл менять нельзя.
    assert _write(client, path, canonical).status_code == 400
    wrong = _write(client, path, canonical, base_rev=99)
    assert wrong.status_code == 409
    detail = wrong.json()["detail"]
    assert detail["code"] == "rev_conflict" and detail["current_rev"] == 1
    assert _write(client, path, canonical, base_rev=1).json()["action"] == "unchanged"

    con = anamnesis._conn()
    try:
        con.execute(
            "UPDATE facts SET use_count=4, last_used_at=? WHERE id=?",
            ("2026-12-20T00:00:00+00:00", old_second_fid))
        con.commit()
    finally:
        con.close()
    # Меняем текст второго блока: старый факт гаснет, новый живёт, hits/revision переносятся.
    fm2, bs2 = fm, [dict(b) for b in bs]
    bs2[1]["text"] = "Мощность 600 Вт"
    content2 = memfs.render_markdown(fm2, bs2)
    r2 = _write(client, path, content2, base_rev=1, message="новая мощность")
    assert r2.status_code == 200, r2.text
    assert r2.json()["action"] == "updated" and r2.json()["rev"] == 2
    con = anamnesis._conn()
    try:
        live = con.execute("SELECT * FROM facts WHERE source='memfs' AND invalid_at IS NULL "
                           "ORDER BY id").fetchall()
        old = con.execute("SELECT * FROM facts WHERE id=?", (old_second_fid,)).fetchone()
        assert len(live) == 2
        new = [x for x in live if x["text"] == "Мощность 600 Вт"][0]
        assert new["revision_count"] == 1
        assert new["use_count"] == 4, "счётчик обращений переезжает на новую запись"
        assert new["last_used_at"] == "2026-12-20T00:00:00+00:00"
        assert old["text"] == "Мощность 450 Вт" and old["invalid_at"]
        assert old["superseded_by"] == new["id"]
        assert new["source_path"] == old["source_path"]
        assert con.execute("SELECT count(*) c FROM facts WHERE source='memfs'"
                           ).fetchone()["c"] == 3
    finally:
        con.close()
    # Метаданные без смены текста обновляют тот же факт.
    fm3, bs3 = fm2, [dict(b) for b in bs2]
    bs3[0]["pinned"] = True
    bs3[0]["priority"] = 90
    bs3[0]["tags"] = ["infra"]
    r3 = _write(client, path, memfs.render_markdown(fm3, bs3), base_rev=2)
    assert r3.json()["action"] == "updated" and r3.json()["blocks"] == 2
    con = anamnesis._conn()
    try:
        first = con.execute(
            "SELECT * FROM facts WHERE source_path=?",
            (f"memfs://{path}#{ids[0]}",)).fetchone()
        assert first["pinned"] == 1 and first["priority"] == 90
        assert first["tags"] == "infra" and first["invalid_at"] is None
        assert con.execute("SELECT count(*) c FROM facts WHERE source='memfs'"
                           ).fetchone()["c"] == 3
    finally:
        con.close()

    hist = client.get("/memfs/history", params={"path": path}).json()
    assert hist["current_rev"] == 3 and hist["total"] == 3
    assert [x["rev"] for x in hist["items"]] == [3, 2, 1]
    diff = client.get("/memfs/diff", params={
        "path": path, "from_rev": 1, "to_rev": 2}).json()
    assert diff["changed"] is True
    assert "Мощность 450 Вт" in diff["diff"] and "Мощность 600 Вт" in diff["diff"]
    assert diff["added"] == 1 and diff["removed"] == 1
    assert client.get("/memfs/diff", params={
        "path": path, "to_rev": 99}).status_code == 404

    # Rollback создаёт новую ревизию, а не переписывает историю.
    rb = client.post("/memfs/rollback", params={"path": path},
                     json={"to_rev": 1, "base_rev": 3}).json()
    assert rb["action"] == "updated" and rb["rev"] == 4
    fm4, bs4 = _blocks(client, path)
    assert bs4[1]["text"] == "Мощность 450 Вт"
    assert bs4[0]["pinned"] is False
    con = anamnesis._conn()
    try:
        live = con.execute("SELECT text FROM facts WHERE source='memfs' AND invalid_at IS NULL "
                           "ORDER BY id").fetchall()
        assert {x["text"] for x in live} == {"Сервер на 203.0.113.5 работает",
                                              "Мощность 450 Вт"}
        assert con.execute("SELECT count(*) c FROM facts WHERE source='memfs'"
                           ).fetchone()["c"] == 3
    finally:
        con.close()
    assert client.post("/memfs/rollback", params={"path": path},
                       json={"to_rev": 1, "base_rev": 4}).json()["action"] == "unchanged"
    assert client.get("/memfs/history", params={"path": path}).json()["total"] == 4

    # Удаление — tombstone, idempotent; возврат из tombstone — rollback.
    assert client.delete("/memfs/file", params={"path": path}).status_code == 400
    dd = client.delete("/memfs/file", params={"path": path, "base_rev": 4}).json()
    assert dd["deleted"] == 1 and dd["rev"] == 5
    assert client.get("/memfs/file", params={"path": path}).status_code == 404
    assert client.get("/memfs/file", params={"path": path, "rev": 5}).json()["content"] == ""
    assert client.delete("/memfs/file", params={"path": path, "base_rev": 5}).json()["deleted"] == 0
    con = anamnesis._conn()
    try:
        assert con.execute("SELECT count(*) c FROM facts WHERE source='memfs' "
                           "AND invalid_at IS NULL").fetchone()["c"] == 0
        assert con.execute("SELECT count(*) c FROM memfs_block WHERE retired_at IS NULL"
                           ).fetchone()["c"] == 0
    finally:
        con.close()
    rb2 = client.post("/memfs/rollback", params={"path": path},
                      json={"to_rev": 1, "base_rev": 5}).json()
    assert rb2["rev"] == 6
    assert client.get("/memfs/file", params={"path": path}).status_code == 200
    assert client.get("/memfs/file", params={"path": "x"}).status_code in (400, 404)
    assert _write(client, "../escape.md", "x").status_code == 400
    assert _write(client, "README.md", "x").status_code == 400
    assert _write(client, "topics/a.md", "not markdown").status_code == 400


def test_memfs_export_deterministic_and_git(client):
    assert client.post("/remember", json={
        "text": "Нативный факт для inbox", "topic": "general", "kind": "fact",
        "embed": False}).status_code == 200
    assert _write(client, "topics/t1.md", _doc([{"text": "Первый факт"}])).status_code == 200
    assert _write(client, "profile.md", _doc([{"text": "Любит чай"}],
                                            kind="profile", title="Профиль")).status_code == 200
    j1 = client.get("/memfs/export", params={"format": "json", "scope": "all"}).json()
    j2 = client.get("/memfs/export", params={"format": "json", "scope": "all"}).json()
    assert j1 == j2
    files = j1["files"]
    assert "topics/t1.md" in files and "profile.md" in files
    assert ".anamnesis/manifest.json" in files and "README.md" in files
    assert "inbox/general.md" in files
    manifest = json.loads(files[".anamnesis/manifest.json"])
    assert manifest["schema"] == memfs.SCHEMA
    for fmt, mt in (("tar", "application/x-tar"), ("tar.gz", "application/gzip"),
                    ("zip", "application/zip")):
        a = client.get("/memfs/export", params={"format": fmt, "scope": "docs"})
        b = client.get("/memfs/export", params={"format": fmt, "scope": "docs"})
        assert a.status_code == 200 and a.content == b.content
        assert a.headers["content-type"].startswith(mt)
        assert a.headers["x-memfs-commit"] == str(j1["commit"])
        assert a.headers["x-memfs-tree-hash"] == j1["tree_hash"]
    z = client.get("/memfs/export", params={"format": "zip"}).content
    with zipfile.ZipFile(io.BytesIO(z)) as zf:
        assert "topics/t1.md" in zf.namelist()
        assert "inbox/general.md" not in zf.namelist()
    g = client.get("/memfs/export", params={"format": "git-bare-tar"})
    g2 = client.get("/memfs/export", params={"format": "git-bare-tar"})
    assert g.status_code == 200 and g.content == g2.content
    assert g.headers["content-type"] == "application/gzip"
    with tempfile.TemporaryDirectory(prefix="memfs-git-") as td:
        with tarfile.open(fileobj=io.BytesIO(g.content), mode="r:gz") as tf:
            tf.extractall(td, filter="data")
        roots = [x for x in os.listdir(td) if x.endswith(".git")]
        assert len(roots) == 1
        repo = os.path.join(td, roots[0])
        git = shutil.which("git")
        if git:
            fsck = subprocess.run([git, "--git-dir", repo, "fsck", "--full"],
                                  capture_output=True, text=True, encoding="utf-8")
            assert fsck.returncode == 0, fsck.stderr
            log = subprocess.run([git, "--git-dir", repo, "log", "--format=%s", "main"],
                                 capture_output=True, text=True, encoding="utf-8")
            assert log.returncode == 0
            assert len(log.stdout.strip().splitlines()) == 2
            show = subprocess.run([git, "--git-dir", repo, "show", "main:topics/t1.md"],
                                  capture_output=True, text=True, encoding="utf-8")
            assert show.returncode == 0 and "Первый факт" in show.stdout

    # Второй коммит — история из двух снимков.
    fm, bs = _blocks(client, "topics/t1.md")
    bs[0]["text"] = "Первый факт изменён"
    assert _write(client, "topics/t1.md", memfs.render_markdown(fm, bs),
                  base_rev=1).status_code == 200
    g3 = client.get("/memfs/export", params={"format": "git-bare-tar"}).content
    with tempfile.TemporaryDirectory(prefix="memfs-git-") as td:
        with tarfile.open(fileobj=io.BytesIO(g3), mode="r:gz") as tf:
            tf.extractall(td, filter="data")
        repo = os.path.join(td, [x for x in os.listdir(td) if x.endswith(".git")][0])
        git = shutil.which("git")
        if git:
            log = subprocess.run([git, "--git-dir", repo, "log", "--format=%s", "main"],
                                 capture_output=True, text=True, encoding="utf-8")
            assert len(log.stdout.strip().splitlines()) == 3
            assert subprocess.run([git, "--git-dir", repo, "fsck", "--full"],
                                  capture_output=True).returncode == 0


def test_memfs_import_merge_replace_archive_and_conflicts(client):
    a = "topics/import-a.md"
    b = "topics/import-b.md"
    ma = _doc([{"text": "Импорт A"}])
    mb = _doc([{"text": "Импорт B"}])
    assert _write(client, a, ma).status_code == 200
    assert _write(client, b, mb).status_code == 200
    ma = client.get("/memfs/file", params={"path": a}).json()["content"]
    mb = client.get("/memfs/file", params={"path": b}).json()["content"]
    c0 = client.get("/memfs/export", params={"format": "json", "scope": "docs"}).json()["commit"]
    # dry-run не меняет БД и не создаёт коммит.
    new_c = _doc([{"text": "Импорт C"}])
    d = client.post("/memfs/import", json={
        "files": [{"path": "topics/import-c.md", "content": new_c}],
        "mode": "merge", "base_commit": c0, "dry_run": True})
    assert d.status_code == 200, d.text
    assert d.json()["dry_run"] is True and d.json()["changed"] == 1
    assert client.get("/memfs/file", params={"path": "topics/import-c.md"}).status_code == 404
    # base_commit mismatch → 409, force разрешает.
    bad = client.post("/memfs/import", json={
        "files": [{"path": "topics/import-c.md", "content": new_c}],
        "mode": "merge", "base_commit": c0 - 1})
    assert bad.status_code == 409 and bad.json()["detail"]["code"] == "base_commit_conflict"
    ok = client.post("/memfs/import", json={
        "files": [{"path": "topics/import-c.md", "content": new_c},
                  {"path": a, "content": ma}],
        "mode": "merge", "base_commit": c0, "message": "пакет C"})
    assert ok.status_code == 200, ok.text
    j = ok.json()
    assert j["action"] == "imported" and j["changed"] == 1
    assert client.get("/memfs/file", params={"path": "topics/import-c.md"}).status_code == 200
    assert client.get("/memfs/file", params={"path": b}).status_code == 200
    new_c = client.get("/memfs/file", params={"path": "topics/import-c.md"}).json()["content"]
    assert client.post("/memfs/import", json={
        "files": [{"path": "topics/import-c.md", "content": new_c}],
        "mode": "merge", "base_commit": j["commit_id"]}).json()["action"] == "noop"
    # replace удаляет не перечисленные живые документы одним коммитом.
    rep = client.post("/memfs/import", json={
        "files": [{"path": "topics/import-b.md", "content": mb}],
        "mode": "replace", "base_commit": j["commit_id"]})
    assert rep.status_code == 200, rep.text
    assert rep.json()["changed"] == 2
    assert client.get("/memfs/file", params={"path": b}).status_code == 200
    assert client.get("/memfs/file", params={"path": a}).status_code == 404
    assert client.get("/memfs/file", params={"path": "topics/import-c.md"}).status_code == 404
    # JSON: read-only путь — 400.
    assert client.post("/memfs/import", json={
        "files": [{"path": "README.md", "content": "x"}], "mode": "merge"}).status_code == 400
    # zip: read-only игнорируется, обычный файл импортируется; zip-slip отвергается.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("topics/from-zip.md", _doc([{"text": "Из архива"}]))
        zf.writestr("README.md", "generated")
        zf.writestr(".anamnesis/manifest.json", "{}")
    rr = client.post("/memfs/import", params={"mode": "merge", "force": "true"},
                     content=buf.getvalue(), headers={"Content-Type": "application/zip"})
    assert rr.status_code == 200, rr.text
    assert rr.json()["ignored"] and "README.md" in rr.json()["ignored"]
    assert client.get("/memfs/file", params={"path": "topics/from-zip.md"}).status_code == 200
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../evil.md", "x")
    assert client.post("/memfs/import", params={"force": "true"},
                       content=evil.getvalue(),
                       headers={"Content-Type": "application/zip"}).status_code == 400
    # Обычный timestamp/генерируемый путь дерева не считается ошибкой.
    assert client.get("/memfs/export", params={"format": "json"}).json()["files"].get(
        "topics/from-zip.md")


def test_memfs_ownership_guards_and_readonly_projections(client):
    path = "profile.md"
    content = _doc([{"text": "Предпочитает тёмную тему", "tags": ["ui"]}],
                   kind="profile", title="Профиль")
    assert _write(client, path, content).status_code == 200
    import anamnesis
    con = anamnesis._conn()
    try:
        fid = int(con.execute(
            "SELECT id FROM facts WHERE source='memfs' AND text LIKE 'Предпочитает%'"
        ).fetchone()["id"])
        source_path = con.execute("SELECT source_path FROM facts WHERE id=?",
                                  (fid,)).fetchone()["source_path"]
    finally:
        con.close()
    # /forget по id/теме, /pin, /verify не трогают memfs-факты.
    for method, url, kw in (
            ("delete", "/forget", {"params": {"id": fid}}),
            ("delete", "/forget", {"params": {"topic": "profile"}}),
            ("post", "/pin", {"params": {"id": fid}}),
            ("post", "/verify", {"json": {"ids": [fid], "action": "outdated"}})):
        r = getattr(client, method)(url, **kw)
        assert r.status_code == 409, (url, r.text)
        assert r.json()["detail"]["code"] == "memfs_owned"
    assert client.post("/source/version", params={"path": source_path},
                       json={"items": [], "hash": "x"}).status_code == 400
    assert client.post("/source/forget", params={"path": source_path}).status_code == 400
    # Нативный /remember с тем же текстом создаёт отдельный нативный факт.
    r = client.post("/remember", json={"text": "Предпочитает тёмную тему",
                                       "topic": "profile", "kind": "fact",
                                       "embed": False})
    assert r.status_code == 200 and r.json()["action"] == "inserted"
    assert r.json()["id"] != fid
    # Нативный факт всё ещё можно удалить.
    assert client.delete("/forget", params={"id": r.json()["id"]}).status_code == 200
    assert client.get("/memfs/file", params={"path": path}).status_code == 200
    # Read-only проекции: README и inbox.
    readme = client.get("/memfs/file", params={"path": "README.md"})
    assert readme.status_code == 200 and memfs.SCHEMA in readme.json()["content"]
    tree = client.get("/memfs/tree", params={"include": "docs,service"}).json()
    paths = {x["path"] for x in tree["items"]}
    assert path in paths and ".anamnesis/format.json" in paths
    assert "inbox/general.md" not in paths  # нет нативных фактов
    client.post("/remember", json={"text": "Нативный факт для inbox",
                                   "topic": "infra", "kind": "fact", "embed": False})
    tree_all = client.get("/memfs/tree", params={"include": "all"}).json()
    paths2 = {x["path"] for x in tree_all["items"]}
    assert "inbox/infra.md" in paths2
    assert any(p.startswith("streams/fact/") for p in paths2)
    ro_file = client.get("/memfs/file", params={"path": "inbox/infra.md"}).json()
    assert ro_file["readonly"] is True and "Нативный факт для inbox" in ro_file["content"]
    assert client.get("/memfs/file", params={"path": "inbox/nope.md"}).status_code == 404
    assert client.put("/memfs/file", params={"path": "inbox/infra.md"},
                      json={"content": "x"}).status_code == 400
    # Поиск по блокам без эмбеддингов.
    sr = client.get("/memfs/search", params={"q": "тёмную тему"}).json()
    assert sr["count"] == 1 and sr["items"][0]["path"] == path
    assert client.get("/memfs/search", params={"q": "тёмную отсутствует"}).json()["count"] == 0


def test_memfs_scopes_import_admin(client):
    assert client.post("/platform/tenants", json={"slug": "mfscope"}).status_code == 200
    editor = client.post("/platform/tokens", json={
        "tenant": "mfscope", "role": "editor", "name": "e"}).json()["token"]
    admin = client.post("/platform/tokens", json={
        "tenant": "mfscope", "role": "admin", "name": "a"}).json()["token"]
    eh = {"X-Context-Token": editor}
    ah = {"X-Context-Token": admin}
    content = _doc([{"text": "Файл в тенанте"}])
    assert client.put("/memfs/file", headers=eh, params={"path": "topics/t.md"},
                      json={"content": content}).status_code == 200
    body = {"files": [{"path": "topics/u.md", "content": content}], "mode": "merge",
            "force": True}
    assert client.post("/memfs/import", headers=eh, json=body).status_code == 403
    assert client.post("/memfs/import", headers=ah, json=body).status_code == 200
    assert client.get("/memfs/file", headers=ah, params={
        "path": "topics/u.md"}).status_code == 200
    assert client.get("/memfs/file", params={"path": "topics/u.md"}).status_code == 404


def test_memfs_llm_candidates_queue_and_consolidation_exclude_derived(client, monkeypatch):
    import anamnesis
    path = "topics/llmguard.md"
    content = _doc([{"text": "Производный факт MemFS для LLM-проверки"}])
    r = _write(client, path, content)
    assert r.status_code == 200, r.text
    fid = r.json()["fact_ids"][0] if r.json().get("fact_ids") else None
    if fid is None:
        rid = client.get("/memfs/file", params={"path": path}).json()["rev"]
        con = anamnesis._conn()
        try:
            fid = int(con.execute(
                "SELECT id FROM facts WHERE source='memfs' AND source_path LIKE ? "
                "AND invalid_at IS NULL", (f"memfs://{path}#%",)).fetchone()["id"])
        finally:
            con.close()
    topic = memfs.topic_for_doc(path)
    native = client.post("/remember", json={
        "text": "Нативный сосед для кандидатов", "topic": topic,
        "kind": "fact", "embed": False}).json()["id"]
    monkeypatch.setattr(anamnesis, "LLM_ENABLED", True)
    monkeypatch.setattr(anamnesis, "LLM_AUTO", True)
    assert anamnesis._llm_enqueue_fact(fid) == 0
    con = anamnesis._conn()
    try:
        fact = dict(con.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone())
        cands = anamnesis._llm_candidates(con, fid, fact, limit=10)
        assert fid not in {c["id"] for c in cands}
        assert native in {c["id"] for c in cands}
        # Dream не выбирает тему, где после исключения MemFS осталось < 2 фактов.
        picked = anamnesis._llm_dream_pick(con)
        if picked is not None:
            assert fid not in {x["id"] for x in picked["facts"]}
    finally:
        con.close()
    res = asyncio.run(anamnesis._llm_consolidate_fact(fid, dry_run=True))
    assert res["status"] == "skipped" and res["applied"] is False
    assert "MemFS" in res["reason"]
