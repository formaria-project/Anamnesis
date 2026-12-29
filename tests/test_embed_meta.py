"""Какая модель делала векторы — записано в базе, а не в голове оператора.

Векторы bge-m3 и любой другой модели несовместимы, но база
раньше не знала, какой моделью они посчитаны: `/health` молчал, `/reindex` мог
смешать старые векторы с новыми, а смена модели в env давала мусорную выдачу без
единого предупреждения.

Тест держит три свойства: модель и размерность видны в `/health`; смена модели
замечается при старте; пока расхождение не снято, инкрементальный `/reindex`
отказывается работать, а `force=true` сбрасывает старые векторы.
"""
import sqlite3
import struct

import anamnesis


def _meta(con):
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta")}


def test_health_reports_embedder(client):
    h = client.get("/health").json()
    assert h["embed_model"] == anamnesis.EMBED_MODEL, h
    assert h["embed_dim"] == anamnesis.EMBED_DIM, h


def test_doctor_reports_process_wide_embedder(client):
    r = client.get("/doctor")
    assert r.status_code == 200, r.text
    body = r.json()
    check = next(c for c in body["checks"] if c["name"] == "embed_scope")
    assert check["critical"] is False, check
    assert check["ok"] is True, check
    assert f"{anamnesis.EMBED_MODEL}/{anamnesis.EMBED_DIM}" in check["detail"], check
    assert "процесс" in check["detail"] and "store" in check["detail"], check


def test_second_store_keeps_own_meta_but_shares_process_embedder(client):
    r = client.post("/platform/profiles", json={"slug": "embedcheck", "name": "Embed check"})
    assert r.status_code == 200, r.text
    store = r.json()["tenant"]
    assert store == "u_embedcheck", r.json()

    rows = {}
    for slug in ("default", store):
        con = anamnesis._conn_for_tenant(slug)
        try:
            rows[slug] = {k: anamnesis._meta_get(con, k)
                          for k in ("embed_model", "embed_dim")}
        finally:
            con.close()
    assert rows["default"] == rows[store], rows
    assert rows[store] == {"embed_model": anamnesis.EMBED_MODEL,
                           "embed_dim": str(anamnesis.EMBED_DIM)}, rows


def test_doctor_shows_store_embedder_without_affecting_healthy(client):
    r = client.post("/platform/profiles", json={"slug": "embedold", "name": "Embed old"})
    assert r.status_code == 200, r.text
    con = anamnesis._conn_for_tenant("u_embedold")
    try:
        con.execute("UPDATE meta SET value='old-model' WHERE key='embed_model'")
        con.commit()
    finally:
        con.close()
    tok = client.post("/platform/tokens", json={
        "profile": "embedold", "role": "admin", "name": "embedold-admin"})
    assert tok.status_code == 200, tok.text
    body = client.get("/doctor", headers={
        "X-Context-Token": tok.json()["token"]}).json()
    check = next(c for c in body["checks"] if c["name"] == "embed_scope")
    assert check["ok"] is False and check["critical"] is False, check
    assert "old-model" in check["detail"], check
    assert body["healthy"] is True, [
        c for c in body["checks"] if c["critical"] and not c["ok"]]


def test_startup_records_embedder_once(client):
    con = anamnesis._conn()
    try:
        anamnesis._sync_embed_meta(con)
        stored = _meta(con)
    finally:
        con.close()
    assert stored.get("embed_model") == anamnesis.EMBED_MODEL, stored
    assert stored.get("embed_dim") == str(anamnesis.EMBED_DIM), stored
    assert anamnesis.EMBED_MISMATCH is False


def test_model_change_is_detected(client, monkeypatch):
    con = anamnesis._conn()
    try:
        con.execute("UPDATE meta SET value='old-model' WHERE key='embed_model'")
        con.commit()
        monkeypatch.setattr(anamnesis, "EMBED_MODEL", "new-model")
        anamnesis._sync_embed_meta(con)
    finally:
        con.close()
    try:
        assert anamnesis.EMBED_MISMATCH is True
        h = client.get("/health").json()
        assert h["embed_mismatch"] is True, h
        assert h["embed_model"] == "new-model"
    finally:
        con = anamnesis._conn()
        try:
            con.execute("UPDATE meta SET value=? WHERE key='embed_model'",
                        (anamnesis.EMBED_MODEL_STORED or "bge-m3",))
            con.commit()
            monkeypatch.setattr(anamnesis, "EMBED_MISMATCH", False)
        finally:
            con.close()


def test_reindex_refuses_while_mismatched(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "EMBED_MISMATCH", True)
    r = client.post("/reindex", params={"force": "false"})
    assert r.status_code == 400, r.text
    assert "эмбеддер" in r.json()["detail"].lower()


def test_force_reindex_clears_vectors(client, monkeypatch):
    con = anamnesis._conn()
    try:
        con.execute("INSERT INTO facts(topic,kind,text,created_at,updated_at,valid_from)"
                    " VALUES('t','fact','текст для вектора','2026-12-10','2026-12-10','2026-12-10')")
        fid = con.execute("SELECT id FROM facts WHERE text='текст для вектора'").fetchone()["id"]
        con.execute("INSERT INTO fact_vec(fact_id, embedding) VALUES(?,?)",
                    (fid, struct.pack(f"{anamnesis.EMBED_DIM}f", *([0.1] * anamnesis.EMBED_DIM))))
        con.commit()
        assert con.execute("SELECT count(*) c FROM fact_vec").fetchone()["c"] == 1
    finally:
        con.close()

    monkeypatch.setattr(anamnesis, "EMBED_MISMATCH", True)
    r = client.post("/reindex", params={"force": "true"})
    assert r.status_code == 200, r.text
    con = anamnesis._conn()
    try:
        left = con.execute("SELECT count(*) c FROM fact_vec").fetchone()["c"]
        stored = _meta(con)
    finally:
        con.close()
    # Эмбеддера в тестах нет, поэтому после сброса векторов не появилось.
    assert left == 0, "force должен сбросить старые векторы"
    assert stored.get("embed_model") == anamnesis.EMBED_MODEL
