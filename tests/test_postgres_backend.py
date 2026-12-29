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
    "timeline_fact", "timeline_event", "profile_slot",
    "memfs_block", "memfs_revision", "memfs_commit", "memfs_doc",
    "code_edge", "code_symbol", "code_file", "code_repo",
    "platform_token", "platform_tenant",
    "fact_vec", "fact_search", "fact_link", "consolidation_log",
    "maintenance_log", "ingest_queue", "version_chunk", "source_version",
    "llm_job", "fact_conflict", "graph_edge", "graph_node",
    "fact_entity", "fact_hash", "fact_keys", "facts",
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
