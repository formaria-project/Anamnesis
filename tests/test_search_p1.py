"""P1 поиска: обратная связь, min_score, причины вектора и морфология запроса."""
import sqlite3

import pytest

import anamnesis


def _remember(client, text, topic="p1/search", kind="fact", **extra):
    body = {"text": text, "topic": topic, "kind": kind, "embed": False}
    body.update(extra)
    r = client.post("/remember", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _recall(client, **params):
    r = client.get("/recall", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _base(**extra):
    """Только лексический канал: без вектора, сущностей, графа и слоёв."""
    params = {"fts_w": 1, "vec_w": 0, "ent_w": 0, "rare_w": 0, "graph_w": 0,
              "layers": "false", "dedup": "false", "limit": 10,
              "track_hits": "false"}
    params.update(extra)
    return params


# --- явная полезность ---------------------------------------------------------

def test_feedback_counts_and_multiplier(client, mod):
    fid = _remember(client, "Оценка полезности факта про резервное копирование")["id"]
    r = client.post("/feedback", json={"id": fid, "verdict": "useful"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "id": fid, "verdict": "useful",
                        "useful_count": 1, "wrong_count": 0,
                        "feedback_multiplier": 1.25}
    body = client.post("/feedback", json={"id": fid, "verdict": "wrong"}).json()
    assert body["useful_count"] == 1 and body["wrong_count"] == 1
    assert body["feedback_multiplier"] == 1.0
    for _ in range(3):
        client.post("/feedback", json={"id": fid, "verdict": "wrong"})
    body = client.post("/feedback", json={"id": fid, "verdict": "useful"}).json()
    # useful=2, wrong=4: quality=-2/7, multiplier=1+0.5*(-2/7)=0.8571…
    assert body["useful_count"] == 2 and body["wrong_count"] == 4
    assert body["feedback_multiplier"] == pytest.approx(0.8571, abs=1e-4)

    con = mod._conn()
    try:
        row = con.execute(
            "SELECT hits, use_count, last_used_at, useful_count, wrong_count "
            "FROM facts WHERE id=?", (fid,)).fetchone()
        assert (row["hits"], row["use_count"], row["last_used_at"]) == (0, 0, "")
        assert (row["useful_count"], row["wrong_count"]) == (2, 4)
    finally:
        con.close()
    mem = client.get("/memories", params={"limit": 10}).json()
    item = next(it for it in mem["items"] if it["id"] == fid)
    assert (item["useful_count"], item["wrong_count"]) == (2, 4)


def test_feedback_validation_and_unknown_fact(client):
    fid = _remember(client, "Факт для проверки валидации оценки")["id"]
    for body in ({"id": fid, "verdict": "maybe"}, {"id": 0, "verdict": "useful"},
                 {"id": fid}, {"verdict": "useful"}, {"id": "abc", "verdict": "useful"}):
        assert client.post("/feedback", json=body).status_code == 422, body
    assert client.post(
        "/feedback", json={"id": 999999, "verdict": "useful"}).status_code == 404


def test_feedback_changes_order_at_equal_relevance(client):
    a = _remember(client, "Стенд альфа: прошивка и калибровка")["id"]
    b = _remember(client, "Стенд бета: прошивка и калибровка")["id"]
    base = _recall(client, q="стенд", **_base())
    assert set(i["id"] for i in base["items"][:2]) == {a, b}
    assert client.post("/feedback", json={"id": a, "verdict": "wrong"}).status_code == 200
    assert client.post("/feedback", json={"id": b, "verdict": "useful"}).status_code == 200
    after = _recall(client, q="стенд", **_base())
    assert [i["id"] for i in after["items"]][:2] == [b, a]
    by_id = {i["id"]: i for i in after["items"]}
    assert by_id[b]["feedback_multiplier"] == 1.25
    assert by_id[a]["feedback_multiplier"] == 0.75
    assert by_id[b]["useful_count"] == 1 and by_id[a]["wrong_count"] == 1
    assert after["feedback"] == {"weight": anamnesis.FEEDBACK_WEIGHT,
                                 "min_multiplier": anamnesis.FEEDBACK_MIN_MULTIPLIER,
                                 "max_multiplier": anamnesis.FEEDBACK_MAX_MULTIPLIER}


def test_feedback_multiplier_is_bounded(mod):
    assert mod._feedback_multiplier({}) == 1.0
    assert mod._feedback_multiplier({"useful_count": 100}) <= mod.FEEDBACK_MAX_MULTIPLIER
    assert mod._feedback_multiplier({"wrong_count": 100}) >= mod.FEEDBACK_MIN_MULTIPLIER
    # quality = 100/101 → 1 + 0.5*100/101 ≈ 1.495; к 1.5 только стремится.
    assert mod._feedback_multiplier({"useful_count": 100}) == pytest.approx(
        1 + 0.5 * 100 / 101)
    assert mod._feedback_multiplier({"wrong_count": 100}) == pytest.approx(
        1 - 0.5 * 100 / 101)


def test_merge_duplicate_pair_sums_feedback(client, mod):
    con = mod._conn()
    now = mod._now()
    try:
        ids = []
        for i, (useful, wrong) in enumerate(((1, 2), (3, 0))):
            row = con.execute(
                "INSERT INTO facts(topic,kind,text,source,useful_count,wrong_count,"
                "source_path,created_at,updated_at,valid_from) "
                "VALUES('test/feedback-merge','fact',?,'manual',?,?,?,?,?,?) RETURNING id",
                ("дубль для слияния оценок полезности", useful, wrong,
                 f"fb-{i}.md", now, now, now)).fetchone()
            ids.append(int(row["id"]))
        con.commit()
        assert mod._merge_duplicate_pair(con, ids[0], ids[1], now) is True
        con.commit()
        row = con.execute(
            "SELECT useful_count, wrong_count FROM facts WHERE id=?",
            (ids[0],)).fetchone()
        assert (int(row["useful_count"]), int(row["wrong_count"])) == (4, 2)
    finally:
        con.close()


@pytest.mark.skipif(anamnesis.BACKEND != "sqlite",
                    reason="SQLite schema migration only")
def test_sqlite_migrate_adds_feedback_columns_without_backfill(client, mod):
    fid = _remember(client, "Старая запись до появления колонок оценок.")["id"]
    con = mod._conn()
    try:
        con.execute("UPDATE facts SET hits=7 WHERE id=?", (fid,))
        con.execute("ALTER TABLE facts DROP COLUMN useful_count")
        con.execute("ALTER TABLE facts DROP COLUMN wrong_count")
        con.commit()
        cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
        assert "useful_count" not in cols and "wrong_count" not in cols

        mod._migrate(con)
        mod._migrate(con)  # идемпотентность
        cols = {r[1]: r for r in con.execute("PRAGMA table_info(facts)")}
        for name in ("useful_count", "wrong_count"):
            assert cols[name][2].upper() == "INTEGER"
            assert cols[name][3] == 1 and cols[name][4] == "0"
        row = dict(con.execute(
            "SELECT hits, useful_count, wrong_count FROM facts WHERE id=?",
            (fid,)).fetchone())
        assert (row["hits"], row["useful_count"], row["wrong_count"]) == (7, 0, 0)
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE facts SET useful_count=-1 WHERE id=?", (fid,))
    finally:
        con.close()


# --- min_score ----------------------------------------------------------------

def test_min_score_filters_by_score_no_decay_and_reports_dropped(client):
    a = _remember(client, "Стенд север: прошивка и калибровка модуля")["id"]
    b = _remember(client, "Стенд юг")["id"]
    _remember(client, "Совещание по релизу перенесено на четверг")
    first = _recall(client, q="стенд прошивка", **_base())
    scores = {i["id"]: i["score_no_decay"] for i in first["items"]}
    assert {a, b} <= set(scores)
    assert first["min_score"] is None
    assert first["dropped"]["cands"] == len(first["items"])
    best, worst = max(scores.values()), min(scores.values())
    assert best > worst
    threshold = (best + worst) / 2
    kept = [fid for fid, score in scores.items() if score >= threshold]
    assert len(kept) == 1
    second = _recall(client, q="стенд прошивка", **_base(min_score=threshold))
    assert second["min_score"] == pytest.approx(threshold)
    assert [i["id"] for i in second["items"]] == kept
    assert second["dropped"]["score"] == len(first["items"]) - len(kept)
    assert second["dropped"]["cands"] == first["dropped"]["cands"]
    # Нулевой порог ничего не отсекает, единичный — отсекает всё лексическое.
    zero = _recall(client, q="стенд прошивка", **_base(min_score=0))
    assert [i["id"] for i in zero["items"]] == [i["id"] for i in first["items"]]
    assert zero["dropped"]["score"] == 0
    one = _recall(client, q="стенд прошивка", **_base(min_score=1.0))
    assert one["items"] == []
    assert one["dropped"]["score"] == first["dropped"]["cands"]


def test_min_score_never_drops_entity_hits(client):
    fid = _remember(client, "Блок питания PSU-450: 24 В, 35 А")["id"]
    r = _recall(client, q="PSU450", fts_w=0, vec_w=0, rare_w=0, graph_w=0,
                ent_w=1, min_score=1.0, layers="false", dedup="false",
                limit=5, track_hits="false")
    assert [i["id"] for i in r["items"]] == [fid]
    assert r["items"][0]["ent"] == 1
    assert r["dropped"]["score"] == 0


def test_min_score_validation(client):
    for value in ("-0.01", "1.01", "abc"):
        r = client.get("/recall", params={"q": "x", "min_score": value})
        assert r.status_code == 422, (value, r.text)


# --- причины недоступности вектора --------------------------------------------

def test_vector_reason_empty_and_disabled(client):
    r = _recall(client, q="", vec_w=0.5)
    assert r["vector_reason"] == "empty_query" and r["vector_used"] is False
    _remember(client, "Стенд для проверки векторного канала")
    r = _recall(client, q="стенд", vec_w=0)
    assert r["vector_reason"] == "vec_w_zero" and r["vector_used"] is False
    assert r["vector_error"] == ""


def test_vector_reason_embed_not_configured(client, monkeypatch):
    _remember(client, "Стенд для проверки отсутствия эмбеддера")

    async def none(_q):
        return None

    monkeypatch.setattr(anamnesis, "EMBED_URL", "")
    monkeypatch.setattr(anamnesis, "_embed", none)
    r = _recall(client, q="стенд", vec_w=0.5)
    assert r["vector_reason"] == "embed_not_configured"
    assert r["vector_error"] == "" and r["vector_used"] is False


def test_vector_reason_embed_failed(client, monkeypatch):
    _remember(client, "Стенд для проверки сбоя эмбеддера")

    async def none(_q):
        return None

    monkeypatch.setattr(anamnesis, "EMBED_URL", "http://embed.invalid/v1")
    monkeypatch.setattr(anamnesis, "_embed", none)
    r = _recall(client, q="стенд", vec_w=0.5)
    assert r["vector_reason"] == "embed_failed"
    assert r["vector_error"] == "" and r["vector_used"] is False


def test_vector_reason_index_unavailable_masks_error(client, monkeypatch):
    _remember(client, "Стенд для проверки недоступного векторного индекса")

    async def zeros(_q):
        return [0.0] * anamnesis.EMBED_DIM

    monkeypatch.setattr(anamnesis, "EMBED_URL", "http://embed.invalid/v1")
    monkeypatch.setattr(anamnesis, "_embed", zeros)
    monkeypatch.setattr(anamnesis, "_vec_ready", False)
    monkeypatch.setattr(anamnesis, "_vec_error",
                        "sqlite_vec: api_key=supersecretvalue")
    r = _recall(client, q="стенд", vec_w=0.5)
    assert r["vector_reason"] == "index_unavailable"
    assert r["vector_used"] is False
    assert "supersecretvalue" not in r["vector_error"]
    assert "REDACTED" in r["vector_error"]
    assert len(r["vector_error"]) <= 300


class _BoomVecConn:
    """Прокси соединения: падает только на SQL векторного индекса."""

    def __init__(self, real):
        self._real = real

    def execute(self, sql, *args, **kwargs):
        if "fact_vec" in sql:
            raise RuntimeError(
                "vector search failed api_key=supersecretvalue " + "x" * 400)
        return self._real.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_vector_reason_search_failed_masks_error(client, monkeypatch):
    _remember(client, "Стенд для проверки сбоя векторного поиска")

    async def zeros(_q):
        return [0.0] * anamnesis.EMBED_DIM

    monkeypatch.setattr(anamnesis, "EMBED_URL", "http://embed.invalid/v1")
    monkeypatch.setattr(anamnesis, "_embed", zeros)
    monkeypatch.setattr(anamnesis, "_vec_ready", True)
    real_conn = anamnesis._conn

    def boom_conn(*args, **kwargs):
        return _BoomVecConn(real_conn(*args, **kwargs))

    monkeypatch.setattr(anamnesis, "_conn", boom_conn)
    r = _recall(client, q="стенд", vec_w=0.5)
    assert r["vector_reason"] == "search_failed"
    assert r["vector_used"] is False
    assert "RuntimeError" in r["vector_error"]
    assert "supersecretvalue" not in r["vector_error"]
    assert "REDACTED" in r["vector_error"]
    assert len(r["vector_error"]) <= 300


def test_vector_reason_ok_when_index_queried(client, monkeypatch):
    _remember(client, "Стенд для проверки успешного векторного поиска")

    async def zeros(_q):
        return [0.0] * anamnesis.EMBED_DIM

    monkeypatch.setattr(anamnesis, "EMBED_URL", "http://embed.invalid/v1")
    monkeypatch.setattr(anamnesis, "_embed", zeros)
    monkeypatch.setattr(anamnesis, "_vec_ready", True)
    r = _recall(client, q="стенд", vec_w=0.5)
    assert r["vector_reason"] == "ok"
    assert r["vector_used"] is True
    assert r["vector_error"] == ""


# --- морфология запроса -------------------------------------------------------

def test_search_forms_stem_russian_and_english(mod):
    assert mod._query_forms("токенами") == (["токенами", "токен"], "токен")
    assert mod._query_forms("токены") == (["токены", "токен"], "токен")
    assert mod._query_forms("документами")[1] == "документ"
    assert mod._query_forms("настройками")[1] == "настройк"
    assert mod._query_forms("соплами")[1] == "сопл"
    assert mod._query_forms("портами")[1] == "порт"
    assert mod._query_forms("deployments")[1] == "deploy"
    assert mod._query_forms("configuration")[1] == "configur"
    # Коды и составные токены не режутся стеммером.
    assert mod._query_forms("PRN1")[0] == ["prn1"]
    assert mod._query_forms("state.json") == (["state.json", "state.js"],
                                              "state.json")


def test_prefix_off_keeps_exact_wordforms_without_stemming(mod, monkeypatch):
    monkeypatch.setattr(mod, "FTS_PREFIX", False)
    # Синтаксис MATCH у SQLite и PostgreSQL разный; общий контракт — форма
    # запроса остаётся точной словоформой без `*`.
    assert mod._query_forms("токенами") == (["токенами"], "токенами")
    if mod.BACKEND == "sqlite":
        assert mod._fts_match("токенами", None) == '"токенами"'


def test_morphology_matches_inflected_queries(client):
    """Один и тот же запрос находит документ в любой изученной форме.

    Индекс хранит словоформы как есть; морфология живёт в запросе (основа +
    префикс), поэтому тест не зависит от бэкенда: SQLite unicode61 и
    PostgreSQL simple обязаны вести себя одинаково.
    """
    facts = {
        "token": _remember(client, "Токен доступа к API обновляется каждый месяц.")["id"],
        "document": _remember(client, "Документ регламента хранится в корпоративной вики.")["id"],
        "nozzle": _remember(client, "Сопло диаметром 0,4 мм печатает мелкие детали на PRN1.")["id"],
        "port": _remember(client, "Порт WebDAV открыт только во внутренней сети.")["id"],
        "deploy": _remember(client, "Deploy to production happens after the release checklist.")["id"],
        "configure": _remember(client, "Configured services pass the configuration check.")["id"],
    }
    cases = [
        ("token", ["токен", "токены", "токенами", "токену"]),
        ("document", ["документы", "документами", "документов"]),
        ("nozzle", ["соплами", "сопло", "сопла"]),
        ("port", ["портами", "порты", "порта"]),
        ("deploy", ["deployments", "deployed", "deploying"]),
        ("configure", ["configuration", "configurations", "configured"]),
    ]
    for key, queries in cases:
        want = facts[key]
        for query in queries:
            res = _recall(client, q=query, **_base(limit=5))
            got = [int(i["id"]) for i in res["items"]]
            assert want in got, (key, query, got, res["channels"])
            assert got[0] == want, (key, query, got, "ожидался первый ранг")
