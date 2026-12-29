"""WP-4: безопасное удаление — dry_run у /forget и обратимый архив.

Проверяем контракт, а не реализацию:
- DELETE /forget?dry_run=true только показывает, что уйдёт; сам /forget остаётся
  жёстким erase (включая архивные строки);
- POST /archive скрывает запись из обычной выдачи (recall, source, context,
  episode, graph, links, MemFS-проекций), но не удаляет её; POST /restore
  возвращает запись;
- архив не участвует в дедупликации, near-dup/semantic-слиянии, maintenance и
  /dedupe; новая активная запись с тем же текстом не подтверждает архивную;
- миграция добавляет archived_at и частичный ux_facts на старой базе.
"""
import asyncio
import json
import re
import sqlite3

import pytest

import anamnesis
import memfs


def _remember(client, text, **kw):
    r = client.post("/remember", json={"text": text, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def _remember_raw(text, topic="wp4/raw", kind="fact", sha="", **kw):
    item = anamnesis.RememberIn(text=text, topic=topic, kind=kind, **kw)
    return asyncio.run(anamnesis._remember_one(item, strict=True, sha=sha))


def _row(fid):
    con = anamnesis._conn()
    try:
        row = con.execute("SELECT * FROM facts WHERE id=?", (int(fid),)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def _set_fields(fid, **fields):
    con = anamnesis._conn()
    try:
        sets = ", ".join(f"{k}=?" for k in fields)
        con.execute(f"UPDATE facts SET {sets} WHERE id=?",
                    (*fields.values(), int(fid)))
        con.commit()
    finally:
        con.close()


def _count(sql, params=()):
    con = anamnesis._conn()
    try:
        return con.execute(sql, params).fetchone()[0]
    finally:
        con.close()


def _hash_owner(sha):
    con = anamnesis._conn()
    try:
        row = con.execute("SELECT fact_id FROM fact_hash WHERE sha=?",
                          (sha,)).fetchone()
        return int(row["fact_id"]) if row else None
    finally:
        con.close()


def _archive(client, **params):
    r = client.post("/archive", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _restore(client, **params):
    r = client.post("/restore", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _insert_fact(text, topic, kind="fact", source_path="", archived_at="",
                 source="manual"):
    """Прямая вставка строки facts + fact_keys в обход дедупликации /remember."""
    now = anamnesis._now()
    con = anamnesis._conn()
    try:
        cur = con.execute(
            "INSERT INTO facts(topic,kind,text,source,created_at,updated_at,"
            "source_path,archived_at) VALUES(?,?,?,?,?,?,?,?) RETURNING id",
            (topic, kind, text, source, now, now, source_path, archived_at))
        fid = int(cur.fetchone()["id"])
        con.execute("INSERT INTO fact_keys(fact_id,nkey,kind) VALUES(?,?,?)",
                    (fid, anamnesis._nkey(text), kind))
        con.commit()
    finally:
        con.close()
    return fid


def _vec(*main):
    import math
    vec = list(main) + [0.0] * (anamnesis.EMBED_DIM - len(main))
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


OLD = "2000-01-01T00:00:00+00:00"
PAST = "2020-01-01T00:00:00+00:00"


# ---------------------------------------------------------------------------
# /forget: dry_run не меняет базу, настоящее удаление остаётся жёстким.
# ---------------------------------------------------------------------------

def test_forget_dry_run_by_id_and_topic_changes_nothing(client):
    a = _remember(client, "Запись один для предпросмотра удаления WP4F-1",
                  topic="wp4/forget")["id"]
    b = _remember(client, "Запись два для предпросмотра удаления WP4F-2",
                  topic="wp4/forget")["id"]
    c = _remember(client, "Чужая запись не должна исчезнуть WP4F-3",
                  topic="wp4/other")["id"]

    body = client.delete("/forget", params={"id": a, "dry_run": True}).json()
    assert body["ok"] is True and body["dry_run"] is True
    assert body["would_delete"] == 1 and body["count"] == 1
    assert body["ids"] == [a] and body["truncated"] is False
    assert _row(a) is not None and _row(b) is not None and _row(c) is not None

    body = client.delete("/forget",
                         params={"topic": "wp4/forget", "dry_run": True}).json()
    assert body["dry_run"] is True and body["would_delete"] == 2
    assert body["count"] == 2 and body["ids"] == sorted([a, b])
    assert _row(a) is not None and _row(b) is not None and _row(c) is not None

    body = client.delete("/forget", params={"topic": "wp4/forget"}).json()
    assert body["ok"] is True and body["deleted"] == 2 and body["count"] == 2
    assert _row(a) is None and _row(b) is None and _row(c) is not None
    assert _count("SELECT count(*) FROM fact_keys WHERE fact_id IN (?,?)", (a, b)) == 0


def test_forget_hard_deletes_archived_and_source_forget_counts_it(client):
    path = "C:/skills/wp4/FORGET.md"
    a = _remember(client, "Архивный чанк файла, который потом сотрут навсегда WP4FG-1",
                  topic="wp4/fg", source_path=path, source_line=10)["id"]
    b = _remember(client, "Активный чанк файла, который тоже сотрут навсегда WP4FG-2",
                  topic="wp4/fg", source_path=path, source_line=20)["id"]
    assert _archive(client, ids=str(a))["archived"] == 1
    # dry_run /forget по id видит архивную запись: она лежит в facts.
    body = client.delete("/forget", params={"id": a, "dry_run": True}).json()
    assert body["would_delete"] == 1 and _row(a) is not None
    body = client.delete("/forget", params={"id": a}).json()
    assert body["deleted"] == 1 and _row(a) is None
    assert _count("SELECT count(*) FROM fact_keys WHERE fact_id=?", (a,)) == 0
    assert _count("SELECT count(*) FROM fact_hash WHERE fact_id=?", (a,)) == 0

    # /source/forget тоже жёсткий: dry_run считает все чанки файла, включая архив.
    assert _archive(client, ids=str(b))["archived"] == 1
    body = client.post("/source/forget",
                       params={"path": path, "dry_run": True}).json()
    assert body["dry_run"] is True and body["would_delete"] == 1
    assert _row(b) is not None
    body = client.post("/source/forget", params={"path": path}).json()
    assert body["deleted"] == 1 and _row(b) is None
    assert _count("SELECT count(*) FROM facts WHERE source_path=?", (path,)) == 0


# ---------------------------------------------------------------------------
# /archive и /restore: базовая семантика.
# ---------------------------------------------------------------------------

def test_archive_hides_from_recall_and_restore_returns(client):
    token = "WP4ARCH-5511"
    text = f"Уникальный маркер {token}: сведения для проверки обратимого архива"
    a = _remember(client, text, topic="wp4/arch")["id"]

    found = client.get("/recall", params={"q": token, "limit": 10}).json()
    assert [i["id"] for i in found["items"]] == [a]
    assert found["items"][0]["archived_at"] == ""

    body = client.post("/archive",
                       params={"ids": str(a), "dry_run": True}).json()
    assert body["dry_run"] is True and body["would_archive"] == 1
    assert body["count"] == 1 and body["ids"] == [a]
    assert _row(a)["archived_at"] == ""

    # JSON-тело — такой же валидный селектор, как query.
    body = client.post("/archive", json={"ids": [a]}).json()
    assert body["ok"] is True and body["dry_run"] is False
    assert body["archived"] == 1 and body["count"] == 1 and body["ids"] == [a]
    archived_at = _row(a)["archived_at"]
    assert archived_at

    found = client.get("/recall", params={"q": token, "limit": 10}).json()
    assert all(i["id"] != a for i in found["items"])
    empty = client.get("/recall", params={"limit": 10}).json()
    assert all(i["id"] != a for i in empty["items"])

    inc = client.get("/recall",
                     params={"q": token, "limit": 10,
                             "include_archived": "true"}).json()
    hits = [i for i in inc["items"] if i["id"] == a]
    assert hits and hits[0]["archived_at"] == archived_at

    assert token not in client.get("/context").json()["context"]
    assert token in client.get("/context",
                               params={"include_archived": "true"}).json()["context"]

    body = _restore(client, id=a)
    assert body["restored"] == 1 and body["count"] == 1
    assert body["ids"] == [a] and body["conflicts"] == []
    assert _row(a)["archived_at"] == ""
    found = client.get("/recall", params={"q": token, "limit": 10}).json()
    assert [i["id"] for i in found["items"]] == [a]
    assert found["items"][0]["archived_at"] == ""


def test_archive_restore_selectors_skips_missing_and_validation(client):
    a = _remember(client, "Селектор архива один WP4SEL-1", topic="wp4/sel1")["id"]
    b = _remember(client, "Селектор архива два WP4SEL-2", topic="wp4/sel1")["id"]
    c = _remember(client, "Селектор архива три WP4SEL-3", topic="wp4/sel2")["id"]
    d = _remember(client, "Селектор архива четыре WP4SEL-4", topic="wp4/sel3")["id"]

    assert client.post("/archive").status_code == 400
    assert client.post("/archive", params={"ids": "abc"}).status_code == 400
    assert client.post("/archive", params={"ids": "0"}).status_code == 400
    assert client.post("/restore").status_code == 400
    assert client.post("/restore", params={"ids": "-5"}).status_code == 400

    body = _archive(client, topic="wp4/sel1")
    assert body["archived"] == 2 and body["count"] == 2
    assert sorted(body["ids"]) == sorted([a, b]) and body["skipped"] == []
    # Повторный архив темы: всё уже в архиве -> skipped, ничего не меняется.
    body = _archive(client, topic="wp4/sel1")
    assert body["archived"] == 0 and body["ids"] == []
    assert sorted(body["skipped"]) == sorted([a, b])

    # ids + topic объединяются; чужие и отсутствующие id не ломают запрос.
    body = _archive(client, ids=f"{c},999999", topic="wp4/sel1")
    assert body["archived"] == 1 and body["ids"] == [c]
    assert body["missing"] == [999999]
    assert sorted(body["skipped"]) == sorted([a, b])

    body = _restore(client, topic="wp4/sel1")
    assert body["restored"] == 2 and sorted(body["ids"]) == sorted([a, b])
    assert body["skipped"] == [] and body["missing"] == []
    body = _restore(client, ids=f"{c},888888")
    assert body["restored"] == 1 and body["ids"] == [c]
    assert body["missing"] == [888888]
    # topic restore возвращает активные строки в skipped, а не трогает их.
    body = _restore(client, topic="wp4/sel3")
    assert body["restored"] == 0 and body["skipped"] == [d]


def test_restore_conflict_with_active_duplicate(client):
    kw = dict(topic="wp4/conf", kind="fact")
    text = "Конфликт восстановления WP4CONF-1: запись есть в архиве и снова активна"
    a = _remember(client, text, **kw)["id"]
    assert _archive(client, ids=str(a))["archived"] == 1
    b = _remember(client, text, **kw)["id"]
    assert b != a

    body = client.post("/restore",
                       params={"ids": str(a), "dry_run": True}).json()
    assert body["dry_run"] is True and body["would_restore"] == 0
    assert body["count"] == 0 and body["conflicts"] == [{"id": a, "active_id": b}]
    assert _row(a)["archived_at"] != ""

    body = _restore(client, ids=str(a))
    assert body["restored"] == 0 and body["ids"] == []
    assert body["conflicts"] == [{"id": a, "active_id": b}]
    body = _restore(client, topic="wp4/conf")
    assert body["restored"] == 0 and body["skipped"] == [b]
    assert body["conflicts"] == [{"id": a, "active_id": b}]
    assert _row(a)["archived_at"] != "" and _row(b)["archived_at"] == ""


def test_restore_multiple_archived_duplicates_conflict(client):
    kw = dict(topic="wp4/conf2", kind="fact")
    text = "Несколько архивных копий WP4CONF-2: восстановить можно только одну"
    ids = []
    for _ in range(3):
        fid = _remember(client, text, **kw)["id"]
        ids.append(fid)
        assert _archive(client, ids=str(fid))["archived"] == 1

    body = _restore(client, topic="wp4/conf2")
    assert body["restored"] == 1 and body["ids"] == [ids[0]]
    assert body["conflicts"] == [
        {"id": ids[1], "active_id": ids[0]},
        {"id": ids[2], "active_id": ids[0]},
    ]
    assert _row(ids[0])["archived_at"] == ""
    assert _row(ids[1])["archived_at"] != "" and _row(ids[2])["archived_at"] != ""


def test_restore_keeps_invalid_and_expired_state(client):
    a = _remember(client, "Просроченная запись WP4EXP-1: срок вышел до архива",
                  topic="wp4/exp", expires_at=PAST)["id"]
    assert not any(i["id"] == a for i in client.get(
        "/recall", params={"q": "WP4EXP-1"}).json()["items"])
    _archive(client, ids=str(a))
    _restore(client, ids=str(a))
    row = _row(a)
    assert row["archived_at"] == "" and row["expires_at"]
    assert not any(i["id"] == a for i in client.get(
        "/recall", params={"q": "WP4EXP-1"}).json()["items"])
    inc = client.get("/recall",
                     params={"q": "WP4EXP-1", "include_expired": "true"}).json()
    assert any(i["id"] == a for i in inc["items"])

    b = _remember(client, "Погашенная запись WP4INV-2: отмечена устаревшей",
                  topic="wp4/inv")["id"]
    r = client.post("/verify", json={"ids": [b], "action": "outdated"})
    assert r.status_code == 200, r.text
    _archive(client, ids=str(b))
    _restore(client, ids=str(b))
    assert _row(b)["archived_at"] == "" and _row(b)["invalid_at"]
    assert not any(i["id"] == b for i in client.get(
        "/recall", params={"q": "WP4INV-2"}).json()["items"])
    # include_archived не отменяет погашение: для истории есть include_superseded.
    inc = client.get("/recall",
                     params={"q": "WP4INV-2", "include_archived": "true"}).json()
    assert not any(i["id"] == b for i in inc["items"])
    inc = client.get("/recall",
                     params={"q": "WP4INV-2",
                             "include_superseded": "true"}).json()
    assert any(i["id"] == b for i in inc["items"])


# ---------------------------------------------------------------------------
# /archive скрывает запись из остальных обычных выдач.
# ---------------------------------------------------------------------------

def test_archive_hides_from_source_context_episode_hook_and_stale(client):
    path = "C:/skills/wp4/ARCH.md"
    t1, t2 = "WP4SRC-1101", "WP4SRC-2202"
    common = dict(topic="wp4/src", kind="skill", source="skills-index",
                  source_path=path, episode_id="wp4-ep")
    r1 = _remember(
        client, f"Первый чанк источника {t1}: описание для проверки архива источника",
        source_line=10, pinned=True, review_after=PAST, **common)["id"]
    r2 = _remember(
        client, f"Второй чанк источника {t2}: описание для проверки соседей эпизода",
        source_line=20, **common)["id"]

    assert t1 in client.get("/context").json()["context"]
    assert any(i["id"] == r1 for i in client.get(
        "/stale").json()["items"])
    assert any(i["id"] == r1 for i in client.get(
        "/episode", params={"id": r2}).json()["items"])
    hook = client.post("/recall_hook",
                       json={"q": t1, "limit": 4, "budget": 350}).json()
    assert t1 in hook["context"]

    assert _archive(client, ids=str(r1))["archived"] == 1

    src = client.get("/source", params={"path": path}).json()
    assert [i["id"] for i in src["items"]] == [r2]
    assert src["total_live"] == 1
    src_inc = client.get("/source", params={
        "path": path, "include_archived": "true"}).json()
    assert [i["id"] for i in src_inc["items"]] == [r1, r2]
    assert src_inc["total_live"] == 2

    assert t1 not in client.get("/context").json()["context"]
    assert t1 in client.get("/context",
                            params={"include_archived": "true"}).json()["context"]
    assert not any(i["id"] == r1 for i in client.get(
        "/stale").json()["items"])
    assert client.get("/episode", params={"id": r1}).status_code == 404
    assert not any(i["id"] == r1 for i in client.get(
        "/episode", params={"id": r2}).json()["items"])
    hook = client.post("/recall_hook",
                       json={"q": t1, "limit": 4, "budget": 350}).json()
    assert t1 not in hook["context"]
    assert not any(i["id"] == r1 for i in client.get(
        "/recall", params={"q": t1}).json()["items"])
    assert any(i["id"] == r1 for i in client.get(
        "/recall", params={"q": t1, "include_archived": "true"}).json()["items"])

    # Архив двух чанков: /source по умолчанию пуст, include_archived считает оба
    # (total_live раньше всегда считал только активные — это была бы та же скрытая запись).
    assert _archive(client, ids=f"{r1},{r2}")["archived"] == 1
    src = client.get("/source", params={"path": path}).json()
    assert src["count"] == 0 and src["total_live"] == 0
    assert src["reason"] == "not_indexed"
    src_inc = client.get("/source", params={
        "path": path, "include_archived": "true"}).json()
    assert src_inc["count"] == 2 and src_inc["total_live"] == 2
    # restore topic восстанавливает все чанки файла (они одной темы)
    _restore(client, topic="wp4/src")
    assert any(i["id"] == r1 for i in client.get(
        "/stale").json()["items"])
    assert any(i["id"] == r1 for i in client.get(
        "/episode", params={"id": r2}).json()["items"])


def test_version_history_and_rollback_skip_archived_chunks(client):
    path = "C:/skills/wp4/VERS.md"
    topic = "wp4/ver"
    a_text = "## Правило\n\nВерсия один WP4VER-1: первый чанк с длинным описанием."
    b_text = "## Правило\n\nВерсия два WP4VER-2: второй чанк с длинным описанием."
    c_text = "## Правило\n\nВерсия три WP4VER-3: изменённый первый чанк версии два."

    def publish(digest, items):
        body = {"hash": digest, "items": [
            {"text": text, "topic": topic, "kind": "skill",
             "source": "skills-index", "source_path": path, "source_line": line}
            for text, line in items]}
        r = client.post("/source/version", params={"path": path}, json=body)
        assert r.status_code == 200, r.text
        return r.json()

    v1 = publish("wp4-hash-v1", [(a_text, 1), (b_text, 20)])
    assert v1["inserted"] == 2
    live1 = client.get("/source", params={"path": path, "max_chars": 2000}).json()
    by_line = {i["source_line"]: i["id"] for i in live1["items"]}
    a, b = by_line[1], by_line[20]

    v2 = publish("wp4-hash-v2", [(c_text, 1), (b_text, 20)])
    assert v2["superseded"] == 1
# архив только старого чанка: он уже погашен invalid_at, но archived_at снимается отдельно.
    assert _archive(client, ids=str(a))["archived"] == 1
    hist = client.get("/history", params={"path": path}).json()
    h1 = next(v for v in hist["versions"] if v["id"] == v1["version_id"])
    assert h1["chunks_archived"] == 1 and h1["chunks_live"] == 1

    # История файла остаётся историей: /version показывает и архивный чанк.
    ver = client.get("/version", params={"path": path, "id": v1["version_id"]}).json()
    assert "WP4VER-1" in ver["text"] and "WP4VER-2" in ver["text"]
    assert ver["n_chunks"] == 2

    # rollback к v1 не воскрешает архивный A молча, но возвращает B и гасит C.
    r = client.post("/rollback", params={"path": path, "to_id": v1["version_id"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["restored"] == 1 and body["superseded"] == 1
    assert body["skipped_archived"] == 1 and body["version_id"] != v2["version_id"]
    assert _row(a)["archived_at"] != "" and _row(a)["invalid_at"]
    assert _row(b)["invalid_at"] is None
    live = client.get("/source", params={"path": path, "max_chars": 2000}).json()
    assert [i["id"] for i in live["items"]] == [b]
    hist = client.get("/history", params={"path": path}).json()
    newv = next(v for v in hist["versions"] if v["id"] == body["version_id"])
    assert newv["chunks_archived"] == 1 and newv["chunks_live"] == 1


def test_archive_hidden_from_links_related_conflicts_graph_and_memfs(client):
    # Связи и конфликты.
    kw = dict(topic="wp4/links", kind="fact", embed=False)
    r1 = _remember(client, "Узел связи WP4LINK-1 использует канал альфа", **kw)["id"]
    r2 = _remember(client, "Узел связи WP4LINK-1 использует канал бета", **kw)["id"]
    link = client.post("/link", json={
        "src_id": r1, "dst_id": r2, "kind": "manual", "note": "wp4"}).json()
    assert link["ok"]
    con = anamnesis._conn()
    try:
        now = anamnesis._now()
        con.execute(
            "INSERT INTO fact_conflict(pair_key,fact_a,fact_b,status,source,"
            "confidence,note,created_at,updated_at) VALUES(?,?,?,'open','semantic',"
            "0.9,'wp4',?,?)",
            (f"{min(r1, r2)}:{max(r1, r2)}", r1, r2, now, now))
        con.commit()
    finally:
        con.close()
    assert client.get("/links", params={"id": r1}).json()["count"] == 1
    assert client.get("/related", params={"id": r1}).json()["count"] == 1
    assert client.get("/conflicts").json()["count"] == 1

    assert _archive(client, ids=str(r2))["archived"] == 1
    assert client.get("/links", params={"id": r1}).json()["count"] == 0
    assert client.get("/related", params={"id": r1}).json()["count"] == 0
    # Запрос по самому архивному id тоже не показывает активных соседей.
    assert client.get("/links", params={"id": r2}).json()["count"] == 0
    assert client.get("/related", params={"id": r2}).json()["count"] == 0
    assert client.get("/conflicts").json()["count"] == 0
    _restore(client, ids=str(r2))
    assert client.get("/links", params={"id": r1}).json()["count"] == 1
    assert client.get("/related", params={"id": r1}).json()["count"] == 1
    assert client.get("/conflicts").json()["count"] == 1

    # Граф: общий узел-сущность и соседство фактов.
    gkw = dict(topic="wp4/graph", kind="fact", embed=False)
    g1 = _remember(client, "Сервер Nova PRN7 с адресом 192.0.2.77 использует PostgreSQL",
                   **gkw)["id"]
    g2 = _remember(client, "Сервер Nova PRN7 с адресом 192.0.2.78 использует PostgreSQL",
                   **gkw)["id"]
    con = anamnesis._conn()
    try:
        common = con.execute(
            "SELECT e1.dst_id AS id FROM graph_edge e1 "
            "JOIN graph_edge e2 ON e1.dst_id=e2.dst_id "
            "WHERE e1.kind='mentions' AND e2.kind='mentions' "
            "AND e1.fact_id=? AND e2.fact_id=? AND e1.src_id<>e2.src_id LIMIT 1",
            (g1, g2)).fetchone()
        n1 = con.execute("SELECT id FROM graph_node WHERE fact_id=?",
                         (g1,)).fetchone()
        n2 = con.execute("SELECT id FROM graph_node WHERE fact_id=?",
                         (g2,)).fetchone()
    finally:
        con.close()
    assert common is not None and n1 is not None and n2 is not None
    common_id, node1, node2 = int(common["id"]), int(n1["id"]), int(n2["id"])
    before = client.get("/graph/facts", params={"id": common_id}).json()
    assert {i["id"] for i in before["items"]} == {g1, g2}
    pre_recall = client.get("/recall", params={
        "q": "PRN7", "per_topic": 10, "limit": 10, "dedup": "false"}).json()
    assert {g1, g2} <= {i["id"] for i in pre_recall["items"]}
    neigh = client.get("/graph/neighbors",
                       params={"id": node1, "hops": 2}).json()
    assert any(i["id"] == node2 for i in neigh["items"])

    assert _archive(client, ids=str(g2))["archived"] == 1
    # Графовый канал recall тоже не должен вернуть архивную запись по общей сущности.
    post_recall = client.get("/recall", params={
        "q": "PRN7", "per_topic": 10, "limit": 10, "dedup": "false"}).json()
    post_ids = {i["id"] for i in post_recall["items"]}
    assert g1 in post_ids and g2 not in post_ids
    inc_recall = client.get("/recall", params={
        "q": "PRN7", "per_topic": 10, "limit": 10, "dedup": "false",
        "include_archived": "true"}).json()
    assert g2 in {i["id"] for i in inc_recall["items"]}
    after = client.get("/graph/facts", params={"id": common_id}).json()
    assert [i["id"] for i in after["items"]] == [g1]
    both = client.get("/graph/facts", params={
        "id": common_id, "include_archived": "true"}).json()
    assert {i["id"] for i in both["items"]} == {g1, g2}
    assert any(i["id"] == g2 and i["archived_at"] for i in both["items"])
    neigh = client.get("/graph/neighbors",
                       params={"id": node1, "hops": 2}).json()
    assert not any(i["id"] == node2 for i in neigh["items"])
    detail = client.get(f"/graph/node/{node2}").json()
    assert detail["node"]["live"] is False and detail["fact"]["archived_at"]
    _restore(client, ids=str(g2))
    neigh = client.get("/graph/neighbors",
                       params={"id": node1, "hops": 2}).json()
    assert any(i["id"] == node2 for i in neigh["items"])

    # MemFS-проекции и экспорт не показывают архивный нативный факт.
    inbox_text = "Нативная запись inbox-проекции WP4INBOX-42"
    inbox = _remember(client, inbox_text, topic="inboxtest", kind="fact",
                      embed=False)["id"]
    ro = client.get("/memfs/file", params={"path": "inbox/inboxtest.md"})
    assert ro.status_code == 200 and "WP4INBOX-42" in ro.json()["content"]
    _archive(client, ids=str(inbox))
    ro = client.get("/memfs/file", params={"path": "inbox/inboxtest.md"})
    assert ro.status_code == 404
    _restore(client, ids=str(inbox))
    ro = client.get("/memfs/file", params={"path": "inbox/inboxtest.md"})
    assert ro.status_code == 200 and "WP4INBOX-42" in ro.json()["content"]


# ---------------------------------------------------------------------------
# Дедупликация и /remember не подтверждают и не перезаписывают архив.
# ---------------------------------------------------------------------------

def test_new_active_sha_does_not_confirm_archived_and_rebinds_hash(client):
    sha = "a" * 64
    text = ("Архивный замер пропускной способности стенда WP4SHA: канал 4981 "
            "держит девять тысяч запросов в секунду.")
    kw = dict(topic="wp4/hash", kind="fact", source="skills-index",
              source_path="C:/skills/wp4/SKILL.md", source_line=10)
    a = _remember_raw(text, sha=sha, **kw)
    assert a["action"] == "inserted" and a["id"]
    assert _hash_owner(sha) == a["id"]
    _set_fields(a["id"], verified_at="", duplicate_count=0, updated_at=OLD)
    assert _archive(client, ids=str(a["id"]))["archived"] == 1

    b = _remember_raw(text, sha=sha, **kw)
    assert b["action"] == "inserted" and b["id"] != a["id"]
    old = _row(a["id"])
    new = _row(b["id"])
    assert old["archived_at"] != "" and old["verified_at"] == ""
    assert old["duplicate_count"] == 0 and old["updated_at"] == OLD
    assert new["archived_at"] == "" and new["verified_at"]
    assert _hash_owner(sha) == b["id"], "sha должен переехать на новый активный факт"

    # Повтор с тем же sha теперь подтверждает новый активный факт, не архив.
    c = _remember_raw(text, sha=sha, **kw)
    assert c["action"] == "sha-duplicate" and c["id"] == b["id"]
    old = _row(a["id"])
    assert old["archived_at"] and old["duplicate_count"] == 0
    assert old["verified_at"] == "" and old["updated_at"] == OLD

    # Сервер не даст восстановить архивную копию поверх активной: конфликт.
    body = _restore(client, ids=str(a["id"]))
    assert body["restored"] == 0
    assert body["conflicts"] == [{"id": a["id"], "active_id": b["id"]}]


def test_recall_vector_and_entity_channels_hide_archived(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "_vec_ready", True)
    v = _vec(0.0, 1.0, 0.0)

    async def fake_embed(text):
        return v

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)

    # Векторный канал: оба вектора совпадают с запросом, решение — за фильтром
    # видимости после kNN, а не за близостью.
    a = _remember(client, "Заметка про калибровку сопла и температурного стола "
                  "WP4VEC-1: длинное описание для проверки фильтра векторов",
                  topic="wp4/vec", kind="note", embed=False)["id"]
    b = _remember(client, "Заметка про калибровку стола и первого слоя печати "
                  "WP4VEC-2: длинное описание для проверки фильтра векторов",
                  topic="wp4/vec", kind="note", embed=False)["id"]
    anamnesis._store_vector(a, v)
    anamnesis._store_vector(b, v)
    vparams = {"q": "векторныйзапрос", "fts_w": 0, "ent_w": 0, "rare_w": 0,
               "graph_w": 0, "temporal_w": 0, "per_topic": 10, "limit": 10}
    ids = {i["id"] for i in client.get("/recall", params=vparams).json()["items"]}
    assert {a, b} <= ids, "оба вектора обязаны находиться до архива"
    assert _archive(client, ids=str(b))["archived"] == 1
    ids = {i["id"] for i in client.get("/recall", params=vparams).json()["items"]}
    assert a in ids and b not in ids
    ids = {i["id"] for i in client.get(
        "/recall", params={**vparams, "include_archived": "true"}).json()["items"]}
    assert {a, b} <= ids

    # Сущностный канал: «PSU450» находит «PSU-450» без лексического совпадения.
    e1 = _remember(client, "Блок питания PSU-450: 24 В, 35 А, стенд WP4ENT-1",
                   topic="wp4/ent", kind="fact", embed=False)["id"]
    e2 = _remember(client, "Резервный блок питания PSU-450: 24 В, 35 А, стенд WP4ENT-2",
                   topic="wp4/ent", kind="fact", embed=False)["id"]
    eparams = {"q": "PSU450", "fts_w": 0, "vec_w": 0, "rare_w": 0,
               "graph_w": 0, "temporal_w": 0, "per_topic": 10, "limit": 10,
               "dedup": "false"}
    ids = {i["id"] for i in client.get("/recall", params=eparams).json()["items"]}
    assert {e1, e2} <= ids, "сущностный канал должен находить оба до архива"
    assert _archive(client, ids=str(e2))["archived"] == 1
    ids = {i["id"] for i in client.get("/recall", params=eparams).json()["items"]}
    assert e1 in ids and e2 not in ids
    ids = {i["id"] for i in client.get(
        "/recall", params={**eparams, "include_archived": "true"}).json()["items"]}
    assert {e1, e2} <= ids


def test_new_active_nkey_does_not_confirm_archived(client):
    text = ("Повтор записи после архива WP4NK-77: новая активная строка "
            "не должна подтверждать старую.")
    kw = dict(topic="wp4/nk", kind="fact", source="manual")
    a = _remember_raw(text, **kw)
    assert a["action"] == "inserted"
    _set_fields(a["id"], verified_at="", duplicate_count=0, updated_at=OLD)
    assert _archive(client, ids=str(a["id"]))["archived"] == 1

    b = _remember_raw(text, **kw)
    assert b["action"] == "inserted" and b["id"] != a["id"]
    old = _row(a["id"])
    assert old["archived_at"] and old["verified_at"] == ""
    assert old["duplicate_count"] == 0 and old["updated_at"] == OLD
    assert _row(b["id"])["archived_at"] == "" and _row(b["id"])["verified_at"]


def test_near_duplicate_does_not_merge_into_archived(client):
    # Контроль: пока старая запись активна, almost-дубль действительно сливается.
    c_old = "Гамма Дельта Эпсилон Дзета Каппа Лямбда Сигма Омега Альфа Бета"
    c_new = c_old + " Ноябрь"
    c1 = _remember_raw(c_old, topic="wp4/near-ctl", kind="fact")
    c2 = _remember_raw(c_new, topic="wp4/near-ctl", kind="fact")
    assert c1["action"] == "inserted" and c2["action"] == "merged"

    old_text = "Альфа Браво Чарли Дельта Эхо Фокстрот Гольф Хотел Индия Джульет"
    new_text = old_text + " Ноябрь"
    a = _remember_raw(old_text, topic="wp4/near", kind="fact")
    assert a["action"] == "inserted"
    _set_fields(a["id"], verified_at="", duplicate_count=0, updated_at=OLD)
    assert _archive(client, ids=str(a["id"]))["archived"] == 1

    b = _remember_raw(new_text, topic="wp4/near", kind="fact")
    assert b["action"] == "inserted" and b["id"] != a["id"]
    old = _row(a["id"])
    assert old["archived_at"] and old["text"] == old_text
    assert old["verified_at"] == "" and old["duplicate_count"] == 0
    assert old["updated_at"] == OLD
    assert _row(b["id"])["invalid_at"] is None


def test_semantic_duplicate_ignores_archived(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "_vec_ready", True)
    same = _vec(1.0, 0.0, 0.0)

    async def fake_embed(text):
        return same

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)
    kw = dict(topic="wp4/sem", kind="fact", source="manual")
    a = _remember_raw("Сервер Бета выделяет тридцать два гигабайта памяти под кэш",
                      **kw)
    assert a["action"] == "inserted"
    _set_fields(a["id"], verified_at="", duplicate_count=0, updated_at=OLD)
    assert _archive(client, ids=str(a["id"]))["archived"] == 1

    b = _remember_raw("Сервер Бета использует тридцать два гигабайта памяти для кэша",
                      **kw)
    # Если бы архивный кандидат участвовал в semantic-дедупе, вернулся бы action
    # semantic-duplicate и id старой записи.
    assert b["action"] == "inserted" and b["id"] != a["id"]
    old = _row(a["id"])
    assert old["archived_at"] and old["duplicate_count"] == 0
    assert old["verified_at"] == "" and old["updated_at"] == OLD


# ---------------------------------------------------------------------------
# /dedupe и maintenance.
# ---------------------------------------------------------------------------

def test_dedupe_skips_archived_and_groups_by_topic_and_kind(client):
    # Дубли в одной теме/kind: U:-обёртка нормализуется в тот же nkey.
    # Тексты длиннее 40 символов: короткий не-fact текст _garbage счёл бы
    # мусором, и проверка групп смешалась бы с garbage-уборкой.
    dup_a = "дубликат альфа один два три четыре пять шесть семь восемь"
    dup_b = "дубликат бета один два три четыре пять шесть семь восемь"
    d1_keep = _insert_fact("U: " + dup_a, "wp4/d1", "fact")
    d1_drop = _insert_fact(dup_a, "wp4/d1", "fact")
    # Тот же текст в другой теме — самостоятельное утверждение.
    other_topic = _insert_fact(dup_a, "wp4/d2", "fact")
    # Тот же текст в той же теме, но другой kind — другая группа.
    fact_same = _insert_fact(dup_b, "wp4/d3", "fact")
    decision_same = _insert_fact(dup_b, "wp4/d3", "decision")
    # Архивные дубли: не группа, не мусор, не удаляются.
    arch_same_topic = _insert_fact(
        dup_a, "wp4/d1", "fact",
        archived_at="2026-01-01T00:00:00+00:00")
    arch_other = _insert_fact(
        dup_a, "wp4/d4", "fact",
        archived_at="2026-01-01T00:00:00+00:00")
    garbage_active = _insert_fact("[ran tool: ls]", "wp4/d5", "code")
    garbage_arch = _insert_fact("[ran tool: ls]", "wp4/d5", "code",
                                archived_at="2026-01-01T00:00:00+00:00")

    dry = client.post("/dedupe", params={"apply": False, "garbage": True}).json()
    assert dry["dry_run"] is True and dry["groups"] == 1, dry
    assert dry["would_delete"] == 2, dry
    assert set(dry["sample"]) == {d1_drop, garbage_active}
    assert _row(d1_drop) is not None and _row(garbage_active) is not None

    body = client.post("/dedupe", params={"apply": True, "garbage": True}).json()
    assert body["ok"] is True and body["groups"] == 1
    assert body["deleted"] == 2, body
    assert _row(d1_drop) is None and _row(garbage_active) is None
    assert _row(d1_keep) is not None
    assert _row(other_topic) is not None, "дубль в другой теме не должен удаляться"
    assert _row(fact_same) is not None and _row(decision_same) is not None, \
        "один текст в разных kind — разные группы"
    for fid in (arch_same_topic, arch_other, garbage_arch):
        assert _row(fid) is not None, "архивные записи /dedupe не трогает"
        assert _row(fid)["archived_at"]
    assert _count("SELECT count(*) FROM fact_keys WHERE fact_id=?",
                  (arch_same_topic,)) == 1
    assert _count("SELECT count(*) FROM fact_keys WHERE fact_id=?",
                  (d1_drop,)) == 0


def test_maintenance_does_not_touch_archived(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "_vec_ready", True)
    same = _vec(1.0, 0.0, 0.0)

    async def fake_embed(text):
        return same

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)
    kw = dict(topic="wp4/maint", kind="fact", source="manual")
    a = _remember_raw("Правило печати: первый слой проверять по юбке", **kw)
    assert a["action"] == "inserted"
    assert _archive(client, ids=str(a["id"]))["archived"] == 1
    b = _remember_raw("Правило печати — первый слой проверять по юбке", **kw)
    # Архивный A не должен участвовать в semantic-консолидации -> B отдельная строка.
    assert b["action"] == "inserted" and b["id"] != a["id"]

    body = client.post("/maintenance/run", params={"dry_run": False}).json()
    assert body["ok"] is True, body
    assert body["actions"].get("merged", 0) == 0, body
    assert _row(a["id"])["archived_at"] != ""
    assert _row(a["id"])["invalid_at"] is None
    assert _row(b["id"])["invalid_at"] is None
    assert _row(b["id"])["duplicate_count"] == 0

    # Протухшее архивное не гасится maintenance-ом.
    c = _remember_raw(
        "Просроченное рассуждение для maintenance WP4MEXP", topic="wp4/maint",
        kind="reasoning", embed=False, expires_at=PAST)
    assert c["id"]
    assert _archive(client, ids=str(c["id"]))["archived"] == 1
    dry = client.post("/maintenance/run", params={"dry_run": True}).json()
    assert dry["actions"]["would_expire"] == 0
    body = client.post("/maintenance/run", params={"dry_run": False}).json()
    assert body["actions"]["expired"] == 0
    row_c = _row(c["id"])
    assert row_c["archived_at"] != "" and row_c["invalid_at"] is None


def test_merge_duplicate_pair_refuses_archived(client):
    text = "Дубль для проверки слияния архивных записей WP4MP-1"
    keep = _insert_fact(text, "wp4/mp", "fact", source_path="a.md")
    drop = _insert_fact(text, "wp4/mp", "fact", source_path="b.md")
    con = anamnesis._conn()
    try:
        con.execute("UPDATE facts SET archived_at=? WHERE id=?",
                    ("2026-01-01T00:00:00+00:00", drop))
        con.commit()
        now = anamnesis._now()
        assert anamnesis._merge_duplicate_pair(con, keep, drop, now) is False
        con.commit()
        row_drop = dict(con.execute("SELECT * FROM facts WHERE id=?",
                                    (drop,)).fetchone())
        assert row_drop["archived_at"] and row_drop["invalid_at"] is None
        # Контроль: без архива та же пара сливается.
        con.execute("UPDATE facts SET archived_at='' WHERE id=?", (drop,))
        con.commit()
        assert anamnesis._merge_duplicate_pair(con, keep, drop, now) is True
        con.commit()
        row_drop = dict(con.execute("SELECT * FROM facts WHERE id=?",
                                    (drop,)).fetchone())
        assert row_drop["invalid_at"] is not None and row_drop["archived_at"] == ""
    finally:
        con.close()


def test_reindex_skips_archived_and_picks_restored_incrementally(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "_vec_ready", True)

    async def fake_embed(text):
        return _vec(1.0, 0.0, 0.0)

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)
    a = _remember(client, "Активная запись для переиндексации WP4RIX-1",
                  topic="wp4/rix", embed=False)["id"]
    b = _remember(client, "Архивная запись для переиндексации WP4RIX-2",
                  topic="wp4/rix", embed=False)["id"]
    c = _remember(client, "Ещё одна активная запись WP4RIX-3",
                  topic="wp4/rix", embed=False)["id"]
    assert _archive(client, ids=str(b))["archived"] == 1

    r = client.post("/reindex", params={"force": "true", "limit": 1000})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 2 and body["indexed"] == 2, body
    con = anamnesis._conn()
    try:
        vec_ids = {int(x["fact_id"]) for x in con.execute(
            "SELECT fact_id FROM fact_vec")}
    finally:
        con.close()
    assert vec_ids == {a, c}, "архивный факт не должен получать и держать вектор"

    # Обычный (инкрементальный) /reindex не досчитывает архив.
    con = anamnesis._conn()
    try:
        con.execute("DELETE FROM fact_vec WHERE fact_id=?", (a,))
        con.commit()
    finally:
        con.close()
    body = client.post("/reindex", params={"limit": 1000}).json()
    assert body["total"] == 1 and body["indexed"] == 1, body
    con = anamnesis._conn()
    try:
        vec_ids = {int(x["fact_id"]) for x in con.execute(
            "SELECT fact_id FROM fact_vec")}
    finally:
        con.close()
    assert vec_ids == {a, c}

    # После restore запись снова активна: инкрементальный /reindex вернёт ей вектор.
    _restore(client, ids=str(b))
    body = client.post("/reindex", params={"limit": 1000}).json()
    assert body["total"] == 1 and body["indexed"] == 1, body
    con = anamnesis._conn()
    try:
        vec_ids = {int(x["fact_id"]) for x in con.execute(
            "SELECT fact_id FROM fact_vec")}
    finally:
        con.close()
    assert vec_ids == {a, b, c}


# ---------------------------------------------------------------------------
# /expire, /pin, /verify, /health, /stats, /doctor.
# ---------------------------------------------------------------------------

def test_expire_pin_verify_and_archived_counters(client):
    text_code = ("def wp4_archived_worker():\n"
                 "    return 'длинная функция для проверки срока жизни кода'")
    a = _remember(client, text_code, topic="wp4/expire", kind="code")["id"]
    b = _remember(client, text_code.replace("worker", "active"), topic="wp4/expire",
                  kind="code")["id"]
    _set_fields(a, created_at=PAST)
    _set_fields(b, created_at=PAST)
    # /remember сам ставит TTL следовым kind; /expire работает только по
    # записям без срока — очищаем его, чтобы проверить именно отбор архива.
    _set_fields(a, expires_at="")
    _set_fields(b, expires_at="")
    assert _archive(client, ids=str(a))["archived"] == 1

    dry = client.post("/expire", params={
        "kinds": "code", "days": 1, "limit": 100, "dry_run": True}).json()
    assert dry["would_expire"] == 1, dry
    body = client.post("/expire", params={
        "kinds": "code", "days": 1, "limit": 100, "dry_run": False}).json()
    assert body["expired"] == 1, body
    assert _row(a)["expires_at"] in (None, "")
    assert _row(b)["expires_at"]

    r = client.post("/pin", params={"id": a})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "archived"
    r = client.post("/verify", json={"ids": [a], "action": "confirm"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "archived"
    r = client.post("/verify", json={"ids": [a], "action": "outdated"})
    assert r.status_code == 409, r.text
    assert _row(a)["invalid_at"] is None

    _restore(client, ids=str(a))
    assert client.post("/pin", params={"id": a}).status_code == 200
    r = client.post("/verify", json={"ids": [a], "action": "confirm"})
    assert r.status_code == 200 and r.json()["updated"] == 1


def test_archived_hidden_from_health_stats_doctor_and_ingest(client):
    a = _remember(client, "Архивная запись для статистики WP4STAT-1",
                  topic="wp4/stats", pinned=True, review_after=PAST)["id"]
    b = _remember(client, "Активная запись для статистики WP4STAT-2",
                  topic="wp4/stats")["id"]

    h = client.get("/health").json()
    assert h["facts"] == 2 and h["active"] == 2 and h["archived"] == 0
    assert h["pinned"] == 1 and h["due_review"] == 1
    assert _archive(client, ids=str(a))["archived"] == 1

    h = client.get("/health").json()
    assert h["facts"] == 2 and h["active"] == 1 and h["archived"] == 1
    assert h["pinned"] == 0 and h["due_review"] == 0
    s = client.get("/stats").json()
    assert s["facts"] == 2 and s["active"] == 1 and s["archived"] == 1
    assert s["pinned"] == 0
    assert s["topics"] == [["wp4/stats", 1]]
    assert s["topics_archived"] == [["wp4/stats", 1]]
    st = client.get("/stale").json()
    assert st["count"] == 0 and st["total_due"] == 0
    doc = client.get("/doctor").json()
    checks = {c["name"]: c for c in doc["checks"]}
    assert "archive" in checks and "в архиве 1" in checks["archive"]["detail"]
    # live в /doctor — активные и не погашенные: b активен, a в архиве.
    assert "0 из 1" in checks["review"]["detail"]
    assert doc["healthy"] is True, doc
    ing = client.get("/ingest/stats").json()
    assert ing["facts_by_kind"] == {"fact": 1}
    assert ing["archived_by_kind"] == {"fact": 1}
    # Прямой запрос по id в recall/include_archived не мешает health-счётчикам.
    _restore(client, ids=str(a))
    h = client.get("/health").json()
    assert h["facts"] == 2 and h["active"] == 2 and h["archived"] == 0
    assert h["pinned"] == 1 and h["due_review"] == 1
    assert client.get("/stale").json()["total_due"] == 1
    ing = client.get("/ingest/stats").json()
    assert ing["facts_by_kind"] == {"fact": 2}
    assert ing["archived_by_kind"] == {}
    assert _row(b)["archived_at"] == ""


# ---------------------------------------------------------------------------
# MemFS guard и миграция SQLite.
# ---------------------------------------------------------------------------

def _memfs_doc(text, title="Профиль", kind="profile"):
    lines = ["---", json.dumps({"schema": memfs.SCHEMA, "kind": kind,
                                "title": title}, ensure_ascii=False), "---", ""]
    lines.append("<!-- anamnesis:fact " + json.dumps(
        {"kind": "fact"}, ensure_ascii=False) + " -->")
    lines.append(text)
    lines.append("")
    return "\n".join(lines)


def test_memfs_guards_for_archive_restore_and_forget_dry_run(client):
    content = _memfs_doc("Предпочитает тёмную тему для интерфейса")
    r = client.put("/memfs/file", params={"path": "profile.md"},
                   json={"content": content})
    assert r.status_code == 200, r.text
    fid = _count("SELECT id FROM facts WHERE source='memfs' AND text LIKE "
                 "'Предпочитает%'")
    assert fid

    for method, url, kw in (
            ("post", "/archive", {"params": {"ids": str(fid)}}),
            ("post", "/archive", {"params": {"topic": "profile"}}),
            ("post", "/restore", {"params": {"ids": str(fid)}}),
            ("post", "/restore", {"params": {"topic": "profile"}}),
            ("delete", "/forget", {"params": {"id": fid, "dry_run": True}})):
        r = getattr(client, method)(url, **kw)
        assert r.status_code == 409, (url, r.text)
        assert r.json()["detail"]["code"] == "memfs_owned"
    row = _row(fid)
    assert row is not None and row["archived_at"] == ""


@pytest.mark.skipif(anamnesis.BACKEND != "sqlite",
                    reason="SQLite-only schema migration test")
def test_migration_adds_archived_at_and_partial_unique_index(tmp_path, mod):
    db = tmp_path / "pre-archive.db"
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    # Собираем схему до WP-4 напрямую: без archived_at и с полным
    # (не частичным) ux_facts. DROP COLUMN здесь не используем: в SQLite
    # 3.45 он падает на колонке, которой предшествуют комментарии, а для
    # фикстуры миграции нужна именно старая форма таблицы.
    pre_schema = re.sub(
        r",\s*(?:--[^\n]*\n\s*)*archived_at TEXT NOT NULL DEFAULT ''",
        "",
        mod.SCHEMA,
        count=1,
    ).replace(" WHERE archived_at = ''", "")
    assert "archived_at" not in pre_schema
    con.executescript(pre_schema)
    con.execute(
        "INSERT INTO facts(topic,kind,text,created_at,updated_at) "
        "VALUES('t','fact','старая запись','2026-01-01','2026-01-01')")
    con.commit()
    assert "archived_at" not in {r[1] for r in con.execute(
        "PRAGMA table_info(facts)")}

    mod._migrate(con)
    mod._migrate(con)  # идемпотентность

    cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    assert "archived_at" in cols
    row = con.execute(
        "SELECT archived_at FROM facts WHERE text='старая запись'").fetchone()
    assert row["archived_at"] == ""
    idx = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='ux_facts'"
    ).fetchone()["sql"]
    assert "archived_at" in idx and "WHERE" in idx.upper()
    assert "source_path" in idx

    # Архивная и активная строка с одним ключом уживаются; две активные — нет.
    con.execute(
        "INSERT INTO facts(topic,kind,text,created_at,updated_at,archived_at) "
        "VALUES('t','fact','старая запись','2026-01-02','2026-01-02',"
        "'2026-01-02T00:00:00+00:00')")
    con.commit()
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO facts(topic,kind,text,created_at,updated_at) "
            "VALUES('t','fact','старая запись','2026-01-03','2026-01-03')")
    con.rollback()
    con.execute(
        "UPDATE facts SET archived_at='2026-01-04T00:00:00+00:00' "
        "WHERE text='старая запись' AND archived_at=''")
    con.execute(
        "INSERT INTO facts(topic,kind,text,created_at,updated_at) "
        "VALUES('t','fact','старая запись','2026-01-05','2026-01-05')")
    con.commit()
    assert con.execute(
        "SELECT count(*) FROM facts WHERE text='старая запись'"
    ).fetchone()[0] == 3
    con.close()
