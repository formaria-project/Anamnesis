"""Интеграционные тесты PostgreSQL + pgvector бэкенда Anamnesis.

Запуск (отдельная тестовая база, не рабочая):
  ANAMNESIS_BACKEND=postgres \
  ANAMNESIS_TEST_PG_DSN='postgresql://anamnesis:pass@127.0.0.1:5433/anamnesis_test' \
  pytest -q tests/test_postgres_backend.py

Без ANAMNESIS_TEST_PG_DSN модуль пропускается: обычный `pytest -q` продолжает
гонять SQLite-тесты без внешних сервисов.
"""
import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("ANAMNESIS_TEST_PG_DSN"),
    reason="ANAMNESIS_TEST_PG_DSN not set (PostgreSQL integration tests)",
)
if os.environ.get("ANAMNESIS_BACKEND") != "postgres":
    pytest.skip("run with ANAMNESIS_BACKEND=postgres", allow_module_level=True)

import anamnesis  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

TABLES = (
    "work_fact_link", "work_event", "work_task_session", "work_dependency",
    "work_task", "work_session", "work_project",
    "timeline_fact", "timeline_event", "profile_slot",
    "memfs_block", "memfs_revision", "memfs_commit", "memfs_doc",
    "code_edge", "code_symbol", "code_file", "code_repo",
    "platform_auth_flow", "platform_auth_event", "platform_session",
    "platform_identity", "platform_account", "platform_group_map",
    "platform_member", "platform_profile", "platform_team",
    "platform_token", "platform_tenant",
    "fact_vec", "fact_search", "fact_link", "consolidation_log",
    "maintenance_log", "ingest_queue", "version_chunk", "source_version",
    "llm_job", "fact_conflict", "graph_edge", "graph_node",
    "fact_entity", "fact_hash", "fact_keys", "fact_meta", "facts",
)


@pytest.fixture()
def api():
    with TestClient(anamnesis.app) as c:
        con = anamnesis._conn()
        try:
            con.execute("TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY")
            anamnesis._seed_platform(con)
            con.commit()
        finally:
            con.close()
        yield c


def test_pg_schema_v6_usage_columns_and_migration(api):
    """Схема v6: use_count/last_used_at, CHECK и миграция v5→v6 без backfill."""
    import pg_store

    schema = "schema_v6_usage"
    con = anamnesis._control_conn()
    ts = "2026-12-30T10:00:00+00:00"
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        def _cols() -> dict[str, dict]:
            rows = con.execute(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema=? AND table_name='facts'", (schema,)).fetchall()
            return {r["column_name"]: dict(r) for r in rows}

        cols = _cols()
        assert cols["use_count"]["data_type"] == "integer"
        assert cols["use_count"]["is_nullable"] == "NO"
        assert "0" in (cols["use_count"]["column_default"] or "")
        assert cols["last_used_at"]["data_type"] == "text"
        assert cols["last_used_at"]["is_nullable"] == "NO"
        assert "''" in (cols["last_used_at"]["column_default"] or "")
        assert str(con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
).fetchone()["value"]) == "8" == str(pg_store.PG_SCHEMA_VERSION)
        checks = {
            r["conname"]: r["convalidated"] for r in con.execute(
                "SELECT c.conname, c.convalidated FROM pg_constraint c "
                "JOIN pg_class r ON r.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE n.nspname = ? AND r.relname = 'facts' "
                "AND c.contype = 'c'", (schema,))
        }
        assert checks.get("facts_use_count_chk") is True, checks

        fid = int(con.execute(
            f"INSERT INTO {schema}.facts(topic,kind,text,hits,created_at,updated_at) "
            "VALUES('m','fact','v6-legacy-fact',7,?,?) RETURNING id",
            (ts, ts)).fetchone()["id"])
        con.execute(f"ALTER TABLE {schema}.facts "
                    "DROP CONSTRAINT facts_use_count_chk")
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN use_count")
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN last_used_at")
        con.execute(f"UPDATE {schema}.meta SET value='5' "
                    "WHERE key='pg_schema_version'")
        con.commit()
        old_cols = _cols()
        assert "use_count" not in old_cols and "last_used_at" not in old_cols

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        cols = _cols()
        assert cols["use_count"]["data_type"] == "integer"
        assert cols["use_count"]["is_nullable"] == "NO"
        assert cols["last_used_at"]["data_type"] == "text"
        assert cols["last_used_at"]["is_nullable"] == "NO"
        row = dict(con.execute(
            f"SELECT hits, use_count, last_used_at FROM {schema}.facts WHERE id=?",
            (fid,)).fetchone())
        assert row["hits"] == 7
        assert row["use_count"] == 0 and row["last_used_at"] == ""
        assert str(con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
).fetchone()["value"]) == "8"
        checks = {
            r["conname"]: r["convalidated"] for r in con.execute(
                "SELECT c.conname, c.convalidated FROM pg_constraint c "
                "JOIN pg_class r ON r.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE n.nspname = ? AND r.relname = 'facts' "
                "AND c.contype = 'c'", (schema,))
        }
        assert checks.get("facts_use_count_chk") is True, checks
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.facts(topic,kind,text,use_count,"
                "created_at,updated_at) VALUES('m','fact','bad-use',-1,?,?)",
                (ts, ts))
        fid2 = int(con.execute(
            f"INSERT INTO {schema}.facts(topic,kind,text,created_at,updated_at) "
            "VALUES('m','fact','v6-new',?,?) RETURNING id", (ts, ts)).fetchone()["id"])
        new = dict(con.execute(
            f"SELECT use_count, last_used_at FROM {schema}.facts WHERE id=?",
            (fid2,)).fetchone())
        assert new["use_count"] == 0 and new["last_used_at"] == ""
        con.execute(
            f"UPDATE {schema}.facts SET use_count=3, last_used_at=? WHERE id=?",
            (ts, fid2))
        con.commit()
        updated = dict(con.execute(
            f"SELECT use_count, last_used_at FROM {schema}.facts WHERE id=?",
            (fid2,)).fetchone())
        assert updated["use_count"] == 3 and updated["last_used_at"] == ts
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()


def test_pg_schema_v7_policy_columns_and_migration(api):
    """Схема v7: категория/провенанс политики, platform_policy и миграция v6→v7."""
    import pg_store

    schema = "schema_v7_policy"
    con = anamnesis._control_conn()
    ts = "2026-12-30T12:00:00+00:00"
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        assert str(con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
        ).fetchone()["value"]) == "8" == str(pg_store.PG_SCHEMA_VERSION)

        def _cols() -> dict[str, dict]:
            rows = con.execute(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema=? AND table_name='facts'", (schema,)).fetchall()
            return {r["column_name"]: dict(r) for r in rows}

        cols = _cols()
        assert cols["category"]["data_type"] == "text"
        assert cols["category"]["is_nullable"] == "NO"
        assert "''" in (cols["category"]["column_default"] or "")
        assert cols["policy_version"]["data_type"] == "integer"
        assert cols["policy_version"]["is_nullable"] == "NO"
        assert "0" in (cols["policy_version"]["column_default"] or "")
        assert cols["policy_ref"]["data_type"] == "text"
        assert cols["policy_ref"]["is_nullable"] == "NO"
        assert "''" in (cols["policy_ref"]["column_default"] or "")
        checks = {
            r["conname"]: r["convalidated"] for r in con.execute(
                "SELECT c.conname, c.convalidated FROM pg_constraint c "
                "JOIN pg_class r ON r.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE n.nspname = ? AND r.relname = 'facts' "
                "AND c.contype = 'c'", (schema,))
        }
        assert checks.get("facts_policy_version_chk") is True, checks
        indexes = {r["indexname"] for r in con.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname=?", (schema,))}
        assert "ix_facts_category" in indexes
        pcols = {r["column_name"] for r in con.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=? AND table_name='platform_policy'", (schema,))}
        assert {"scope_kind", "scope_id", "version", "policy", "created_at",
                "updated_by"} <= pcols

        # Откатываем схему к v6: колонок и таблицы политик ещё нет, а старый
        # факт должен пережить миграцию без выдуманной категории/версии.
        fid = int(con.execute(
            f"INSERT INTO {schema}.facts(topic,kind,text,created_at,updated_at) "
            "VALUES('m','fact','v7-legacy-fact',?,?) RETURNING id",
            (ts, ts)).fetchone()["id"])
        con.execute(f"ALTER TABLE {schema}.facts "
                    "DROP CONSTRAINT facts_policy_version_chk")
        con.execute(f"DROP INDEX {schema}.ix_facts_category")
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN category")
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN policy_version")
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN policy_ref")
        con.execute(f"DROP TABLE {schema}.platform_policy")
        con.execute(f"UPDATE {schema}.meta SET value='6' "
                    "WHERE key='pg_schema_version'")
        con.commit()
        assert "category" not in _cols()

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        cols = _cols()
        assert cols["category"]["data_type"] == "text"
        assert cols["policy_version"]["data_type"] == "integer"
        assert cols["policy_ref"]["data_type"] == "text"
        legacy = dict(con.execute(
            f"SELECT category, policy_version, policy_ref FROM {schema}.facts "
            "WHERE id=?", (fid,)).fetchone())
        assert legacy == {"category": "", "policy_version": 0, "policy_ref": ""}
        con.execute(
            f"INSERT INTO {schema}.platform_policy(scope_kind,scope_id,version,"
            "policy,created_at,updated_by) VALUES('tenant','default',1,?,?,?)",
            ('{"include":["deploy"]}', ts, "test"))
        con.commit()
        row = con.execute(
            f"SELECT policy, version FROM {schema}.platform_policy "
            "WHERE scope_kind='tenant' AND scope_id='default'").fetchone()
        assert row["version"] == 1 and '"deploy"' in row["policy"]
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.facts(topic,kind,text,policy_version,"
                "created_at,updated_at) VALUES('m','fact','bad-policy-version',"
                "-3,?,?)", (ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.platform_policy(scope_kind,scope_id,version,"
                "policy,created_at) VALUES('other','x',1,?,?)", ("{}", ts))
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()


def test_pg_schema_v8_feedback_columns_and_migration(api):
    """Схема v8: useful_count/wrong_count, CHECK и миграция v7→v8 без backfill."""
    import pg_store

    schema = "schema_v8_feedback"
    con = anamnesis._control_conn()
    ts = "2026-12-30T14:00:00+00:00"
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        assert str(con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
        ).fetchone()["value"]) == "8" == str(pg_store.PG_SCHEMA_VERSION)

        def _cols() -> dict[str, dict]:
            rows = con.execute(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema=? AND table_name='facts'", (schema,)).fetchall()
            return {r["column_name"]: dict(r) for r in rows}

        def _checks() -> dict[str, bool]:
            return {
                r["conname"]: r["convalidated"] for r in con.execute(
                    "SELECT c.conname, c.convalidated FROM pg_constraint c "
                    "JOIN pg_class r ON r.oid = c.conrelid "
                    "JOIN pg_namespace n ON n.oid = r.relnamespace "
                    "WHERE n.nspname = ? AND r.relname = 'facts' "
                    "AND c.contype = 'c'", (schema,))
            }

        cols = _cols()
        for name in ("useful_count", "wrong_count"):
            assert cols[name]["data_type"] == "integer"
            assert cols[name]["is_nullable"] == "NO"
            assert "0" in (cols[name]["column_default"] or "")
        checks = _checks()
        assert checks.get("facts_useful_count_chk") is True, checks
        assert checks.get("facts_wrong_count_chk") is True, checks

        # Откатываем схему к v7: колонок оценок ещё нет, мета = 7.
        fid = int(con.execute(
            f"INSERT INTO {schema}.facts(topic,kind,text,hits,created_at,updated_at) "
            "VALUES('m','fact','v8-legacy-fact',7,?,?) RETURNING id",
            (ts, ts)).fetchone()["id"])
        for name in ("facts_useful_count_chk", "facts_wrong_count_chk"):
            con.execute(f"ALTER TABLE {schema}.facts DROP CONSTRAINT {name}")
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN useful_count")
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN wrong_count")
        con.execute(f"UPDATE {schema}.meta SET value='7' "
                    "WHERE key='pg_schema_version'")
        con.commit()
        assert "useful_count" not in _cols() and "wrong_count" not in _cols()

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        cols = _cols()
        for name in ("useful_count", "wrong_count"):
            assert cols[name]["data_type"] == "integer"
            assert cols[name]["is_nullable"] == "NO"
            assert "0" in (cols[name]["column_default"] or "")
        row = dict(con.execute(
            f"SELECT hits, useful_count, wrong_count FROM {schema}.facts WHERE id=?",
            (fid,)).fetchone())
        assert (row["hits"], row["useful_count"], row["wrong_count"]) == (7, 0, 0)
        checks = _checks()
        assert checks.get("facts_useful_count_chk") is True, checks
        assert checks.get("facts_wrong_count_chk") is True, checks
        assert str(con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
        ).fetchone()["value"]) == "8"
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.facts(topic,kind,text,useful_count,"
                "created_at,updated_at) VALUES('m','fact','bad-useful',-1,?,?)",
                (ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.facts(topic,kind,text,wrong_count,"
                "created_at,updated_at) VALUES('m','fact','bad-wrong',-1,?,?)",
                (ts, ts))
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()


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
    text = "zzpgintegration уникальный факт про PostgreSQL бэкенд на 198.51.100.40:65535"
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

    con = anamnesis._conn()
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
    con = anamnesis._conn()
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
    vec = [0.01] * anamnesis.EMBED_DIM
    anamnesis._store_vector(fid, vec, {"text": "zzvectorpg"})
    con = anamnesis._conn()
    try:
        assert con.execute("SELECT count(*) c FROM fact_vec").fetchone()["c"] == 1
        neigh = anamnesis._vec_neighbors(con, vec, "fact", limit=3)
        assert neigh and neigh[0]["id"] == fid
        assert neigh[0]["cos"] > 0.99
    finally:
        con.close()
    stats = anamnesis._vec_stats()
    assert stats == {"facts": 1, "rows": 1, "orphans": 0}


def test_search_trigger_updates_after_direct_update(api):
    fid = api.post("/remember", json={
        "text": "zzoldtok факт до обновления", "topic": "test/trigger",
        "kind": "fact"}).json()["id"]
    con = anamnesis._conn()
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
    con = anamnesis._conn()
    try:
        out = anamnesis._version_publish(con, "/tmp/zzversionpg.py", "sha-1", 1,
                                         "test", chunk_ids=[fid])
        con.commit()
        assert out["id"] > 0 and out["action"] == "published"
        live = anamnesis._version_live(con, "/tmp/zzversionpg.py")
        assert live and live["id"] == out["id"]
        chunks = anamnesis._version_chunks(con, out["id"])
        assert [c["id"] for c in chunks] == [fid]
    finally:
        con.close()


def test_graph_path_backfill_and_conflict_on_postgres(api):
    fid = api.post("/remember", json={
        "text": "Сервер Nova PGPRN1 с адресом 198.51.100.40 использует PostgreSQL",
        "topic": "test/pg/graph", "kind": "fact", "embed": False}).json()["id"]
    stats = api.get("/graph/stats").json()
    assert stats["nodes"] >= 3 and stats["edges"] >= 2, stats
    found = api.get("/graph/search", params={"q": "PGPRN1"}).json()
    assert found["count"] >= 1
    code = next(i for i in found["items"] if i["kind"] == "code")
    assert fid in [f["id"] for f in api.get("/graph/facts", params={"id": code["id"]}).json()["items"]]

    p = api.post("/graph/node", json={"name": "PG Meridian", "kind": "project"}).json()["node"]
    s = api.post("/graph/node", json={"name": "PG Nova", "kind": "service"}).json()["node"]
    t = api.post("/graph/node", json={"name": "PG Vector", "kind": "technology"}).json()["node"]
    for src, dst in (("PG Meridian", "PG Nova"), ("PG Nova", "PG Vector")):
        edge = api.post("/graph/edge", json={"src": src, "dst": dst,
                                             "kind": "depends_on", "confidence": 0.9})
        assert edge.status_code == 200, edge.text
    path = api.get("/graph/path", params={"src": p["id"], "dst": t["id"],
                                            "max_hops": 2}).json()
    assert path["found"] is True and path["distance"] == 2, path
    assert path["node_ids"] == [p["id"], s["id"], t["id"]]

    a = api.post("/remember", json={
        "text": "Конфликт PG A: сервис Nova слушает порт 8080",
        "topic": "test/pg/conflict", "kind": "fact", "embed": False}).json()["id"]
    b = api.post("/remember", json={
        "text": "Конфликт PG B: сервис Nova слушает порт 9090",
        "topic": "test/pg/conflict", "kind": "fact", "embed": False}).json()["id"]
    assert api.post("/link", json={"src_id": a, "dst_id": b, "kind": "contradicts",
                                   "note": "PG conflict"}).status_code == 200
    cards = api.get("/conflicts").json()["items"]
    card = next(c for c in cards if {c["a"]["id"], c["b"]["id"]} == {a, b})
    res = api.post(f"/conflicts/{card['id']}/resolve",
                   json={"action": "keep_b", "note": "PG winner B"}).json()
    assert res["winner_id"] == b and res["loser_id"] == a
    con = anamnesis._conn()
    try:
        lost = con.execute("SELECT invalid_at,superseded_by FROM facts WHERE id=?",
                           (a,)).fetchone()
        assert lost["invalid_at"] and lost["superseded_by"] == b
        # Backfill на PG: удаляем граф и восстанавливаем порциями.
        con.execute("DELETE FROM graph_edge")
        con.execute("DELETE FROM graph_node")
        con.execute("DELETE FROM fact_conflict")
        con.commit()
    finally:
        con.close()
    out = api.post("/graph/backfill", params={"max_batches": 10}).json()
    assert out["ok"] and out["left"] == 0 and out["indexed"] >= 2, out
    assert api.get("/graph/stats").json()["pending_facts"] == 0


def test_llm_update_on_postgres_and_audit(api, monkeypatch):
    old = api.post("/remember", json={
        "text": "Сервис PGLLM Update работает на порту 5100",
        "topic": "test/pg/llm", "kind": "fact", "embed": False}).json()
    new = api.post("/remember", json={
        "text": "Сервис PGLLM Update работает на порту 5200",
        "topic": "test/pg/llm", "kind": "fact", "embed": False}).json()
    assert old["action"] == "inserted" and new["action"] == "inserted"

    class Fake:
        async def chat_json(self, messages, max_tokens=1200):
            return {"operation": "UPDATE", "target_ids": [old["id"]],
                    "keep_ids": [], "confidence": 0.94, "reason": "PG версия порта",
                    "relations": [{"target_id": old["id"], "kind": "related",
                                   "confidence": 0.8, "note": "PG связь"}]}

    monkeypatch.setattr(anamnesis, "LLM_ENABLED", True)
    monkeypatch.setattr(anamnesis, "LLM_AUTO", False)
    monkeypatch.setattr(anamnesis, "_llm_chat", lambda: Fake())
    res = api.post("/llm/consolidate", params={"fact_id": new["id"]}).json()
    assert res["applied"] is True and res["effective_operation"] == "UPDATE", res
    con = anamnesis._conn()
    try:
        lost = con.execute("SELECT invalid_at,superseded_by FROM facts WHERE id=?",
                           (old["id"],)).fetchone()
        kept = con.execute("SELECT invalid_at FROM facts WHERE id=?",
                           (new["id"],)).fetchone()
        job = con.execute("SELECT state,result FROM llm_job WHERE id=?",
                          (res["job_id"],)).fetchone()
        graph = con.execute(
            "SELECT count(*) c FROM graph_edge e JOIN graph_node s ON s.id=e.src_id "
            "JOIN graph_node d ON d.id=e.dst_id WHERE e.kind='supersedes' "
            "AND s.fact_id=? AND d.fact_id=? AND e.invalid_at IS NULL",
            (new["id"], old["id"])).fetchone()["c"]
    finally:
        con.close()
    assert lost["invalid_at"] and lost["superseded_by"] == new["id"]
    assert kept["invalid_at"] is None and graph >= 1
    assert job["state"] == "done" and "PG версия порта" in job["result"]
    jobs = api.get("/llm/jobs").json()["items"]
    assert jobs[0]["id"] == res["job_id"] and jobs[0]["result"]["operation"] == "UPDATE"


def test_code_understanding_and_tenant_schema_on_postgres(api):
    src = (
        "from helpers import load_profile\n\n"
        "class UserService:\n"
        "    def get_user(self, user_id):\n"
        "        return load_profile(user_id)\n"
    )
    helper = "def load_profile(profile_id):\n    return {'id': profile_id}\n"
    r = api.post("/code/index", json={"repo": "pgdemo", "files": [
        {"path": "app.py", "text": src},
        {"path": "helpers.py", "text": helper},
        {"path": ".env", "text": "PG_SECRET_VALUE=1\n"},
    ]})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["indexed"] == 2 and j["skipped"]
    assert j["totals"]["symbols"] >= 3
    d = api.get("/code/definition", params={"repo": "pgdemo", "name": "load_profile"}).json()
    assert d["count"] == 1 and d["items"][0]["path"] == "helpers.py"
    cg = api.get("/code/callgraph", params={
        "repo": "pgdemo", "symbol": "get_user", "direction": "callees"}).json()
    assert any(n["name"] == "load_profile" for n in cg["nodes"])
    refs = api.get("/code/references", params={"repo": "pgdemo", "name": "load_profile"}).json()
    assert refs["count"] >= 1 and refs["items"][0]["from"]["name"] == "get_user"
    ctx = api.get("/code/context", params={"repo": "pgdemo", "q": "getUser"}).json()
    assert "get_user" in ctx["context"]
    # prune на PostgreSQL
    r = api.post("/code/index", json={"repo": "pgdemo", "files": [
        {"path": "app.py", "text": src}], "prune": True})
    assert r.json()["removed"] == 1 and r.json()["unchanged"] == 1

    # отдельная PG-схема тенанта; control-plane токен остаётся в default
    assert api.post("/platform/tenants", json={"slug": "pgtenant"}).status_code == 200
    tok = api.post("/platform/tokens", json={
        "tenant": "pgtenant", "role": "editor", "name": "pg-dev"}).json()["token"]
    h = {"X-Context-Token": tok}
    who = api.get("/platform/whoami", headers=h).json()
    assert who["tenant"] == "pgtenant" and who["is_root"] is False
    rr = api.post("/remember", headers=h, json={
        "text": "pgtenant private fact 771122", "topic": "tenant", "kind": "fact", "embed": False})
    assert rr.status_code == 200, rr.text
    assert api.get("/recall", params={"q": "pgtenant private fact 771122"}).json()["items"] == []
    assert api.get("/recall", headers=h, params={
        "q": "pgtenant private fact 771122"}).json()["items"]
    rr = api.post("/code/index", headers=h, json={
        "repo": "tenant_code", "files": [{
            "path": "tenant.py", "text": "def tenant_fn():\n    return 1\n"}]})
    assert rr.status_code == 200 and rr.json()["indexed"] == 1
    default_repos = [x["name"] for x in api.get("/code/repos").json()["items"]]
    tenant_repos = [x["name"] for x in api.get("/code/repos", headers=h).json()["items"]]
    assert "tenant_code" not in default_repos and "pgdemo" in default_repos
    assert tenant_repos == ["tenant_code"]
    con = anamnesis._control_conn()
    try:
        assert con.execute(
            "SELECT count(*) c FROM facts WHERE text LIKE '%771122%'").fetchone()["c"] == 0
        assert con.execute(
            "SELECT count(*) c FROM tenant_pgtenant.facts WHERE text LIKE '%771122%'"
        ).fetchone()["c"] == 1
        assert con.execute(
            "SELECT count(*) c FROM tenant_pgtenant.code_symbol").fetchone()["c"] >= 1
        assert con.execute(
            "SELECT count(*) c FROM tenant_pgtenant.code_symbol WHERE name='tenant_fn'"
        ).fetchone()["c"] == 1
        assert con.execute(
            "SELECT count(*) c FROM public.code_symbol WHERE name='tenant_fn'"
        ).fetchone()["c"] == 0
    finally:
        con.close()
    # повторный запрос с тем же tenant token видит те же данные
    assert api.get("/stats", headers=h).json()["facts"] == 1


def _parity_recall(api, q):
    """Только FTS-канал: векторы/сущности/редкие/граф не должны влиять."""
    r = api.get("/recall", params={
        "q": q, "limit": 5, "vec_w": 0, "ent_w": 0, "rare_w": 0,
        "graph_w": 0, "temporal_w": 0, "recency_w": 0, "prio_w": 0,
        "chat_w": 0, "layers": "false", "track_hits": "false"})
    assert r.status_code == 200, r.text
    return [x["id"] for x in r.json()["items"]]


def test_pg_search_normalization_matches_unaccent_and_punctuation(api):
    """Запрос и документ нормализуются одной SQL-функцией.

    Пунктуация и диакритика — как у FTS5 unicode61: ``state.json`` ищется
    как фраза state→json, ``café`` эквивалентно ``cafe``, ``Straße`` —
    ``strasse``. При этом ``й`` и ``ё`` не должны расходиться, как это было
    бы при Python NFKD только на одной стороне.
    """
    import pg_store

    text = ("zzpgparity state.json NUT_DEPTH owner/date/link café co-op "
            "v1.2.3 2026-12-25 ёлка Ёлка крайний жёсткий Straße Søren "
            "Łódź e-mail steps.append")
    r = api.post("/remember", json={
        "text": text, "topic": "test/parity", "kind": "fact",
        "embed": False, "ttl_days": 0})
    assert r.status_code == 200, r.text
    fid = r.json()["id"]

    con = anamnesis._conn()
    try:
        row = con.execute(
            "SELECT document::text AS d, doc_len FROM fact_search "
            "WHERE fact_id=?", (fid,)).fetchone()
        assert row is not None
        doc, doc_len = row["d"], row["doc_len"]
        for lex in ("'state'", "'json'", "'nut'", "'depth'", "'owner'",
                    "'date'", "'link'", "'cafe'", "'co'", "'op'",
                    "'strasse'", "'soren'", "'lodz'", "'елка'",
                    "'крайний'", "'жесткий'", "'steps'", "'append'"):
            assert lex in doc, (lex, doc)
        assert "'state.json'" not in doc and "'nut_depth'" not in doc
        assert "'strasse'" in doc and "'straße'" not in doc
        norm = con.execute(
            "SELECT anamnesis_search_normalize(?) AS n",
            (text + " test/parity",)).fetchone()["n"]
        # Два sentinel-токена отделяют text/topic/tags; без них фраза
        # «append → test» пересекала бы границу полей, чего FTS5 не делает.
        # В doc_len (и BM25-длину) они не входят.
        assert doc_len == len(norm.split()) and doc_len > 0
        def _matches(tsq):
            return bool(con.execute(
                "SELECT document @@ to_tsquery('simple', ?) AS m "
                "FROM fact_search WHERE fact_id=?", (tsq, fid)).fetchone()["m"])
        assert _matches("'steps' <-> 'append'")
        assert not _matches("'append' <-> 'test'")
        # Query-side токенизация обязана совпадать с SQL-нормализацией.
        assert pg_store.pg_query_tokens(con, "жёсткий Straße") == [
            "жесткий", "strasse"]
        assert pg_store.pg_query_tokens(con, "state.json") == [
            "state", "json"]
        anamnesis._PG_AVGDL_CACHE.clear()
        assert anamnesis._pg_avgdl(con) == pytest.approx(float(doc_len))
        anamnesis._PG_BM25_INFO.clear()
        parts, idf = anamnesis._pg_bm25_form_info(con, "state.json", 1, prefix=True)
        assert parts == ["state", "json"] and idf >= 0
    finally:
        con.close()

    for q in ("state.json", "NUT_DEPTH", "owner/date/link", "café", "cafe",
              "co-op", "v1.2.3", "2026-12-25", "ёлка", "елка", "крайний",
              "жёсткий", "Straße", "strasse", "Søren", "soren", "Łódź",
              "lodz", "e-mail", "steps.append"):
        assert fid in _parity_recall(api, q), q

    # UPDATE facts должен пересчитать и document, и doc_len тем же триггером.
    con = anamnesis._conn()
    try:
        con.execute("UPDATE facts SET text=? WHERE id=?",
                    ("zzpgparity updated fresh-token", fid))
        con.commit()
        row = con.execute(
            "SELECT document::text AS d, doc_len FROM fact_search "
            "WHERE fact_id=?", (fid,)).fetchone()
        assert "'fresh'" in row["d"] and "'state'" not in row["d"]
        norm = con.execute(
            "SELECT anamnesis_search_normalize(?) AS n",
            ("zzpgparity updated fresh-token test/parity",)).fetchone()["n"]
        assert row["doc_len"] == len(norm.split())
        anamnesis._PG_AVGDL_CACHE.clear()
        assert anamnesis._pg_avgdl(con) == pytest.approx(float(row["doc_len"]))
        anamnesis._PG_BM25_INFO.clear()
        assert fid not in _parity_recall(api, "state.json")
        assert fid in _parity_recall(api, "fresh-token")
    finally:
        con.close()


def test_pg_search_schema_migration_uses_named_functions(api):
    """Схема тенанта: именованные функции, триггеры и пересборка индекса.

    init_pg создаёт функции в схеме тенанта, пересоздаёт триггеры facts_search_*
    на anamnesis_search_sync и по версии meta пересобирает fact_search. Старая
    мета и прежнее содержимое fact_search заменяются актуальными.
    """
    import pg_store

    schema = "legacy_search_mig"
    con = anamnesis._control_conn()
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        ts = "2026-12-29T00:00:00+00:00"
        con.execute(
            f"INSERT INTO {schema}.facts(topic,kind,text,source_path,"
            "created_at,updated_at,archived_at) "
            "VALUES('t','fact','fresh-token text','',?,?,?)",
            (ts, ts, ""))
        fid = con.execute(
            f"SELECT id FROM {schema}.facts").fetchone()["id"]
        con.execute(
            f"UPDATE {schema}.meta SET value='3' WHERE key='pg_search_schema'")
        con.execute(
            f"UPDATE {schema}.fact_search SET "
            "document=to_tsvector('simple','stale'), doc_len=0")

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        funcs = {r["proname"] for r in con.execute(
            "SELECT p.proname FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = ? AND p.proname LIKE 'anamnesis_search_%'",
            (schema,)).fetchall()}
        assert funcs == {"anamnesis_search_normalize",
                         "anamnesis_search_sync"}

        trigs = {r["tgname"]: r["proname"] for r in con.execute(
            "SELECT t.tgname, p.proname FROM pg_trigger t "
            "JOIN pg_proc p ON p.oid = t.tgfoid "
            f"WHERE t.tgrelid = '{schema}.facts'::regclass "
            "AND NOT t.tgisinternal").fetchall()}
        expected = {"facts_search_ai", "facts_search_au", "facts_search_ad"}
        assert expected <= set(trigs)
        assert all(trigs[name] == "anamnesis_search_sync"
                   for name in expected)

        row = con.execute(
            f"SELECT value FROM {schema}.meta "
            "WHERE key='pg_search_schema'").fetchone()
        assert row["value"] == pg_store.PG_SEARCH_SCHEMA_VERSION == "4"
        doc = con.execute(
            f"SELECT document::text AS d, doc_len FROM {schema}.fact_search "
            "WHERE fact_id=?", (fid,)).fetchone()
        assert "'fresh'" in doc["d"] and "'stale'" not in doc["d"]
        assert "'anamnesisfieldboundary'" in doc["d"]
        assert doc["doc_len"] > 0
        # Триггер после пересоздания обновляет документ через новую функцию.
        con.execute(
            f"UPDATE {schema}.facts SET text='updated-token text' WHERE id=?",
            (fid,))
        doc = con.execute(
            f"SELECT document::text AS d FROM {schema}.fact_search "
            "WHERE fact_id=?", (fid,)).fetchone()
        assert "'updated'" in doc["d"] and "'fresh'" not in doc["d"]
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()


def test_pg_migrates_legacy_facts_index_for_archive(api):
    """Старая схема: facts без archived_at и полный ux_facts.

    Повторный init_pg (как при старте на существующей базе) добавляет
    колонку и заменяет полный уникальный индекс на частичный: архивная строка
    перестаёт блокировать новую активную с тем же ключом, а второй активный
    дубль по-прежнему запрещён. Проверяется ветка tenant-схемы — default
    вызывает ту же _pg_migrate_facts_archive().
    """
    schema = "legacy_archive_mig"
    con = anamnesis._control_conn()
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        # Откатываем facts к виду до 0.0.3: без archived_at и с полным ux_facts.
        con.execute(f"DROP INDEX IF EXISTS {schema}.ix_facts_archived")
        con.execute(f"DROP INDEX IF EXISTS {schema}.ux_facts")
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN archived_at")
        con.execute(
            f"CREATE UNIQUE INDEX ux_facts ON {schema}.facts"
            "(topic, kind, md5(text), source_path)")

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        cols = {r["column_name"] for r in con.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=? AND table_name='facts'", (schema,)).fetchall()}
        assert "archived_at" in cols
        idx = con.execute(
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname=? AND indexname='ux_facts'", (schema,)).fetchone()
        assert idx is not None
        indexdef = str(idx["indexdef"]).lower()
        assert "unique" in indexdef and "archived_at" in indexdef and "where" in indexdef
        assert con.execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname=? "
            "AND indexname='ix_facts_archived'", (schema,)).fetchone() is not None

        ts = "2026-12-29T00:00:00+00:00"
        insert = (
            f"INSERT INTO {schema}.facts(topic,kind,text,source_path,"
            "created_at,updated_at,archived_at) "
            "VALUES('t','fact','same text','',?,?,?)"
        )
        # Архивная строка не блокирует новую активную с тем же ключом.
        con.execute(insert, (ts, ts, "2026-12-29T01:00:00+00:00"))
        con.execute(insert, (ts, ts, ""))
        assert con.execute(
            f"SELECT count(*) c FROM {schema}.facts").fetchone()["c"] == 2
        # Второй активный дубль частичный индекс по-прежнему не пускает.
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(insert, (ts, ts, ""))
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()


def test_pg_schema_v1_timestamps_checks_and_foreign_keys(api):
    """Схема PG: timestamptz, версия миграции, CHECK и FK вокруг facts."""
    import pg_store

    con = anamnesis._conn()
    try:
        types = {
            r["column_name"]: r["data_type"]
            for r in con.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'facts'")
        }
        assert types["created_at"] == "timestamp with time zone"
        assert types["updated_at"] == "timestamp with time zone"
        assert types["invalid_at"] == "timestamp with time zone"
        assert types["ent_at"] == "timestamp with time zone"
        # Поля с пустой строкой как частью старого контракта пока TEXT.
        assert types["valid_from"] == "text"
        assert types["archived_at"] == "text"
        # Этап 6: счётчик обращений и дата последнего использования.
        assert types["use_count"] == "integer"
        assert types["last_used_at"] == "text"
        timeline_type = con.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'timeline_event' "
            "AND column_name = 'occurred_at'").fetchone()["data_type"]
        assert timeline_type == "timestamp with time zone"

        version = con.execute(
            "SELECT value FROM meta WHERE key = 'pg_schema_version'").fetchone()
        assert version["value"] == str(pg_store.PG_SCHEMA_VERSION)
        checks = {
            r["conname"]: r["convalidated"]
            for r in con.execute(
                "SELECT c.conname, c.convalidated FROM pg_constraint c "
                "JOIN pg_class r ON r.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE n.nspname = current_schema() AND r.relname = 'facts' "
                "AND c.contype IN ('c', 'f')")
        }
        for name in ("facts_priority_chk", "facts_pinned_chk",
                     "facts_counts_chk", "facts_core_nonempty_chk",
                     "facts_use_count_chk",
                     "facts_superseded_fk"):
            assert checks.get(name) is True, (name, checks)

        now = anamnesis._now()
        for sql, params in (
            ("INSERT INTO facts(topic,kind,text,priority,created_at,updated_at) "
             "VALUES('t','fact','bad-priority',0,?,?)", (now, now)),
            ("INSERT INTO facts(topic,kind,text,pinned,created_at,updated_at) "
             "VALUES('t','fact','bad-pinned',2,?,?)", (now, now)),
            ("INSERT INTO facts(topic,kind,text,hits,created_at,updated_at) "
             "VALUES('t','fact','bad-hits',-1,?,?)", (now, now)),
            ("INSERT INTO facts(topic,kind,text,use_count,created_at,updated_at) "
             "VALUES('t','fact','bad-use-count',-1,?,?)", (now, now)),
            ("INSERT INTO facts(topic,kind,text,created_at,updated_at,superseded_by) "
             "VALUES('t','fact','missing-parent',?,?,999999999)", (now, now)),
        ):
            with pytest.raises(anamnesis.DB_ERRORS):
                con.execute(sql, params)
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute("INSERT INTO fact_keys(fact_id,nkey) VALUES(999999999,'x')")
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                "INSERT INTO facts(topic,kind,text,created_at,updated_at) "
                "VALUES('','fact','empty-topic',?,?)", (now, now))

        cur = con.execute(
            "INSERT INTO facts(topic,kind,text,created_at,updated_at) "
            "VALUES('pg/schema','fact','cascade-parent',?,?) RETURNING id",
            (now, now))
        fid = int(cur.fetchone()["id"])
        con.execute("INSERT INTO fact_keys(fact_id,nkey,kind) VALUES(?,?,?)",
                    (fid, "cascade", "fact"))
        con.execute("DELETE FROM facts WHERE id=?", (fid,))
        con.commit()
        assert con.execute("SELECT count(*) c FROM fact_keys WHERE fact_id=?",
                           (fid,)).fetchone()["c"] == 0
        assert con.execute("SELECT count(*) c FROM fact_search WHERE fact_id=?",
                           (fid,)).fetchone()["c"] == 0
    finally:
        try:
            con.rollback()
        finally:
            con.close()


def test_pg_migrates_legacy_text_timestamps_and_orphans(api):
    """Старая схема: TEXT-даты, пустые строки, сироты и старые индексы."""
    import pg_store

    schema = "legacy_schema_v1"
    con = anamnesis._control_conn()
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        con.execute(f"SET search_path TO {schema}, public")
        con.execute("""
            CREATE TABLE facts(
              id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
              topic TEXT NOT NULL DEFAULT 'general',
              kind TEXT NOT NULL DEFAULT 'fact',
              text TEXT NOT NULL,
              tags TEXT NOT NULL DEFAULT '',
              source TEXT NOT NULL DEFAULT 'manual',
              pinned INTEGER NOT NULL DEFAULT 0,
              priority INTEGER NOT NULL DEFAULT 50,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              hits INTEGER NOT NULL DEFAULT 0,
              valid_from TEXT NOT NULL DEFAULT '',
              invalid_at TEXT,
              superseded_by BIGINT,
              expires_at TEXT,
              review_after TEXT,
              verified_at TEXT NOT NULL DEFAULT '',
              duplicate_count INTEGER NOT NULL DEFAULT 0,
              revision_count INTEGER NOT NULL DEFAULT 0,
              ent_at TEXT,
              source_path TEXT NOT NULL DEFAULT '',
              source_line INTEGER NOT NULL DEFAULT 0,
              episode_id TEXT NOT NULL DEFAULT '',
              source_hash TEXT NOT NULL DEFAULT '',
              archived_at TEXT NOT NULL DEFAULT ''
            )""")
        con.execute("""
            CREATE TABLE fact_keys(
              fact_id BIGINT PRIMARY KEY,
              nkey TEXT NOT NULL,
              kind TEXT NOT NULL DEFAULT ''
            )""")
        con.execute("""
            CREATE TABLE fact_search(
              fact_id BIGINT PRIMARY KEY,
              document tsvector NOT NULL,
              doc_len INTEGER NOT NULL DEFAULT 0
            )""")
        con.execute("""
            CREATE TABLE llm_job(
              id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
              kind TEXT NOT NULL DEFAULT 'consolidate',
              fact_id BIGINT NOT NULL DEFAULT 0,
              state TEXT NOT NULL DEFAULT 'new',
              created_at TEXT NOT NULL,
              started_at TEXT,
              finished_at TEXT,
              next_try_at TEXT
            )""")
        ts = "2026-12-01T10:00:00+00:00"
        con.execute(
            "INSERT INTO facts(topic,kind,text,created_at,updated_at,superseded_by) "
            "VALUES('legacy','fact','legacy-timestamp',?,?,999999)", (ts, ts))
        con.execute("INSERT INTO fact_keys(fact_id,nkey) VALUES(999999,'orphan')")
        con.execute(
            "INSERT INTO fact_search(fact_id,document,doc_len) "
            "VALUES(999999,to_tsvector('simple','orphan'),1)")
        con.execute(
            "INSERT INTO llm_job(kind,fact_id,state,created_at,started_at,"
            "finished_at,next_try_at) VALUES('consolidate',0,'new',?,'','','')",
            (ts,))

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        # Повторный запуск обязан быть идемпотентным.
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        cols = {
            r["column_name"]: r["data_type"]
            for r in con.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema=? AND table_name='facts'", (schema,))
        }
        assert cols["created_at"] == "timestamp with time zone"
        assert cols["invalid_at"] == "timestamp with time zone"
        assert cols["archived_at"] == "text"
        job_types = {
            r["column_name"]: r["data_type"]
            for r in con.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema=? AND table_name='llm_job'", (schema,))
        }
        assert job_types["created_at"] == "timestamp with time zone"
        assert job_types["next_try_at"] == "timestamp with time zone"
        assert con.execute(
            f"SELECT value FROM {schema}.meta "
            "WHERE key='pg_schema_version'").fetchone()["value"] == str(
                pg_store.PG_SCHEMA_VERSION)
        fact = con.execute(
            f"SELECT id, created_at, superseded_by FROM {schema}.facts "
            "WHERE text='legacy-timestamp'").fetchone()
        assert fact["created_at"] == ts
        assert fact["superseded_by"] is None
        assert con.execute(
            f"SELECT count(*) c FROM {schema}.fact_keys").fetchone()["c"] == 0
        assert con.execute(
            f"SELECT count(*) c FROM {schema}.fact_search "
            "WHERE fact_id=999999").fetchone()["c"] == 0
        # Пересборка поиска после создания триггеров вернула документ факта.
        assert con.execute(
            f"SELECT count(*) c FROM {schema}.fact_search").fetchone()["c"] == 1
        job = con.execute(
            f"SELECT created_at, started_at, finished_at, next_try_at "
            f"FROM {schema}.llm_job").fetchone()
        assert job["created_at"] == ts
        assert job["started_at"] is None
        assert job["finished_at"] is None
        assert job["next_try_at"] is None
        checks = {
            r["conname"] for r in con.execute(
                "SELECT c.conname FROM pg_constraint c "
                "JOIN pg_class r ON r.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE n.nspname = ? AND r.relname = 'facts' "
                "AND c.contype IN ('c', 'f')", (schema,))
        }
        assert {"facts_priority_chk", "facts_superseded_fk"} <= checks
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()


def test_pg_hnsw_settings_and_optional_metric(api, monkeypatch):
    """HNSW: дефолт L2 сохранён, ef_search применяется, cosine доступен флагом."""
    import pg_store

    schema = "hnsw_settings_mig"
    con = anamnesis._control_conn()
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        row = con.execute(
            "SELECT pg_get_indexdef(c.oid) AS definition, c.reloptions "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=? AND c.relname='ix_fact_vec_embedding'",
            (schema,)).fetchone()
        assert "vector_l2_ops" in row["definition"]
        assert "m='16'" in row["reloptions"] or "m=16" in row["reloptions"]

        monkeypatch.setenv("ANAMNESIS_PG_VEC_METRIC", "cosine")
        monkeypatch.setenv("ANAMNESIS_PG_HNSW_M", "24")
        monkeypatch.setenv("ANAMNESIS_PG_HNSW_EF_CONSTRUCTION", "96")
        assert pg_store.pg_vector_operator() == "<=>"
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        row = con.execute(
            "SELECT pg_get_indexdef(c.oid) AS definition, c.reloptions "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=? AND c.relname='ix_fact_vec_embedding'",
            (schema,)).fetchone()
        assert "vector_cosine_ops" in row["definition"]
        options = {p.split("=", 1)[0]: p.split("=", 1)[1]
                   for p in (row["reloptions"] or []) if "=" in p}
        assert int(options["m"]) == 24
        assert int(options["ef_construction"]) == 96
    finally:
        monkeypatch.delenv("ANAMNESIS_PG_VEC_METRIC", raising=False)
        monkeypatch.delenv("ANAMNESIS_PG_HNSW_M", raising=False)
        monkeypatch.delenv("ANAMNESIS_PG_HNSW_EF_CONSTRUCTION", raising=False)
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()

    con = anamnesis._conn()
    try:
        monkeypatch.setenv("ANAMNESIS_PG_HNSW_EF_SEARCH", "77")
        pg_store.pg_apply_hnsw_search(con)
        row = con.execute("SHOW hnsw.ef_search").fetchone()
        assert str(row[0]) == "77"
    finally:
        try:
            monkeypatch.delenv("ANAMNESIS_PG_HNSW_EF_SEARCH", raising=False)
            pg_store.pg_apply_hnsw_search(con)
        finally:
            con.close()


def test_pg_schema_v2_occurred_at_migration(api):
    """Схема v2: occurred_at timestamptz nullable, миграция v1→v2 без backfill."""
    import pg_store

    schema = "schema_v2_occurred"
    con = anamnesis._control_conn()
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        col = con.execute(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = ? AND table_name = 'facts' "
            "AND column_name = 'occurred_at'", (schema,)).fetchone()
        assert col["data_type"] == "timestamp with time zone"
        assert col["is_nullable"] == "YES"
        assert con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
        ).fetchone()["value"] == str(pg_store.PG_SCHEMA_VERSION)
        assert str(pg_store.PG_SCHEMA_VERSION) == "8"
        assert con.execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname=? "
            "AND indexname='ix_facts_occurred'", (schema,)).fetchone()

        ts = "2026-03-05T00:00:00+00:00"
        con.execute(
            f"INSERT INTO {schema}.facts(topic,kind,text,created_at,updated_at,"
            "occurred_at) VALUES('m','fact','v2-event-ledger',?,?,?)",
            (ts, ts, "2026-01-02T00:00:00+00:00"))
        # Откатываем схему к v1: колонки нет, версия в meta старая.
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN occurred_at")
        con.execute(
            f"UPDATE {schema}.meta SET value='1' WHERE key='pg_schema_version'")
        con.commit()

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        row = con.execute(
            f"SELECT occurred_at, created_at FROM {schema}.facts "
            "WHERE text='v2-event-ledger'").fetchone()
        assert row["occurred_at"] is None  # миграция не выдумывает дату события
        assert row["created_at"] == ts
        assert con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
        ).fetchone()["value"] == str(pg_store.PG_SCHEMA_VERSION)
        col = con.execute(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = ? AND table_name = 'facts' "
            "AND column_name = 'occurred_at'", (schema,)).fetchone()
        assert col["data_type"] == "timestamp with time zone"
        assert col["is_nullable"] == "YES"
        assert con.execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname=? "
            "AND indexname='ix_facts_occurred'", (schema,)).fetchone()
        # повторный init идемпотентен
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        assert con.execute(
            f"SELECT COUNT(*) c FROM {schema}.facts "
            "WHERE text='v2-event-ledger'").fetchone()["c"] == 1
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()

def test_pg_schema_v3_scopes_fact_meta_indexes_and_migration(api):
    """Схема v3: agent_id, metadata jsonb, fact_meta, индексы и миграция v2→v3."""
    import pg_store

    schema = "schema_v3_scopes"
    con = anamnesis._control_conn()
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        cols = {
            r["column_name"]: (r["data_type"], r["is_nullable"])
            for r in con.execute(
                "SELECT column_name, data_type, is_nullable "
                "FROM information_schema.columns "
                "WHERE table_schema=? AND table_name='facts'", (schema,))
        }
        assert cols["agent_id"] == ("text", "YES")
        assert cols["metadata"] == ("jsonb", "YES")
        assert str(con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
).fetchone()["value"]) == "8" == str(pg_store.PG_SCHEMA_VERSION)

        idx = {r["indexname"] for r in con.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname=?", (schema,))}
        assert {"ix_facts_agent", "ix_facts_episode", "ix_facts_created",
                "ix_fact_meta_lookup"} <= idx
        checks = {
            r["conname"]: r["convalidated"] for r in con.execute(
                "SELECT c.conname, c.convalidated FROM pg_constraint c "
                "JOIN pg_class r ON r.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE n.nspname = ? AND r.relname = 'facts' "
                "AND c.contype = 'c'", (schema,))
        }
        assert checks.get("facts_agent_chk") is True, checks
        assert checks.get("facts_metadata_obj_chk") is True, checks

        ts = "2026-12-01T10:00:00+00:00"
        fid = int(con.execute(
            f"INSERT INTO {schema}.facts(topic,kind,text,created_at,updated_at,"
            "agent_id,metadata) VALUES('s','fact','v3-valid',?,?,'alpha',"
            "?::jsonb) RETURNING id", (ts, ts, '{"env":"prod","n":5}')).fetchone()["id"])
        con.execute(
            f"INSERT INTO {schema}.fact_meta(fact_id,key,value_type,value_text) "
            "VALUES(?,?,?,?)", (fid, "env", "s", "prod"))
        # metadata не-объект и agent_id вне формы отклоняются CHECK.
        for bad in ("[1,2]", '"str"', "5"):
            with pytest.raises(anamnesis.DB_ERRORS):
                con.execute(
                    f"INSERT INTO {schema}.facts(topic,kind,text,created_at,"
                    "updated_at,metadata) VALUES('s','fact','bad-meta',?,?,"
                    "?::jsonb)", (ts, ts, bad))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.facts(topic,kind,text,created_at,"
                "updated_at,agent_id) VALUES('s','fact','bad-agent',?,?,'')",
                (ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.facts(topic,kind,text,created_at,"
                "updated_at,agent_id) VALUES('s','fact','long-agent',?,?,?)",
                (ts, ts, "x" * 65))
        # FK fact_meta → facts ON DELETE CASCADE.
        con.execute(f"DELETE FROM {schema}.facts WHERE id=?", (fid,))
        con.commit()
        assert con.execute(
            f"SELECT count(*) c FROM {schema}.fact_meta WHERE fact_id=?",
            (fid,)).fetchone()["c"] == 0

        # Планы: фильтр metadata идёт по ix_fact_meta_lookup, а не seq scan.
        def _plan(sql: str) -> str:
            rows = con.execute("EXPLAIN " + sql).fetchall()
            return " ".join(str(v) for r in rows for v in dict(r).values())

        con.execute("SET enable_seqscan = off")
        try:
            p_meta = _plan(
                f"SELECT f.id FROM {schema}.facts f WHERE f.id IN ("
                f"SELECT fm.fact_id FROM {schema}.fact_meta fm WHERE "
                "fm.key='env' AND fm.value_type='s' "
                "AND fm.value_text='prod')")
            assert "Seq Scan on fact_meta" not in p_meta, p_meta
            assert ("ix_fact_meta_lookup" in p_meta
                    or "Index Only Scan" in p_meta), p_meta
            p_agent = _plan(
                f"SELECT id FROM {schema}.facts WHERE agent_id='alpha'")
            assert "ix_facts_agent" in p_agent, p_agent
            # episode_id уже покрыт частичным ix_facts_episode из v1; PG
            # использует его для равенства, отдельный дубль не нужен.
            p_ep = _plan(
                f"SELECT id FROM {schema}.facts WHERE episode_id='ep-a'")
            assert "ix_facts_episode" in p_ep, p_ep
            # Сгенерированный фильтр содержит тот же IN-подзапрос по fact_meta.
            flt = anamnesis._parse_fact_filters(
                agent_id="alpha",
                metadata_pairs=[("env", "s", "prod")])
            sql, _params = anamnesis._filter_sql(flt, "")
            assert "id IN (SELECT fm.fact_id FROM fact_meta fm" in sql
            assert "fm.value_type = ?" in sql
        finally:
            con.execute("SET enable_seqscan = on")

        # Симулируем v2: колонок и fact_meta нет, версия в meta — 2.
        con.execute(f"INSERT INTO {schema}.facts(topic,kind,text,created_at,"
                    "updated_at) VALUES('m','fact','v3-legacy',?,?)", (ts, ts))
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN agent_id")
        con.execute(f"ALTER TABLE {schema}.facts DROP COLUMN metadata")
        con.execute(f"DROP TABLE {schema}.fact_meta")
        con.execute(f"UPDATE {schema}.meta SET value='2' "
                    "WHERE key='pg_schema_version'")
        con.commit()

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        row = con.execute(
            f"SELECT agent_id, metadata FROM {schema}.facts "
            "WHERE text='v3-legacy'").fetchone()
        assert row["agent_id"] is None and row["metadata"] is None
        assert con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
).fetchone()["value"] == "8"
        assert con.execute(
            "SELECT count(*) c FROM information_schema.tables "
            "WHERE table_schema=? AND table_name='fact_meta'",
            (schema,)).fetchone()["c"] == 1
        assert con.execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname=? "
            "AND indexname='ix_fact_meta_lookup'", (schema,)).fetchone()
        checks = {
            r["conname"]: r["convalidated"] for r in con.execute(
                "SELECT c.conname, c.convalidated FROM pg_constraint c "
                "JOIN pg_class r ON r.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE n.nspname = ? AND r.relname = 'facts' "
                "AND c.contype = 'c'", (schema,))
        }
        assert checks.get("facts_agent_chk") is True, checks
        assert checks.get("facts_metadata_obj_chk") is True, checks
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()


def test_pg_schema_v4_auth_tables_indexes_and_migration(api):
    """Схема v4: аккаунты/identity/сессии/аудит/OIDC/group-map и source.

    Свежая схема: BIGINT IDENTITY, TIMESTAMPTZ, частичный уникальный индекс
    email и уникальность (provider, subject)/(provider, group, team).
    Миграция v3→v4: платформенные auth-таблицы создаются, у platform_member
    появляется source с default 'manual'; старые членства сохраняются как
    manual. Повторный запуск идемпотентен.
    """
    import pg_store

    schema = "schema_v4_auth"
    con = anamnesis._control_conn()
    auth_tables = (
        "platform_account", "platform_identity", "platform_session",
        "platform_auth_event", "platform_auth_flow", "platform_group_map",
    )
    auth_indexes = {
        "ux_platform_account_email", "ix_platform_account_status",
        "ix_platform_identity_account", "ix_platform_session_account",
        "ix_platform_session_expires", "ix_platform_auth_event_created",
        "ix_platform_auth_event_account", "ix_platform_auth_event_rate",
        "ix_platform_auth_event_kind", "ix_platform_auth_flow_expires",
        "ix_platform_group_map_provider",
    }
    ts = "2026-12-01T10:00:00+00:00"
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        def _columns() -> dict[tuple[str, str], dict]:
            rows = con.execute(
                "SELECT table_name, column_name, data_type, is_nullable, "
                "column_default, is_identity FROM information_schema.columns "
                "WHERE table_schema=?", (schema,)).fetchall()
            return {(r["table_name"], r["column_name"]): dict(r) for r in rows}

        def _ts(value) -> None:
            # PgConnection отдаёт timestamptz наружу ISO-строкой +00:00.
            assert isinstance(value, str), type(value)
            assert value.startswith("2026-12-01T10:00:00") and value.endswith("+00:00"), value

        cols = _columns()
        for table in auth_tables:
            ident = cols[(table, "id")]
            assert ident["data_type"] == "bigint", (table, ident)
            assert ident["is_identity"] == "YES", (table, ident)

        timestamptz = (
            ("platform_account", "created_at", "NO"),
            ("platform_account", "updated_at", "NO"),
            ("platform_account", "last_login_at", "YES"),
            ("platform_identity", "created_at", "NO"),
            ("platform_identity", "last_login_at", "YES"),
            ("platform_session", "created_at", "NO"),
            ("platform_session", "expires_at", "NO"),
            ("platform_session", "last_seen_at", "NO"),
            ("platform_session", "revoked_at", "YES"),
            ("platform_auth_event", "created_at", "NO"),
            ("platform_auth_flow", "created_at", "NO"),
            ("platform_auth_flow", "expires_at", "NO"),
            ("platform_auth_flow", "used_at", "YES"),
            ("platform_group_map", "created_at", "NO"),
            ("platform_group_map", "updated_at", "NO"),
        )
        for table, column, nullable in timestamptz:
            info = cols[(table, column)]
            assert info["data_type"] == "timestamp with time zone", (table, column, info)
            assert info["is_nullable"] == nullable, (table, column, info)
        assert cols[("platform_account", "is_root")]["data_type"] == "integer"
        assert cols[("platform_account", "password_hash")]["data_type"] == "text"
        assert cols[("platform_identity", "email_verified")]["data_type"] == "integer"
        assert cols[("platform_account", "email")]["is_nullable"] == "YES"

        # platform_member.source существует и по умолчанию 'manual'.
        src = cols[("platform_member", "source")]
        assert src["data_type"] == "text" and src["is_nullable"] == "NO"
        assert "manual" in (src["column_default"] or "")

        idx = {r["indexname"] for r in con.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname=?", (schema,))}
        assert auth_indexes <= idx, auth_indexes - idx
        email_idx = con.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname=? "
            "AND indexname='ux_platform_account_email'", (schema,)).fetchone()["indexdef"]
        assert "UNIQUE INDEX" in email_idx and "WHERE (email IS NOT NULL)" in email_idx, email_idx

        # --- значения по умолчанию, типы и ограничения ---
        con.execute(
            f"INSERT INTO {schema}.platform_account(username, email, display_name, "
            "password_hash, is_root, root_source, profile_slug, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            ("alice", "alice@example.com", "Alice", "", 1, "local", "alice", ts, ts))
        con.commit()
        acc = con.execute(
            f"SELECT * FROM {schema}.platform_account WHERE username='alice'").fetchone()
        assert acc["status"] == "active" and acc["is_root"] == 1
        _ts(acc["created_at"])
        assert acc["last_login_at"] is None
        alice_id = acc["id"]

        # дубли username/profile_slug/email отклоняются; NULL email не конфликтует.
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.platform_account(username, email, profile_slug, "
                "created_at, updated_at) VALUES('alice', NULL, 'alice2', ?, ?)", (ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.platform_account(username, email, profile_slug, "
                "created_at, updated_at) VALUES('alice2', 'alice@example.com', 'alice2', ?, ?)",
                (ts, ts))
        for username in ("bob", "carol"):
            con.execute(
                f"INSERT INTO {schema}.platform_account(username, email, profile_slug, "
                "created_at, updated_at) VALUES(?, NULL, ?, ?, ?)",
                (username, username, ts, ts))
        # после того как у обоих NULL, одинаковый email всё равно уникален
        con.execute(f"UPDATE {schema}.platform_account SET email='shared@example.com' "
                    "WHERE username='bob'")
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(f"UPDATE {schema}.platform_account SET email='shared@example.com' "
                        "WHERE username='carol'")
        con.commit()

        con.execute(
            f"INSERT INTO {schema}.platform_identity(account_id, provider, subject, "
            "created_at) VALUES(?, 'authentik', 'sub-1', ?)", (alice_id, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.platform_identity(account_id, provider, subject, "
                "created_at) VALUES(?, 'authentik', 'sub-1', ?)", (alice_id, ts))
        con.commit()
        ident = con.execute(
            f"SELECT * FROM {schema}.platform_identity WHERE subject='sub-1'").fetchone()
        assert ident["email"] == "" and ident["email_verified"] == 0
        _ts(ident["created_at"])

        con.execute(
            f"INSERT INTO {schema}.platform_session(token_hash, account_id, created_at, "
            "expires_at, last_seen_at, csrf_hash) VALUES('h1', ?, ?, ?, ?, 'c1')",
            (alice_id, ts, ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.platform_session(token_hash, account_id, created_at, "
                "expires_at, last_seen_at, csrf_hash) VALUES('h1', ?, ?, ?, ?, 'c2')",
                (alice_id, ts, ts, ts))
        con.commit()
        sess = con.execute(
            f"SELECT * FROM {schema}.platform_session WHERE token_hash='h1'").fetchone()
        _ts(sess["expires_at"])
        assert sess["revoked_at"] is None and sess["user_agent"] == ""
        assert sess["ip_hash"] == ""

        con.execute(
            f"INSERT INTO {schema}.platform_auth_event(created_at, kind) VALUES(?, 'login_fail')",
            (ts,))
        con.commit()
        ev = con.execute(
            f"SELECT * FROM {schema}.platform_auth_event WHERE kind='login_fail'").fetchone()
        assert ev["actor_name"] == "" and ev["detail"] == "" and ev["provider"] == ""
        _ts(ev["created_at"])
        assert ev["subject"] == ""

        con.execute(
            f"INSERT INTO {schema}.platform_auth_flow(state_hash, provider, code_verifier, "
            "redirect_uri, created_at, expires_at) VALUES('sh1', 'authentik', 'v1', "
            "'https://app.example/ui/auth/oidc/callback', ?, ?)", (ts, ts))
        con.commit()
        flow = con.execute(
            f"SELECT * FROM {schema}.platform_auth_flow WHERE state_hash='sh1'").fetchone()
        assert flow["next_path"] == "/ui/" and flow["used_at"] is None
        _ts(flow["expires_at"])

        con.execute(
            f"INSERT INTO {schema}.platform_group_map(provider, group_name, team_slug, "
            "created_at, updated_at) VALUES('authentik', 'admins', 'acme', ?, ?)", (ts, ts))
        con.execute(
            f"INSERT INTO {schema}.platform_group_map(provider, group_name, team_slug, "
            "created_at, updated_at) VALUES('authentik', 'admins', 'beta', ?, ?)", (ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.platform_group_map(provider, group_name, team_slug, "
                "created_at, updated_at) VALUES('authentik', 'admins', 'acme', ?, ?)", (ts, ts))
        con.commit()
        gm = con.execute(
            f"SELECT * FROM {schema}.platform_group_map WHERE team_slug='acme'").fetchone()
        assert gm["role"] == "reader" and gm["grant_root"] == 0 and gm["enabled"] == 1

        # --- миграция v3→v4: source и auth-таблицы ---
        con.execute(
            f"INSERT INTO {schema}.platform_member(team_slug, profile_slug, role, "
            "created_at, updated_at) VALUES('acme', 'alice', 'editor', ?, ?)", (ts, ts))
        con.commit()
        con.execute(
            f"DROP TABLE {schema}.platform_auth_flow, {schema}.platform_auth_event, "
            f"{schema}.platform_session, {schema}.platform_identity, "
            f"{schema}.platform_account, {schema}.platform_group_map CASCADE")
        con.execute(f"ALTER TABLE {schema}.platform_member DROP COLUMN source")
        con.execute(f"UPDATE {schema}.meta SET value='3' WHERE key='pg_schema_version'")
        con.commit()
        assert "source" not in [c for (t, c) in _columns() if t == "platform_member"]
        old_member = con.execute(
            f"SELECT * FROM {schema}.platform_member WHERE team_slug='acme' "
            "AND profile_slug='alice'").fetchone()
        assert old_member["role"] == "editor"

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        assert con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
).fetchone()["value"] == "8" == str(pg_store.PG_SCHEMA_VERSION)
        present = {r["table_name"] for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=?",
            (schema,))}
        assert set(auth_tables) <= present
        cols = _columns()
        src = cols[("platform_member", "source")]
        assert src["data_type"] == "text" and src["is_nullable"] == "NO"
        assert "manual" in (src["column_default"] or "")
        idx = {r["indexname"] for r in con.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname=?", (schema,))}
        assert auth_indexes <= idx, auth_indexes - idx

        # Старое членство сохранилось и стало manual; новые строки получают manual.
        old_member = con.execute(
            f"SELECT * FROM {schema}.platform_member WHERE team_slug='acme' "
            "AND profile_slug='alice'").fetchone()
        assert old_member["role"] == "editor" and old_member["source"] == "manual"
        con.execute(
            f"INSERT INTO {schema}.platform_member(team_slug, profile_slug, role, "
            "created_at, updated_at) VALUES('acme', 'bob', 'reader', ?, ?)", (ts, ts))
        con.commit()
        assert con.execute(
            f"SELECT source FROM {schema}.platform_member WHERE team_slug='acme' "
            "AND profile_slug='bob'").fetchone()["source"] == "manual"
        # После миграции таблицы снова принимают данные (IDENTITY и TIMESTAMPTZ).
        con.execute(
            f"INSERT INTO {schema}.platform_account(username, email, profile_slug, "
            "created_at, updated_at) VALUES('v4user', 'v4@example.com', 'v4user', ?, ?)",
            (ts, ts))
        con.execute(
            f"INSERT INTO {schema}.platform_session(token_hash, account_id, created_at, "
            "expires_at, last_seen_at, csrf_hash) VALUES('h-v4', ?, ?, ?, ?, 'c-v4')",
            (int(con.execute(f"SELECT id, created_at FROM {schema}.platform_account "
                             "WHERE username='v4user'").fetchone()["id"]), ts, ts, ts))
        con.commit()
        assert con.execute(
            f"SELECT count(*) AS c FROM {schema}.platform_session "
            "WHERE token_hash='h-v4'").fetchone()["c"] == 1
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()


def test_pg_schema_v5_work_tables_indexes_and_migration(api):
    """Схема v5: work_* для трекера задач и миграция v4→v5.

    Свежая схема: 7 таблиц, BIGINT IDENTITY/TIMESTAMPTZ/JSONB, частичные
    уникальные индексы, CHECK и FK. Миграция только аддитивная: work_* создаются,
    существующие facts/platform_* и их данные не меняются; повторный запуск
    идемпотентен.
    """
    import pg_store

    schema = "schema_v5_work"
    con = anamnesis._control_conn()
    work_tables = (
        "work_project", "work_task", "work_dependency", "work_session",
        "work_task_session", "work_event", "work_fact_link",
    )
    work_indexes = {
        "ix_work_project_status", "ix_work_task_project",
        "ix_work_task_parent", "ix_work_task_assignee",
        "ix_work_task_claimed", "ix_work_task_claim",
        "ix_work_task_archived", "ix_work_dependency_depends",
        "ix_work_session_agent", "ix_work_session_status",
        "ux_work_task_session_primary", "ix_work_task_session_episode",
        "ix_work_event_task", "ix_work_event_project",
        "ix_work_event_episode", "ix_work_event_kind",
        "ix_work_event_created", "ux_work_fact_link_task",
        "ux_work_fact_link_event", "ix_work_fact_link_fact",
    }
    ts = "2026-12-02T10:00:00+00:00"
    try:
        con.execute("SET search_path TO public")
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)

        def _columns() -> dict[tuple[str, str], dict]:
            rows = con.execute(
                "SELECT table_name, column_name, data_type, is_nullable, "
                "column_default, is_identity FROM information_schema.columns "
                "WHERE table_schema=?", (schema,)).fetchall()
            return {(r["table_name"], r["column_name"]): dict(r) for r in rows}

        cols = _columns()
        present = {r["table_name"] for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=?",
            (schema,))}
        assert set(work_tables) <= present
        assert str(con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
).fetchone()["value"]) == "8" == str(pg_store.PG_SCHEMA_VERSION)

        # BIGINT IDENTITY у суррогатных ключей.
        for table in ("work_project", "work_task", "work_session",
                      "work_event", "work_fact_link"):
            ident = cols[(table, "id")]
            assert ident["data_type"] == "bigint", (table, ident)
            assert ident["is_identity"] == "YES", (table, ident)
        assert cols[("work_task", "project_id")]["data_type"] == "bigint"
        assert cols[("work_task", "parent_id")]["data_type"] == "bigint"
        assert cols[("work_fact_link", "fact_id")]["data_type"] == "bigint"

        timestamptz = (
            ("work_project", "created_at", "NO"),
            ("work_project", "updated_at", "NO"),
            ("work_task", "created_at", "NO"),
            ("work_task", "updated_at", "NO"),
            ("work_task", "claim_expires_at", "YES"),
            ("work_task", "archived_at", "YES"),
            ("work_dependency", "created_at", "NO"),
            ("work_session", "started_at", "NO"),
            ("work_session", "last_seen_at", "NO"),
            ("work_session", "ended_at", "YES"),
            ("work_task_session", "created_at", "NO"),
            ("work_event", "created_at", "NO"),
            ("work_fact_link", "created_at", "NO"),
        )
        for table, column, nullable in timestamptz:
            info = cols[(table, column)]
            assert info["data_type"] == "timestamp with time zone", (table, column, info)
            assert info["is_nullable"] == nullable, (table, column, info)
        assert cols[("work_event", "data")]["data_type"] == "jsonb"
        assert cols[("work_event", "data")]["is_nullable"] == "NO"
        assert "{}" in (cols[("work_event", "data")]["column_default"] or "")
        assert cols[("work_task", "version")]["data_type"] == "integer"
        assert "1" in (cols[("work_task", "version")]["column_default"] or "")
        assert cols[("work_task", "priority")]["data_type"] == "integer"

        idx = {r["indexname"] for r in con.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname=?", (schema,))}
        assert work_indexes <= idx, work_indexes - idx
        for name, where_col in (
                ("ux_work_task_session_primary", "role"),
                ("ux_work_fact_link_task", "task_id"),
                ("ux_work_fact_link_event", "event_id"),
                ("ix_work_task_claim", "claim_expires_at"),
                ("ix_work_task_archived", "archived_at")):
            definition = con.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname=? AND indexname=?",
                (schema, name)).fetchone()["indexdef"]
            assert "WHERE" in definition and where_col in definition, (name, definition)
        primary_idx = con.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname=? "
            "AND indexname='ux_work_task_session_primary'",
            (schema,)).fetchone()["indexdef"]
        assert "UNIQUE INDEX" in primary_idx

        # Ограничения и FK: имена и действия ON DELETE.
        constraints = {
            r["conname"]: (r["contype"], r["confdeltype"])
            for r in con.execute(
                "SELECT c.conname, c.contype, c.confdeltype "
                "FROM pg_constraint c JOIN pg_class r ON r.oid=c.conrelid "
                "JOIN pg_namespace n ON n.oid=r.relnamespace "
                "WHERE n.nspname=? AND r.relname LIKE 'work_%'", (schema,))}
        for name in ("work_task_project_fk", "work_task_parent_fk",
                     "work_dependency_task_fk", "work_dependency_depends_fk",
                     "work_task_session_task_fk", "work_task_session_session_fk",
                     "work_event_project_fk", "work_event_task_fk",
                     "work_fact_link_task_fk", "work_fact_link_event_fk",
                     "work_fact_link_fact_fk"):
            assert name in constraints and constraints[name][0] == "f", (name, constraints)
        assert constraints["work_task_project_fk"][1] == "r"      # RESTRICT
        assert constraints["work_task_parent_fk"][1] == "n"       # SET NULL
        assert constraints["work_dependency_task_fk"][1] == "c"   # CASCADE
        assert constraints["work_event_task_fk"][1] == "n"        # SET NULL
        assert constraints["work_fact_link_fact_fk"][1] == "c"    # CASCADE

        # --- значения по умолчанию, JSONB, CHECK, уникальность и FK ---
        pid = con.execute(
            f"INSERT INTO {schema}.work_project(key, name, created_at, updated_at) "
            "VALUES('alpha', 'Alpha', ?, ?) RETURNING id", (ts, ts)).fetchone()["id"]
        assert isinstance(pid, int)
        proj = con.execute(
            f"SELECT * FROM {schema}.work_project WHERE id=?", (pid,)).fetchone()
        assert proj["status"] == "active" and proj["description"] == ""
        assert isinstance(proj["created_at"], str)
        assert proj["created_at"].startswith("2026-12-02T10:00:00")
        assert proj["created_at"].endswith("+00:00")
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_project(key, name, created_at, updated_at) "
                "VALUES('alpha', 'dup', ?, ?)", (ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_project(key, name, status, created_at, "
                "updated_at) VALUES('bad', 'Bad', 'broken', ?, ?)", (ts, ts))

        tid = con.execute(
            f"INSERT INTO {schema}.work_task(project_id, title, created_at, updated_at) "
            "VALUES(?, 'Задача', ?, ?) RETURNING id", (pid, ts, ts)).fetchone()["id"]
        task = con.execute(
            f"SELECT * FROM {schema}.work_task WHERE id=?", (tid,)).fetchone()
        assert task["status"] == "pending" and task["kind"] == "task"
        assert task["priority"] == 0 and task["version"] == 1
        assert task["progress_current"] == 0 and task["progress_total"] == 0
        assert task["claim_expires_at"] is None and task["archived_at"] is None
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_task(project_id, title, status, "
                "created_at, updated_at) VALUES(?, 'x', 'bad', ?, ?)", (pid, ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_task(project_id, title, priority, "
                "created_at, updated_at) VALUES(?, 'x', 101, ?, ?)", (pid, ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_task(project_id, title, progress_current, "
                "progress_total, created_at, updated_at) VALUES(?, 'x', 5, 2, ?, ?)",
                (pid, ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_task(project_id, title, version, "
                "created_at, updated_at) VALUES(?, 'x', 0, ?, ?)", (pid, ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_task(project_id, title, created_at, "
                "updated_at) VALUES(999999, 'x', ?, ?)", (ts, ts))

        # события: JSONB по умолчанию, CHECK на actor_kind, FK task/project
        ev_id = con.execute(
            f"INSERT INTO {schema}.work_event(project_id, task_id, kind, created_at) "
            "VALUES(?, ?, 'created', ?) RETURNING id", (pid, tid, ts)).fetchone()["id"]
        ev = con.execute(
            f"SELECT * FROM {schema}.work_event WHERE id=?", (ev_id,)).fetchone()
        assert ev["data"] == {} and ev["actor_kind"] == "system"
        assert ev["episode_id"] == "" and ev["body"] == ""
        assert isinstance(ev["created_at"], str)
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_event(kind, actor_kind, created_at) "
                "VALUES('created', 'broken', ?)", (ts,))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_event(project_id, kind, created_at) "
                "VALUES(999999, 'created', ?)", (ts,))
        # факт для FK ссылок
        fid = con.execute(
            f"INSERT INTO {schema}.facts(topic, kind, text, created_at, updated_at) "
            "VALUES('m', 'fact', 'v5-legacy-fact', ?, ?) RETURNING id",
            (ts, ts)).fetchone()["id"]

        # зависимость: PK и CHECK на self/relation; FK CASCADE
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_dependency(task_id, depends_on_id, "
                "created_at) VALUES(?, ?, ?)", (tid, tid, ts))
        tid2 = con.execute(
            f"INSERT INTO {schema}.work_task(project_id, title, created_at, updated_at) "
            "VALUES(?, 'Вторая', ?, ?) RETURNING id", (pid, ts, ts)).fetchone()["id"]
        con.execute(
            f"INSERT INTO {schema}.work_dependency(task_id, depends_on_id, created_at) "
            "VALUES(?, ?, ?)", (tid2, tid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_dependency(task_id, depends_on_id, "
                "created_at) VALUES(?, ?, ?)", (tid2, tid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_dependency(task_id, depends_on_id, "
                "created_at) VALUES(?, ?, ?)", (tid, tid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_dependency(task_id, depends_on_id, "
                "relation, created_at) VALUES(?, ?, 'nope', ?)", (tid2, tid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_dependency(task_id, depends_on_id, "
                "created_at) VALUES(?, 999999, ?)", (tid2, ts))
        con.commit()

        # сессия и связь задача↔сессия: уникальность episode_id и одна primary
        con.execute(
            f"INSERT INTO {schema}.work_session(episode_id, started_at, last_seen_at) "
            "VALUES('s1', ?, ?)", (ts, ts))
        con.execute(
            f"INSERT INTO {schema}.work_session(episode_id, started_at, last_seen_at) "
            "VALUES('s2', ?, ?)", (ts, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_session(episode_id, started_at, "
                "last_seen_at) VALUES('s1', ?, ?)", (ts, ts))
        con.execute(
            f"INSERT INTO {schema}.work_task_session(task_id, episode_id, role, "
            "created_at) VALUES(?, 's1', 'primary', ?)", (tid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_task_session(task_id, episode_id, role, "
                "created_at) VALUES(?, 's2', 'primary', ?)", (tid, ts))
        con.execute(
            f"INSERT INTO {schema}.work_task_session(task_id, episode_id, role, "
            "created_at) VALUES(?, 's2', 'supporting', ?)", (tid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_task_session(task_id, episode_id, role, "
                "created_at) VALUES(?, 's1', 'supporting', ?)", (tid, ts))
        con.commit()

        # связи с фактами: ровно один из task_id/event_id, уникальность, FK
        con.execute(
            f"INSERT INTO {schema}.work_fact_link(task_id, fact_id, created_at) "
            "VALUES(?, ?, ?)", (tid, fid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_fact_link(task_id, fact_id, created_at) "
                "VALUES(?, ?, ?)", (tid, fid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_fact_link(fact_id, created_at) "
                "VALUES(?, ?)", (fid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_fact_link(task_id, event_id, fact_id, "
                "created_at) VALUES(?, ?, ?, ?)", (tid, ev_id, fid, ts))
        with pytest.raises(anamnesis.DB_ERRORS):
            con.execute(
                f"INSERT INTO {schema}.work_fact_link(event_id, fact_id, created_at) "
                "VALUES(?, 999999, ?)", (ev_id, ts))
        con.execute(
            f"INSERT INTO {schema}.work_fact_link(event_id, fact_id, created_at) "
            "VALUES(?, ?, ?)", (ev_id, fid, ts))
        con.commit()
        # ON DELETE CASCADE у задач: зависимости/связи удаляются вместе с задачей
        con.execute(f"DELETE FROM {schema}.work_task WHERE id=?", (tid2,))
        con.commit()
        assert con.execute(
            f"SELECT count(*) AS c FROM {schema}.work_dependency "
            "WHERE task_id=?", (tid2,)).fetchone()["c"] == 0
        con.execute(f"DELETE FROM {schema}.work_task WHERE id=?", (tid,))
        con.commit()
        assert con.execute(
            f"SELECT count(*) AS c FROM {schema}.work_fact_link "
            "WHERE task_id=?", (tid,)).fetchone()["c"] == 0
        assert con.execute(
            f"SELECT count(*) AS c FROM {schema}.work_event "
            "WHERE id=?", (ev_id,)).fetchone()["c"] == 1
        assert con.execute(
            f"SELECT task_id FROM {schema}.work_event WHERE id=?", (ev_id,)
        ).fetchone()["task_id"] is None  # ON DELETE SET NULL

        # --- миграция v4→v5: work_* отсутствуют, версия 4, старые данные целы ---
        con.execute(
            f"INSERT INTO {schema}.platform_account(username, email, profile_slug, "
            "created_at, updated_at) VALUES('v4user', 'v4@example.com', 'v4user', ?, ?)",
            (ts, ts))
        con.execute(
            f"INSERT INTO {schema}.work_project(key, name, created_at, updated_at) "
            "VALUES('keepme', 'Keep', ?, ?)", (ts, ts))
        con.commit()
        con.execute(
            f"DROP TABLE {schema}.work_fact_link, {schema}.work_event, "
            f"{schema}.work_task_session, {schema}.work_dependency, "
            f"{schema}.work_task, {schema}.work_session, "
            f"{schema}.work_project CASCADE")
        con.execute(
            f"UPDATE {schema}.meta SET value='4' WHERE key='pg_schema_version'")
        con.commit()
        before = {r["table_name"] for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=?",
            (schema,))}
        assert not (set(work_tables) & before)
        assert "platform_account" in before and "facts" in before
        assert con.execute(
            f"SELECT count(*) AS c FROM {schema}.platform_account "
            "WHERE username='v4user'").fetchone()["c"] == 1
        assert con.execute(
            f"SELECT count(*) AS c FROM {schema}.facts "
            "WHERE text='v5-legacy-fact'").fetchone()["c"] == 1

        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        anamnesis.init_pg(con, dim=anamnesis.EMBED_DIM, schema=schema)
        assert con.execute(
            f"SELECT value FROM {schema}.meta WHERE key='pg_schema_version'"
).fetchone()["value"] == "8" == str(pg_store.PG_SCHEMA_VERSION)
        after = {r["table_name"] for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=?",
            (schema,))}
        assert set(work_tables) <= after
        assert set(work_tables) <= after  # повторный init идемпотентен
        # платформенные/фактовые данные сохранены
        assert con.execute(
            f"SELECT count(*) AS c FROM {schema}.platform_account "
            "WHERE username='v4user'").fetchone()["c"] == 1
        assert con.execute(
            f"SELECT count(*) AS c FROM {schema}.facts "
            "WHERE text='v5-legacy-fact'").fetchone()["c"] == 1
        idx = {r["indexname"] for r in con.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname=?", (schema,))}
        assert work_indexes <= idx, work_indexes - idx
        # после миграции таблицы снова принимают данные (IDENTITY/TIMESTAMPTZ)
        new_pid = con.execute(
            f"INSERT INTO {schema}.work_project(key, name, created_at, updated_at) "
            "VALUES('after-v5', 'After', ?, ?) RETURNING id", (ts, ts)).fetchone()["id"]
        assert isinstance(new_pid, int)
        new_tid = con.execute(
            f"INSERT INTO {schema}.work_task(project_id, title, created_at, updated_at) "
            "VALUES(?, 'После миграции', ?, ?) RETURNING id",
            (new_pid, ts, ts)).fetchone()["id"]
        con.execute(
            f"INSERT INTO {schema}.work_fact_link(task_id, fact_id, created_at) "
            "VALUES(?, ?, ?)", (new_tid, fid, ts))
        con.commit()
        assert con.execute(
            f"SELECT count(*) AS c FROM {schema}.work_task WHERE id=?",
            (new_tid,)).fetchone()["c"] == 1
    finally:
        try:
            con.execute("SET search_path TO public")
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.commit()
        finally:
            con.close()
