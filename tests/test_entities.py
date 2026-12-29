"""Сущности: извлечение, запись, третий канал поиска, бэкфилл, хук.

Ключевая проверка — «PSU450» находит факт «PSU-450»: именно это ломает FTS
(unicode61 делит код по дефису), и именно ради этого заведён канал.
"""
import pytest

QCODE = "/recall?fts_w=0&vec_w=0&limit=5&q="


def _codes(mod, text):
    return {k for t, k in mod._entities(text) if t == "code"}


# --- 1. экстрактор ------------------------------------------------------------
def test_no_bare_numbers(mod):
    """Голые числа и единицы не сущности — иначе канал утонет в «60» и «0.72»."""
    got = mod._entities("порог 0.72, сушка 60 градусов, 24 В, 9212 фактов, 6.5 А")
    assert got == [], got


def test_ip_and_port(mod):
    keys = {(t, k) for t, k in mod._entities("Реранкер на http://198.51.100.50:8080/api")}
    assert ("ip", "198.51.100.50") in keys, keys
    assert ("port", "port:8080") in keys, keys
    assert not any(t == "path" for t, _k in keys), keys


def test_code_forms_collapse(mod):
    """PSU-450, PSU450 и pf_450 — один код: дефис и подчёркивание не значимы."""
    assert _codes(mod, "Сопло 0.6 на PRN1, БП PSU450, эмбеддер bge_m3") == {
        "prn1", "psu450", "bgem3"}


def test_path_kept_verbatim(mod):
    """Путь не склеивается: /remember_bulk и /remember-bulk — разные адреса."""
    keys = {(t, k) for t, k in mod._entities("Ходит в C:\\Users\\alice\\work\\anamnesis")}
    assert ("path", "c:\\users\\alice\\work\\anamnesis") in keys, keys


# --- 2. запись ----------------------------------------------------------------
def test_remember_indexes_entity(client):
    client.post("/remember", json={"text": "Питание PSU-450: 24 В, 6.5 А",
                                   "topic": "infra", "kind": "fact", "embed": False})
    con = client.app.state  # noqa: F841  (совместимость: state не нужен)
    import anamnesis
    con = anamnesis._conn()
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT entity, etype, weight FROM fact_entity ORDER BY entity")]
        pend = con.execute("SELECT count(*) FROM facts WHERE ent_at IS NULL").fetchone()[0]
    finally:
        con.close()
    assert rows == [{"entity": "psu450", "etype": "code", "weight": 1.0}], rows
    assert pend == 0


# --- 3. поиск -----------------------------------------------------------------
def test_recall_by_entity_without_lexical_overlap(client):
    """Запрос «PSU450» находит «PSU-450» при выключенных FTS и векторе."""
    client.post("/remember", json={"text": "Блок питания PSU-450: 24 В, 35 А",
                                   "topic": "infra", "kind": "fact", "embed": False})
    r = client.get(QCODE + "PSU450").json()
    assert r["matched"] is True, r
    assert r["channels"]["entity"] == 1, r["channels"]
    assert "PSU-450" in r["items"][0]["text"]
    assert r["items"][0]["ent"] == 1


def test_entity_weight_zero_disables_channel(client):
    client.post("/remember", json={"text": "Блок питания PSU-450: 24 В",
                                   "topic": "infra", "kind": "fact", "embed": False})
    r = client.get("/recall?q=PSU450&fts_w=0&vec_w=0&ent_w=0").json()
    assert r["channels"]["entity"] == 0
    assert r["items"] == []


def test_two_entities_rank_higher_than_one(client):
    client.post("/remember", json={"text": "Плата GPU-100 в слоте x4, питание 24 В",
                                   "topic": "infra", "kind": "fact", "embed": False})
    client.post("/remember", json={"text": "Блок питания на 24 В для стенда",
                                   "topic": "infra", "kind": "fact", "embed": False})
    r = client.get(QCODE + "GPU-100").json()
    assert r["channels"]["entity"] >= 1
    assert "GPU-100" in r["items"][0]["text"]


def test_expired_fact_hidden_from_entity_channel(client):
    client.post("/remember", json={"text": "Сопло PRN1 0.6 для PETG",
                                   "topic": "print", "kind": "fact", "embed": False})
    import anamnesis
    con = anamnesis._conn()
    try:
        con.execute("UPDATE facts SET expires_at='2000-01-01T00:00:00+00:00'")
        con.commit()
    finally:
        con.close()
    assert client.get(QCODE + "PRN1").json()["channels"]["entity"] == 0
    r = client.get("/recall?q=PRN1&fts_w=0&vec_w=0&include_expired=true").json()
    assert r["channels"]["entity"] == 1


# --- 4. бэкфилл и хук ---------------------------------------------------------
def test_backfill_is_idempotent(client):
    client.post("/remember", json={"text": "Роутер Router1 на 192.0.2.1",
                                   "topic": "infra", "kind": "fact", "embed": False})
    import anamnesis
    con = anamnesis._conn()
    try:
        con.execute("UPDATE facts SET ent_at=NULL")
        con.execute("DELETE FROM fact_entity")
        con.commit()
    finally:
        con.close()
    first = client.post("/entity_backfill?batch=50").json()
    assert first["left"] == 0 and first["indexed"] >= 2, first
    second = client.post("/entity_backfill?batch=50").json()
    assert second["indexed"] == 0 and second["left"] == 0, second


def test_hook_passes_entity_hit_below_min_score(client):
    """Сущностный хит обходит min_score: иначе код-запрос в хук не доедет."""
    client.post("/remember", json={"text": "Блок питания PSU-450: 24 В, 35 А",
                                   "topic": "infra", "kind": "fact", "embed": False})
    r = client.post("/recall_hook", json={"q": "чем запитать PSU450",
                                          "min_score": 0.015}).json()
    # Хук отдаёт готовый текст, а не items: «пищит» он сам.
    assert r.get("n") == 1, r
    assert "PSU-450" in r["context"], r
