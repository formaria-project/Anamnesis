"""Досчёт векторов не трогает следы хода: у них embed=False по замыслу."""
import asyncio

import contextd


def _remember(text, kind):
    item = contextd.RememberIn(text=text, kind=kind, topic="test/reindex",
                               embed=(kind not in contextd.TRACE_KINDS))
    return asyncio.run(contextd._remember_one(item, strict=False, embed=False))


def test_reindex_skips_traces(client, monkeypatch):
    _remember("Обычный факт для досчёта вектора, достаточно длинный текст записи", "fact")
    _remember("Рассуждение хода, которое по правилам живёт только в FTS и без вектора", "reasoning")

    async def fake_embed(text):
        return [0.01] * contextd.EMBED_DIM

    monkeypatch.setattr(contextd, "_embed", fake_embed)
    r = client.post("/reindex", params={"limit": 50})
    assert r.status_code == 200, r.text

    con = contextd._conn()
    try:
        rows = con.execute(
            "SELECT f.kind, count(*) c FROM fact_vec v JOIN facts f ON f.id=v.fact_id "
            "GROUP BY f.kind").fetchall()
    finally:
        con.close()
    kinds = {row["kind"]: row["c"] for row in rows}
    assert kinds.get("fact", 0) >= 1, kinds
    assert kinds.get("reasoning", 0) == 0, kinds
