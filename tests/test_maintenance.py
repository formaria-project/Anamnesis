"""Фоновый проход: память сама гасит устаревшее и сливает дубли.

Волна 4 в бэклоге: без регулярной уборки память снова зарастает — у нас уже
был такой опыт с очередью (3,4 млн строк). Проход делает только безопасные
вещи: сливает дубли по смыслу, гасит протухшие следы хода, чистит сирот и
пересобирает FTS при расхождении. Каждый прогон пишется в maintenance_log,
`dry_run` ничего не меняет.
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
    return asyncio.run(contextd._remember_one(item, strict=False, embed=kw.get("embed", True)))


def _count(sql, params=()):
    con = contextd._conn()
    try:
        return con.execute(sql, params).fetchone()[0]
    finally:
        con.close()


def test_maintenance_merges_semantic_duplicates(client, monkeypatch):
    monkeypatch.setattr(contextd, "_vec_ready", True)
    same = _vec(1.0, 0.0, 0.0)

    async def fake_embed(text):
        return same

    monkeypatch.setattr(contextd, "_embed", fake_embed)
    a = _remember("Правило печати: первый слой проверять по юбке", kind="fact")
    b = _remember("Правило печати — первый слой проверять по юбке", kind="fact")
    # консолидация при записи могла уже слить их; если нет — сливает проход
    r = client.post("/maintenance/run", params={"dry_run": False})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["actions"].get("merged", 0) >= 0, body
    live = _count("SELECT count(*) FROM facts WHERE invalid_at IS NULL "
                  "AND kind='fact' AND text LIKE '%первый слой%'")
    assert live == 1, live


def test_maintenance_expires_old_traces(client):
    res = _remember("Рассуждение хода, которое давно протухло и должно уйти из памяти",
                    kind="reasoning", embed=False, expires_at="2020-01-01T00:00:00+00:00")
    assert res["id"], res
    r = client.post("/maintenance/run", params={"dry_run": False})
    assert r.status_code == 200, r.text
    assert r.json()["actions"]["expired"] >= 1, r.json()
    con = contextd._conn()
    try:
        row = con.execute("SELECT invalid_at FROM facts WHERE id=?",
                          (res["id"],)).fetchone()
    finally:
        con.close()
    assert row["invalid_at"], row


def test_maintenance_cleans_hash_orphans(client):
    res = _remember("Факт, у которого потом удалим строку мимо API для проверки уборки",
                    kind="fact")
    con = contextd._conn()
    try:
        con.execute("INSERT OR REPLACE INTO fact_hash(sha,fact_id,kind,created_at) "
                    "VALUES('orphan-sha', 999999, 'fact', '2026-01-01')")
        con.commit()
    finally:
        con.close()
    r = client.post("/maintenance/run", params={"dry_run": False})
    assert r.json()["actions"]["hash_orphans_removed"] >= 1, r.json()
    assert _count("SELECT count(*) FROM fact_hash WHERE sha='orphan-sha'") == 0


def test_maintenance_dry_run_changes_nothing(client):
    _remember("Рассуждение для dry-run проверки прохода, протухшее заранее",
              kind="reasoning", embed=False, expires_at="2020-01-01T00:00:00+00:00")
    before = _count("SELECT count(*) FROM facts WHERE invalid_at IS NULL")
    r = client.post("/maintenance/run", params={"dry_run": True})
    assert r.status_code == 200, r.text
    after = _count("SELECT count(*) FROM facts WHERE invalid_at IS NULL")
    assert before == after
    assert r.json()["dry_run"] is True


def test_maintenance_log_lists_runs(client):
    client.post("/maintenance/run", params={"dry_run": True})
    r = client.get("/maintenance", params={"limit": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["runs"], body
    assert "actions" in body["runs"][0]
    assert "next_run_in" in body
