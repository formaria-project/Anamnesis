"""Интеграционные тесты PostgreSQL + pgvector бэкенда contextd.

Запуск (отдельная тестовая база, не прод):
  CONTEXTD_BACKEND=postgres \
  CONTEXTD_TEST_PG_DSN='postgresql://contextd:pass@127.0.0.1:5433/contextd_test' \
  pytest -q tests/test_postgres_backend.py

Без CONTEXTD_TEST_PG_DSN модуль пропускается: обычный `pytest -q` продолжает
гонять 233 SQLite-теста без внешних сервисов.
"""
import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("CONTEXTD_TEST_PG_DSN"),
    reason="CONTEXTD_TEST_PG_DSN not set (PostgreSQL integration tests)",
)
if os.environ.get("CONTEXTD_BACKEND") != "postgres":
    pytest.skip("run with CONTEXTD_BACKEND=postgres", allow_module_level=True)

import contextd  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

TABLES = (
    "fact_vec", "fact_search", "fact_link", "consolidation_log",
    "maintenance_log", "ingest_queue", "version_chunk", "source_version",
    "fact_entity", "fact_hash", "fact_keys", "facts",
)


@pytest.fixture()
def api():
    with TestClient(contextd.app) as c:
        con = contextd._conn()
        try:
            con.execute("TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY")
            con.commit()
        finally:
            con.close()
        yield c


def test_health_and_doctor_on_postgres(api):
    h = api.get("/health").json()
    assert h["ok"] is True and h["backend"] == "postgres"
    assert h["sqlite_vec"] is False and h["pgvector"] is True
    assert h["facts"] == 0 and h["vec_rows"] == 0
    d = api.get("/doctor").json()
    assert d["healthy"] is True, [c for c in d["checks"] if not c["ok"]]
    s = api.get("/stats").json()
    assert s["facts"] == 0 and s["pinned"] == 0 and s["topics"] == []


def test_remember_duplicate_recall_and_forget(api):
    # IP:port exercises _index_entities / ON CONFLICT(fact_id,entity), where
    # PostgreSQL rejects an unqualified target column in an UPSERT expression.
    text = "zzpgintegration уникальный факт про PostgreSQL бэкенд на 10.20.30.40:65535"
    r1 = api.post("/remember", json={"text": text, "topic": "test/pg", "kind": "fact"})
    assert r1.status_code == 200
    j1 = r1.json()
    assert j1["action"] == "inserted" and j1["id"] > 0
    fid = j1["id"]

    r2 = api.post("/remember", json={"text": text, "topic": "test/pg", "kind": "fact"})
    assert r2.json()["action"] == "duplicate"
    assert r2.json()["id"] == fid

    s = api.get("/stats").json()
    assert s["facts"] == 1 and s["pinned"] == 0
    assert s["topics"] == [["test/pg", 1]]

    r = api.get("/recall", params={"q": "zzpgintegration PostgreSQL", "limit": 5,
                                   "track_hits": "false"})
    assert r.status_code == 200
    ids = [i["id"] for i in r.json()["items"]]
    assert fid in ids

    con = contextd._conn()
    try:
        assert con.execute("SELECT count(*) c FROM fact_search WHERE fact_id=?",
                           (fid,)).fetchone()["c"] == 1
        assert con.execute("SELECT count(*) c FROM facts WHERE id=?",
                           (fid,)).fetchone()["c"] == 1
        assert con.execute("SELECT count(*) c FROM fact_entity WHERE fact_id=?",
                           (fid,)).fetchone()["c"] >= 1
    finally:
        con.close()

    r = api.delete("/forget", params={"id": fid})
    assert r.status_code == 200 and r.json()["deleted"] == 1
    con = contextd._conn()
    try:
        assert con.execute("SELECT count(*) c FROM facts").fetchone()["c"] == 0
        assert con.execute("SELECT count(*) c FROM fact_search").fetchone()["c"] == 0
        assert con.execute("SELECT count(*) c FROM fact_keys").fetchone()["c"] == 0
    finally:
        con.close()
    assert api.get("/recall", params={"q": "zzpgintegration"}).json()["items"] == []


def test_long_text_uses_md5_unique_index(api):
    # >2704 байт: такой text нельзя класть в обычный btree-индекс PostgreSQL.
    text = "zzlongpg " + ("длинный факт для проверки уникального индекса " * 90)
    assert len(text.encode("utf-8")) > 3000
    r1 = api.post("/remember", json={"text": text, "topic": "test/long", "kind": "fact"})
    assert r1.status_code == 200 and r1.json()["action"] == "inserted"
    r2 = api.post("/remember", json={"text": text, "topic": "test/long", "kind": "fact"})
    assert r2.status_code == 200 and r2.json()["action"] == "duplicate"
    assert r2.json()["id"] == r1.json()["id"]


def test_pgvector_upsert_and_neighbor_query(api):
    fid = api.post("/remember", json={
        "text": "zzvectorpg факт с вектором для pgvector", "topic": "test/vec",
        "kind": "fact"}).json()["id"]
    vec = [0.01] * contextd.EMBED_DIM
    contextd._store_vector(fid, vec, {"text": "zzvectorpg"})
    con = contextd._conn()
    try:
        assert con.execute("SELECT count(*) c FROM fact_vec").fetchone()["c"] == 1
        neigh = contextd._vec_neighbors(con, vec, "fact", limit=3)
        assert neigh and neigh[0]["id"] == fid
        assert neigh[0]["cos"] > 0.99
    finally:
        con.close()
    stats = contextd._vec_stats()
    assert stats == {"facts": 1, "rows": 1, "orphans": 0}


def test_search_trigger_updates_after_direct_update(api):
    fid = api.post("/remember", json={
        "text": "zzoldtok факт до обновления", "topic": "test/trigger",
        "kind": "fact"}).json()["id"]
    con = contextd._conn()
    try:
        con.execute("UPDATE facts SET text=? WHERE id=?",
                    ("zznewtok факт после обновления", fid))
        con.commit()
    finally:
        con.close()
    found = api.get("/recall", params={"q": "zznewtok", "limit": 3,
                                       "track_hits": "false"}).json()["items"]
    assert [i["id"] for i in found] == [fid]
    old = api.get("/recall", params={"q": "zzoldtok", "limit": 3,
                                     "track_hits": "false"}).json()["items"]
    assert old == []


def test_source_version_uses_returning_id(api):
    fid = api.post("/remember", json={
        "text": "zzversionpg факт версии источника", "topic": "test/versions",
        "kind": "fact"}).json()["id"]
    con = contextd._conn()
    try:
        out = contextd._version_publish(con, "/tmp/zzversionpg.py", "sha-1", 1,
                                         "test", chunk_ids=[fid])
        con.commit()
        assert out["id"] > 0 and out["action"] == "published"
        live = contextd._version_live(con, "/tmp/zzversionpg.py")
        assert live and live["id"] == out["id"]
        chunks = contextd._version_chunks(con, out["id"])
        assert [c["id"] for c in chunks] == [fid]
    finally:
        con.close()
