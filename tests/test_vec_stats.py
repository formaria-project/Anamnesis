"""Одна методика счёта векторов: /health, bench и доки должны совпадать.

Пункт 1.6 бэклога: цифры «сирот векторов» расходились между отчётами
(51 383 против 50 131), потому что считались разными запросами. Теперь формула
одна: сирота — строка `fact_vec`, чей `fact_id` отсутствует в `facts`.
"""
import sqlite3
import struct

import contextd


def _put_vector(fid: int, dim: int | None = None) -> None:
    dim = dim or contextd.EMBED_DIM
    con = contextd._conn()
    try:
        con.execute("INSERT INTO facts(topic,kind,text,created_at,updated_at,valid_from)"
                    " VALUES('t','fact',?, '2026-12-10','2026-12-10','2026-12-10')",
                    (f"текст вектора {fid}",))
        fid = con.execute("SELECT max(id) FROM facts").fetchone()[0]
        con.execute("INSERT OR REPLACE INTO fact_vec(fact_id, embedding) VALUES(?,?)",
                    (fid, struct.pack(f"{dim}f", *([0.01] * dim))))
        con.commit()
    finally:
        con.close()
    return fid


def test_vec_stats_counts_rows_and_facts(client):
    fid = _put_vector(1)
    stats = contextd._vec_stats()
    assert stats["rows"] >= 1
    assert stats["facts"] >= 1
    assert stats["orphans"] == 0, stats


def test_vec_stats_sees_orphan_after_direct_delete(client):
    fid = _put_vector(2)
    con = contextd._conn()
    try:
        con.execute("DELETE FROM facts WHERE id=?", (fid,))
        con.commit()
    finally:
        con.close()
    stats = contextd._vec_stats()
    assert stats["orphans"] >= 1, stats


def test_health_matches_vec_stats(client):
    _put_vector(3)
    h = client.get("/health").json()
    stats = contextd._vec_stats()
    assert h["vec_rows"] == stats["rows"], (h["vec_rows"], stats)
    assert h["vec_orphans"] == stats["orphans"], (h["vec_orphans"], stats)
