"""Контрактные тесты ядра: хранилище, поиск, честный промах, векторы.

Каждый тест — про поведение, которое пользователь замечает: «нашёл / не нашёл»,
«вектор записался / удалился», «повторный reindex не переделывает всё».
"""
import pytest


def test_health_reports_vec_state(client):
    r = client.get("/health").json()
    assert r["ok"] is True
    assert r["sqlite_vec"] is True, r.get("vec_error")
    assert r["vec_error"] == ""
    assert "metrics" in r and "vec_orphans" in r


def test_remember_then_find_by_another_wordform(client, mod, monkeypatch):
    """«сопла» находит «сопло» при `FTS_PREFIX=1`.

    По умолчанию префикс выключен (он переворачивает bm25 и теряет попадания,
    см. docs/research/measurement-traps.md), так что падежи добираются только
    с флагом — тест фиксирует саму механику, а не дефолт.
    """
    monkeypatch.setattr(mod, "FTS_PREFIX", True)
    client.post("/remember", json={"text": "Сопло 0.6 установлено на AD5X", "topic": "print"})
    r = client.get("/recall", params={"q": "сопла"}).json()
    assert r["matched"] is True, r
    assert any("Сопло" in i["text"] for i in r["items"])
    assert r["channels"]["fts"] > 0


def test_miss_is_reported_honestly(client):
    client.post("/remember", json={"text": "Петг сушится при 60 градусах"})
    r = client.get("/recall", params={"q": "ксеноморфизм"}).json()
    assert r["matched"] is False
    assert r["reason"] == "no_channel_hit"
    assert r["items"] == []
    assert r["context"] == ""


def test_empty_query_is_fresh_feed(client):
    client.post("/remember", json={"text": "Свежий факт для ленты"})
    r = client.get("/recall", params={"q": ""}).json()
    assert r["matched"] is True
    assert r["reason"] == "empty_query"
    assert r["items"]


def test_fts_match_builds_prefixes(mod, monkeypatch):
    monkeypatch.setattr(mod, "FTS_PREFIX", True)
    m = mod._fts_match("сопла память")
    assert '"сопл"*' in m
    assert '"памя"*' in m
    assert mod._fts_match("") == ""


def test_forget_removes_vector(client, mod):
    fid = client.post("/remember", json={"text": "Вектор под удаление", "embed": False}).json()["id"]
    mod._store_vector(fid, [0.01] * mod.EMBED_DIM)
    con = mod._conn()
    try:
        assert con.execute("SELECT count(*) FROM fact_vec WHERE fact_id=?", (fid,)).fetchone()[0] == 1
    finally:
        con.close()

    assert client.delete("/forget", params={"id": fid}).json()["deleted"] == 1

    con = mod._conn()
    try:
        left = con.execute("SELECT count(*) FROM fact_vec WHERE fact_id=?", (fid,)).fetchone()[0]
    finally:
        con.close()
    assert left == 0


def test_migrate_purges_orphan_vectors(client, mod):
    mod._store_vector(999_999, [0.01] * mod.EMBED_DIM)
    con = mod._conn()
    try:
        mod._migrate(con)
        left = con.execute("SELECT count(*) FROM fact_vec WHERE fact_id=999999").fetchone()[0]
    finally:
        con.close()
    assert left == 0


def test_reindex_touches_only_missing_vectors(client, mod, monkeypatch):
    ids = [client.post("/remember", json={"text": f"Факт реиндекса {i}", "embed": False}).json()["id"]
           for i in range(2)]
    mod._store_vector(ids[0], [0.01] * mod.EMBED_DIM)

    async def fake_embed(_text):
        return [0.02] * mod.EMBED_DIM

    monkeypatch.setattr(mod, "_embed", fake_embed)
    r = client.post("/reindex", params={"limit": 1000}).json()
    assert r["total"] == 1, r
    assert r["indexed"] == 1


def test_dedupe_endpoint_smoke(client):
    client.post("/remember", json={"text": "Одинаковый текст для дедупа", "embed": False})
    r = client.post("/dedupe", params={"apply": False}).json()
    assert r["ok"] is True and r["dry_run"] is True


@pytest.mark.parametrize("path", ["/health", "/ingest/stats"])
def test_get_endpoints_smoke(client, path):
    assert client.get(path).status_code == 200


def test_pin_and_context(client):
    fid = client.post("/remember", json={"text": "Факт для пина", "embed": False}).json()["id"]
    assert client.post("/pin", params={"id": fid, "pinned": True}).status_code == 200
    r = client.get("/context").json()
    assert isinstance(r, dict)


def test_migrate_finishes_partially_migrated_schema(tmp_path, mod):
    """База с половиной колонок группы доводится до конца, а не падает.

    Проверка «по первой колонке группы» (valid_from есть — ветка пропускается)
    оставляла приложение с 500 «no such column: invalid_at». Соседний случай —
    повторный ALTER, упавший на duplicate column, — тоже не должен случаться.
    """
    import sqlite3

    db = tmp_path / "half.db"
    con = sqlite3.connect(db)
    con.executescript(mod.SCHEMA)
    con.execute("DELETE FROM facts")
    cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    for name in ("invalid_at", "superseded_by", "review_after", "duplicate_count",
                 "revision_count"):
        assert name in cols  # схема их создаёт; убираем, чтобы изобразить старую базу
    con.commit()
    con.close()

    # Старая база: группа окон валидности и группа TTL присутствуют частично.
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE facts DROP COLUMN invalid_at")
    con.execute("ALTER TABLE facts DROP COLUMN superseded_by")
    con.execute("ALTER TABLE facts DROP COLUMN review_after")
    con.commit()
    con.close()

    con = sqlite3.connect(db)
    mod._migrate(con)          # не должно бросить
    mod._migrate(con)          # и повторно тоже: идемпотентность
    cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    con.close()
    for name in ("invalid_at", "superseded_by", "review_after", "duplicate_count",
                 "revision_count"):
        assert name in cols, name

