"""Типизированный граф знаний: узлы/рёбра, обход, сигнал recall, конфликты."""
import asyncio

import contextd


def _remember(text, **kw):
    item = contextd.RememberIn(text=text, **kw)
    return asyncio.run(contextd._remember_one(item, strict=False,
                                              embed=kw.get("embed", False)))


def test_graph_is_built_and_queryable_after_remember(client):
    r = client.post("/remember", json={
        "text": "Сервер Aurora AD5X с адресом 192.168.88.161 использует PostgreSQL",
        "topic": "graph/base", "kind": "fact", "embed": False})
    assert r.status_code == 200 and r.json()["action"] == "inserted", r.text
    fid = r.json()["id"]

    stats = client.get("/graph/stats").json()
    assert stats["nodes"] >= 3 and stats["edges"] >= 2, stats
    assert stats["pending_facts"] == 0
    assert stats["edges_by_kind"].get("mentions", 0) >= 2

    found = client.get("/graph/search", params={"q": "AD5X"}).json()
    assert found["count"] >= 1, found
    code_node = next(item for item in found["items"] if item["kind"] == "code")

    facts = client.get("/graph/facts", params={"id": code_node["id"]}).json()
    assert [f["id"] for f in facts["items"]] == [fid], facts

    fact_node = client.get("/graph/search", params={"q": f"fact:{fid}"}).json()
    assert fact_node["count"] == 1, fact_node
    node_id = fact_node["items"][0]["id"]
    detail = client.get(f"/graph/node/{node_id}").json()
    assert detail["node"]["kind"] == "fact" and detail["fact"]["id"] == fid
    mention_edges = [e for e in detail["edges"] if e["kind"] == "mentions"]
    assert len(mention_edges) >= 2 and all(e["direction"] == "out" for e in mention_edges)

    neigh = client.get("/graph/neighbors", params={"id": node_id, "hops": 1}).json()
    assert any(i["id"] == code_node["id"] and i["distance"] == 1
               for i in neigh["items"]), neigh


def test_manual_typed_graph_multihop_path_and_direction(client):
    p = client.post("/graph/node", json={"name": "Meridian Graph Project",
                                         "kind": "project"}).json()["node"]
    s = client.post("/graph/node", json={"name": "Aurora Index Service",
                                         "kind": "service"}).json()["node"]
    t = client.post("/graph/node", json={"name": "PostgreSQL 16 Vector",
                                         "kind": "technology"}).json()["node"]
    e1 = client.post("/graph/edge", json={"src": "Meridian Graph Project",
                                          "dst": "Aurora Index Service",
                                          "kind": "depends_on", "evidence": "архитектура"})
    e2 = client.post("/graph/edge", json={"src": "Aurora Index Service",
                                          "dst": "PostgreSQL 16 Vector",
                                          "kind": "depends_on", "evidence": "хранилище"})
    assert e1.status_code == 200 and e2.status_code == 200
    assert e1.json()["src_id"] == p["id"] and e2.json()["dst_id"] == t["id"]

    path = client.get("/graph/path", params={
        "src": p["id"], "dst": t["id"], "max_hops": 2}).json()
    assert path["found"] is True and path["distance"] == 2, path
    assert path["node_ids"] == [p["id"], s["id"], t["id"]]
    assert [e["kind"] for e in path["edges"]] == ["depends_on", "depends_on"]

    # Направление важно: обратного пути depends_on нет, а неориентированный есть.
    back = client.get("/graph/path", params={
        "src": t["id"], "dst": p["id"], "max_hops": 2, "directed": "true"}).json()
    assert back["found"] is False
    undirected = client.get("/graph/path", params={
        "src": t["id"], "dst": p["id"], "max_hops": 2}).json()
    assert undirected["found"] is True and undirected["distance"] == 2

    near = client.get("/graph/neighbors", params={
        "id": p["id"], "hops": 1, "relation": "depends_on"}).json()
    ids = {i["id"]: i for i in near["items"]}
    assert s["id"] in ids and ids[s["id"]]["distance"] == 1
    assert ids[s["id"]]["via_edge_kind"] == "depends_on"
    assert t["id"] not in ids

    # Неизвестный тип ребра не принимается: граф типизирован, а не free-form.
    bad = client.post("/graph/edge", json={"src": p["id"], "dst": s["id"], "kind": "любит"})
    assert bad.status_code in (400, 422)


def test_graph_signal_adds_related_fact_only_when_enabled(client):
    a = client.post("/remember", json={
        "text": "Сервис Aurora GraphRank обрабатывает заявки Meridian",
        "topic": "graph/rank", "kind": "fact", "embed": False}).json()
    b = client.post("/remember", json={
        "text": "Хранилище Glacier сохраняет снимки ночного резервирования",
        "topic": "graph/rank", "kind": "fact", "embed": False}).json()
    assert a["action"] == "inserted" and b["action"] == "inserted"
    linked = client.post("/graph/edge", json={
        "src": f"fact:{a['id']}", "dst": f"fact:{b['id']}",
        "kind": "related", "confidence": 1.0, "evidence": "общий контур"})
    assert linked.status_code == 200, linked.text

    off = client.get("/recall", params={
        "q": "Meridian", "limit": 10, "graph_w": 0,
        "track_hits": "false"}).json()
    off_ids = [i["id"] for i in off["items"]]
    assert a["id"] in off_ids and b["id"] not in off_ids, off
    assert off["channels"]["graph"] == 0

    on = client.get("/recall", params={
        "q": "Meridian", "limit": 10, "graph_w": 1.0, "graph_hops": 2,
        "track_hits": "false"}).json()
    by_id = {i["id"]: i for i in on["items"]}
    assert b["id"] in by_id, on
    assert by_id[b["id"]]["graph_hops"] >= 1
    assert on["channels"]["graph"] >= 1
    assert b["id"] not in off_ids


def test_conflict_object_resolution_soft_invalidates_loser(client):
    a = _remember("Конфликтный факт A: сервис Aurora слушает порт 8080",
                  topic="graph/conflict", kind="fact")
    b = _remember("Конфликтный факт B: сервис Aurora слушает порт 9090",
                  topic="graph/conflict", kind="fact")
    made = client.post("/link", json={"src_id": a["id"], "dst_id": b["id"],
                                      "kind": "contradicts", "note": "ручная проверка"})
    assert made.status_code == 200, made.text
    items = client.get("/conflicts").json()["items"]
    card = next(i for i in items if {i["a"]["id"], i["b"]["id"]} == {a["id"], b["id"]})
    assert card["status"] == "open" and card["source"] == "manual"
    assert card["id"] and card["link_id"]

    resolved = client.post(f"/conflicts/{card['id']}/resolve",
                           json={"action": "keep_a", "note": "верен порт A"}).json()
    assert resolved["ok"] and resolved["winner_id"] == a["id"]
    assert resolved["loser_id"] == b["id"]
    con = contextd._conn()
    try:
        old = con.execute("SELECT invalid_at,superseded_by FROM facts WHERE id=?",
                          (b["id"],)).fetchone()
        winner = con.execute("SELECT invalid_at FROM facts WHERE id=?",
                             (a["id"],)).fetchone()
        link = con.execute(
            "SELECT kind FROM fact_link WHERE src_id=? AND dst_id=? AND kind='supersedes'",
            (a["id"], b["id"])).fetchone()
    finally:
        con.close()
    assert old["invalid_at"] and old["superseded_by"] == a["id"]
    assert winner["invalid_at"] is None and link is not None

    assert all(i["id"] != card["id"] for i in client.get("/conflicts").json()["items"])
    history = client.get("/conflicts", params={"status": "resolved"}).json()["items"]
    assert any(i["id"] == card["id"] and i["resolution"] == "keep_a" for i in history)
    again = client.post(f"/conflicts/{card['id']}/resolve", json={"action": "both"})
    assert again.status_code == 409
    assert client.get("/consolidation", params={"action": "conflict-resolve"}).json()["count"] == 1


def test_graph_backfill_and_forget_cleanup(client):
    fid = _remember("Резервный узел BackfillNode 10.9.8.7 используется для проверки",
                    topic="graph/backfill", kind="fact")["id"]
    con = contextd._conn()
    try:
        con.execute("DELETE FROM graph_edge")
        con.execute("DELETE FROM graph_node")
        con.commit()
    finally:
        con.close()
    assert client.get("/graph/stats").json()["pending_facts"] == 1
    out = client.post("/graph/backfill", params={"max_batches": 5}).json()
    assert out["ok"] and out["indexed"] >= 1 and out["left"] == 0, out
    stats = client.get("/graph/stats").json()
    assert stats["pending_facts"] == 0 and stats["nodes"] >= 2

    gone = client.delete("/forget", params={"id": fid})
    assert gone.status_code == 200 and gone.json()["deleted"] == 1
    stats = client.get("/graph/stats").json()
    assert stats["nodes"] == 0 and stats["edges"] == 0, stats


def test_mcp_memory_graph_tool_dispatches(monkeypatch):
    import contextd_mcp

    names = {tool["name"] for tool in contextd_mcp.TOOLS}
    assert "memory_graph" in names
    calls = []

    def fake_call(method, path, body=None, params=None):
        calls.append((method, path, params))
        return {"ok": True, "found": True}

    monkeypatch.setattr(contextd_mcp, "_call", fake_call)
    out = contextd_mcp._dispatch("memory_graph", {
        "action": "path", "src": 3, "dst": 9, "hops": 2, "directed": True})
    assert '"found":true' in out
    assert calls[-1][0] == "GET" and calls[-1][1] == "/graph/path"
    assert calls[-1][2]["src"] == 3 and calls[-1][2]["dst"] == 9
    assert calls[-1][2]["max_hops"] == 2 and calls[-1][2]["directed"] == "true"
    contextd_mcp._dispatch("memory_graph", {"action": "search", "query": "Aurora",
                                            "kind": "service", "limit": 5})
    assert calls[-1][1] == "/graph/search"
    assert calls[-1][2] == {"q": "Aurora", "limit": 5, "kind": "service"}
