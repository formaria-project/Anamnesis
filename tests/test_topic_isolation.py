"""Тема — часть идентичности записи.

Одинаковый или почти одинаковый текст в другой теме — отдельный факт.
Внутри одной темы exact duplicate подтверждает запись, а near-dup с более
длинным текстом создаёт новую версию, не перезаписывая старую.
"""

import asyncio
import hashlib

import contextd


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
    item = contextd.RememberIn(text=text, topic="project/a", kind="skill")
    a = asyncio.run(contextd._remember_one(item, sha=digest))
    item_b = contextd.RememberIn(text=text, topic="project/b", kind="skill")
    b = asyncio.run(contextd._remember_one(item_b, sha=digest))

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
