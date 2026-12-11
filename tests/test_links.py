"""Типизированные связи между фактами: «через что связано» и противоречия.

Сущности уже извлекаются в fact_entity, но связей между фактами не было:
поиск отвечал «вот похожие строки», а не «этот факт про тот же диск» или
«эти два утверждения противоречат друг другу». Связи бывают:
related (общие редкие сущности), supersedes (версии одного утверждения),
contradicts (похожий смысл, разные числа) и manual (поставлена руками).
"""
import asyncio
import math

import contextd


def _vec(*main: float) -> list[float]:
    vec = list(main) + [0.0] * (contextd.EMBED_DIM - len(main))
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def _remember(text, **kw):
    item = contextd.RememberIn(text=text, **kw)
    return asyncio.run(contextd._remember_one(item, strict=False,
                                              embed=kw.get("embed", True)))


def _links(src=None, dst=None, kind=None):
    con = contextd._conn()
    try:
        sql = "SELECT * FROM fact_link WHERE invalid_at IS NULL"
        params = []
        if src:
            sql += " AND src_id=?"
            params.append(src)
        if dst:
            sql += " AND dst_id=?"
            params.append(dst)
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        return [dict(r) for r in con.execute(sql + " ORDER BY id", params)]
    finally:
        con.close()


def test_shared_entities_create_related_link(client):
    a = _remember("Сервер 192.168.88.161 держит память contextd на диске nvme0n1",
                  kind="fact", topic="infra/server")
    b = _remember("На 192.168.88.161 диск nvme0n1 — единственный быстрый для contextd",
                  kind="fact", topic="infra/server")
    links = _links()
    assert links, "факты с общими редкими сущностями должны быть связаны"
    pair = [row for row in links if {row["src_id"], row["dst_id"]} == {a["id"], b["id"]}]
    assert pair and pair[0]["kind"] == "related", links
    assert pair[0]["confidence"] > 0, pair


def test_rest_endpoints_related_and_links(client):
    a = _remember("Принтер AD5X с блоком PF450 пишет таймлапс на 192.168.88.161",
                  kind="fact", topic="infra/printer")
    b = _remember("Таймлапс с принтера AD5X: блок PF450, адрес 192.168.88.161",
                  kind="fact", topic="infra/printer")
    r = client.get("/related", params={"id": a["id"], "limit": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    ids = [item["id"] for item in body["items"]]
    assert b["id"] in ids, body

    r2 = client.get("/links", params={"id": a["id"]})
    assert r2.status_code == 200, r2.text
    assert r2.json()["links"], r2.json()


def test_supersede_link_created(client, monkeypatch):
    monkeypatch.setattr(contextd, "_vec_ready", True)
    old_v, new_v = _vec(1.0, 0.0), _vec(0.97, 0.05)

    async def fake_embed(text):
        return old_v if "45" in text else new_v

    monkeypatch.setattr(contextd, "_embed", fake_embed)
    a = _remember("Порог нависания 45 градусов для PLA", kind="settings",
                  topic="print/profile")
    b = _remember("Порог нависания 50 градусов для PLA", kind="settings",
                  topic="print/profile")
    links = _links(kind="supersedes")
    assert links, "смена значения должна оставить связь supersedes"
    assert any(row["src_id"] == b["id"] and row["dst_id"] == a["id"] for row in links), links


def test_conflicts_detects_different_values(client, monkeypatch):
    monkeypatch.setattr(contextd, "_vec_ready", True)
    near = _vec(1.0, 0.02)

    async def fake_embed(text):
        return near

    monkeypatch.setattr(contextd, "_embed", fake_embed)
    a = _remember("Температура сопла для PETG — 240 градусов", kind="fact",
                  topic="print/profile")
    b = _remember("Температура сопла для PETG — 250 градусов", kind="fact",
                  topic="print/profile")
    conflicts = client.get("/conflicts", params={"limit": 10})
    assert conflicts.status_code == 200, conflicts.text
    pairs = conflicts.json()["items"]
    assert any({item["a"]["id"], item["b"]["id"]} == {a["id"], b["id"]} for item in pairs), pairs


def test_manual_link_and_delete(client):
    a = _remember("Факт-источник связи для ручной проверки эндпоинта link",
                  kind="fact", topic="test/links")
    b = _remember("Второй факт-цель связи для ручной проверки эндпоинта link",
                  kind="fact", topic="test/links")
    created = client.post("/link", json={"src_id": a["id"], "dst_id": b["id"],
                                         "kind": "manual", "note": "проверка"})
    assert created.status_code == 200, created.text
    link_id = created.json()["id"]
    assert any(row["id"] == link_id for row in _links(kind="manual"))
    deleted = client.request("DELETE", "/link", params={"id": link_id})
    assert deleted.status_code == 200, deleted.text
    assert not [row for row in _links(kind="manual") if row["id"] == link_id]
