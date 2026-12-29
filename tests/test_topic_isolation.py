"""Тема — часть идентичности записи.

Одинаковый или почти одинаковый текст в другой теме — отдельный факт.
Внутри одной темы exact duplicate подтверждает запись, а near-dup с более
длинным текстом создаёт новую версию, не перезаписывая старую.
"""

import asyncio
import hashlib

import anamnesis


def _post(client, text, topic, **extra):
    body = {"text": text, "topic": topic, "kind": "fact"}
    body.update(extra)
    r = client.post("/remember", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _rows(mod, text):
    con = mod._conn()
    try:
        return [dict(r) for r in con.execute(
            "SELECT id, topic, kind, text, tags, source_path, source_line, "
            "episode_id, pinned, invalid_at, superseded_by, duplicate_count "
            "FROM facts WHERE text=?", (text,)).fetchall()]
    finally:
        con.close()


def _id_rows(mod, ids):
    marks = ",".join("?" * len(ids))
    con = mod._conn()
    try:
        return {int(r["id"]): dict(r) for r in con.execute(
            f"SELECT id, topic, text, tags, source_path, source_line, episode_id, "
            f"pinned, invalid_at, superseded_by, duplicate_count FROM facts "
            f"WHERE id IN ({marks})", tuple(ids)).fetchall()}
    finally:
        con.close()


def test_exact_same_text_in_another_topic_is_new_fact(client, mod):
    text = "Правила очереди заказов: доставка at-least-once и повторная обработка сообщений"
    a = _post(client, text, "project/queue")
    b = _post(client, text, "project/billing")

    assert a["action"] == "inserted" and b["action"] == "inserted", (a, b)
    assert a["id"] != b["id"]
    rows = _rows(mod, text)
    assert sorted(r["topic"] for r in rows) == ["project/billing", "project/queue"]


def test_same_text_same_topic_still_duplicate(client, mod):
    text = "Правила очереди заказов: доставка at-least-once и повторная обработка сообщений"
    a = _post(client, text, "project/queue")
    b = _post(client, text, "project/queue")

    assert b["action"] == "duplicate", b
    assert b["id"] == a["id"]
    assert len(_rows(mod, text)) == 1


def test_near_duplicate_in_another_topic_is_not_merged(client, mod):
    short = "Очередь заказов использует доставку at-least-once для обработки платежей и уведомлений клиентов"
    long = short + " и возвратов"
    a = _post(client, short, "project/queue")
    b = _post(client, long, "project/billing")

    assert b["action"] == "inserted", b
    assert b["id"] != a["id"]
    rows = _id_rows(mod, [a["id"], b["id"]])
    assert rows[a["id"]]["topic"] == "project/queue"
    assert rows[b["id"]]["topic"] == "project/billing"
    assert not rows[a["id"]]["invalid_at"] and not rows[b["id"]]["invalid_at"]


def test_same_sha_in_another_topic_is_new_fact(client, mod):
    text = "Чанк с одинаковым sha, но из другой темы — это отдельный факт"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    item = anamnesis.RememberIn(text=text, topic="project/a", kind="skill")
    a = asyncio.run(anamnesis._remember_one(item, sha=digest))
    item_b = anamnesis.RememberIn(text=text, topic="project/b", kind="skill")
    b = asyncio.run(anamnesis._remember_one(item_b, sha=digest))

    assert b["action"] == "inserted", b
    assert b["id"] != a["id"]
    rows = _rows(mod, text)
    assert sorted(r["topic"] for r in rows) == ["project/a", "project/b"]


def test_near_duplicate_same_topic_is_new_version_not_overwrite(client, mod):
    short = "Очередь заказов использует доставку at-least-once для обработки платежей и уведомлений клиентов"
    long = short + " и возвратов"
    a = _post(client, short, "project/queue", tags="queue shared",
              source_path="docs/queue.md", source_line=12, episode_id="doc:queue")
    b = _post(client, long, "project/queue", tags="billing")

    assert b["action"] == "merged", b
    assert b["id"] != a["id"]
    rows = _id_rows(mod, [a["id"], b["id"]])
    old, new = rows[a["id"]], rows[b["id"]]

    assert old["text"] == short, "старый текст не должен перезаписываться"
    assert old["invalid_at"], "старая версия должна уйти в историю"
    assert old["superseded_by"] == b["id"]
    assert new["text"] == long
    assert not new["invalid_at"]
    assert new["topic"] == "project/queue"
    assert set(new["tags"].split()) == {"queue", "shared", "billing"}
    assert new["source_path"] == "docs/queue.md"
    assert new["source_line"] == 12
    assert new["episode_id"] == "doc:queue"
    assert new["duplicate_count"] == old["duplicate_count"] + 1


def test_shorter_near_duplicate_same_topic_does_not_rewrite(client, mod):
    short = "Очередь заказов использует доставку at-least-once для обработки платежей и уведомлений клиентов"
    long = short + " и возвратов"
    a = _post(client, long, "project/queue")
    b = _post(client, short, "project/queue")

    assert b["action"] == "merged", b
    assert b["id"] == a["id"], "подтверждение коротким текстом не создаёт новую версию"
    rows = _id_rows(mod, [a["id"]])
    assert rows[a["id"]]["text"] == long
    assert not rows[a["id"]]["invalid_at"]


def test_merged_old_version_is_available_via_history(client, mod):
    short = "Очередь заказов использует доставку at-least-once для обработки платежей и уведомлений клиентов"
    long = short + " и возвратов"
    a = _post(client, short, "project/queue")
    b = _post(client, long, "project/queue")
    assert b["action"] == "merged" and b["id"] != a["id"]

    params = {"q": "очередь заказов доставка at-least-once", "limit": 10,
              "track_hits": "false", "per_topic": 10}
    live = client.get("/recall", params=params).json()["items"]
    assert {i["id"] for i in live} == {b["id"]}

    history = client.get("/recall", params={**params, "include_superseded": "true"}).json()["items"]
    old = next(i for i in history if i["id"] == a["id"])
    assert old["text"] == short
    assert old["invalid_at"]
    assert old["superseded_by"] == b["id"]


def test_exact_same_text_different_kind_same_topic_is_new_fact(client, mod):
    text = "Правило лимита: одновременно выполняется не больше восьми задач"
    a = _post(client, text, "project/queue", kind="fact")
    b = _post(client, text, "project/queue", kind="decision")

    assert b["action"] == "inserted", b
    assert b["id"] != a["id"]
    rows = sorted(_rows(mod, text), key=lambda r: r["kind"])
    assert [r["kind"] for r in rows] == ["decision", "fact"]
    assert all(not r["invalid_at"] for r in rows)


def test_same_sha_different_kind_same_topic_is_new_fact(client, mod):
    text = "Чанк с одинаковым sha, но другим kind в той же теме — отдельный факт"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    item = anamnesis.RememberIn(text=text, topic="project/a", kind="skill")
    a = asyncio.run(anamnesis._remember_one(item, sha=digest))
    item_b = anamnesis.RememberIn(text=text, topic="project/a", kind="policy")
    b = asyncio.run(anamnesis._remember_one(item_b, sha=digest))

    assert b["action"] == "inserted", b
    assert b["id"] != a["id"]
    rows = sorted(_rows(mod, text), key=lambda r: r["kind"])
    assert [r["kind"] for r in rows] == ["policy", "skill"]


def test_merge_duplicate_pair_refuses_cross_topic_or_kind(client, mod):
    text = "Одинаковый текст для проверки служебного слияния пар"
    a = _post(client, text, "project/a", kind="fact")
    b = _post(client, text, "project/b", kind="fact")
    c = _post(client, text, "project/a", kind="decision")
    con = mod._conn()
    try:
        assert mod._merge_duplicate_pair(con, a["id"], b["id"], mod._now()) is False
        assert mod._merge_duplicate_pair(con, a["id"], c["id"], mod._now()) is False
        con.commit()
    finally:
        con.close()
    rows = _id_rows(mod, [a["id"], b["id"], c["id"]])
    assert len(rows) == 3
    assert all(not r["invalid_at"] for r in rows.values())


def test_dedupe_endpoint_does_not_merge_across_topics(client, mod):
    text = "Одинаковый текст для ручной уборки в двух темах"
    a = _post(client, text, "project/alpha", kind="fact", embed=False)
    b = _post(client, text, "project/beta", kind="fact", embed=False)
    assert a["id"] != b["id"]

    dry = client.post("/dedupe", params={"apply": False, "garbage": False})
    assert dry.status_code == 200, dry.text
    body = dry.json()
    assert body["would_delete"] == 0, body
    assert a["id"] not in body["sample"] and b["id"] not in body["sample"], body

    applied = client.post("/dedupe", params={"apply": True, "garbage": False})
    assert applied.status_code == 200, applied.text
    assert applied.json()["deleted"] == 0, applied.json()
    rows = _id_rows(mod, [a["id"], b["id"]])
    assert set(rows) == {a["id"], b["id"]}
    assert sorted(r["topic"] for r in rows.values()) == ["project/alpha", "project/beta"]


def test_maintenance_does_not_merge_different_wording(client, mod, monkeypatch):
    monkeypatch.setattr(mod, "_vec_ready", True)

    def _one_hot(i):
        v = [0.0] * mod.EMBED_DIM
        v[i] = 1.0
        return v

    async def fake_embed(text):
        return _one_hot(0) if "Лимит" in text else _one_hot(1)

    monkeypatch.setattr(mod, "_embed", fake_embed)
    first = "Лимит одновременных задач в очереди обработки заказов равен 8 единицам"
    second = "Воркеры обрабатывают не более 8 сообщений в минуту при пиковой нагрузке"
    a = _post(client, first, "infra", kind="decision")
    b = _post(client, second, "infra", kind="decision")
    assert a.get("id") and b.get("id") and a["id"] != b["id"], (a, b)

    other = {a["id"]: b["id"], b["id"]: a["id"]}
    texts = {a["id"]: first, b["id"]: second}

    def fake_neighbors(con, vec, kind, limit=6, exclude_id=0):
        fid = other.get(int(exclude_id))
        if fid is None:
            return []
        return [{"id": fid, "text": texts[fid], "topic": "infra", "cos": 0.99}]

    monkeypatch.setattr(mod, "_vec_neighbors", fake_neighbors)
    r = client.post("/maintenance/run", params={"dry_run": False})
    assert r.status_code == 200, r.text
    assert r.json()["actions"]["merged"] == 0, r.json()
    rows = _id_rows(mod, [a["id"], b["id"]])
    assert all(not row["invalid_at"] for row in rows.values())
    assert rows[a["id"]]["text"] == first and rows[b["id"]]["text"] == second
