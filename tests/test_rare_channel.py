"""Канал редких термов: термин из единиц записей обязан идти первым.

Зачем канал. bm25 в OR-запросе суммирует вклад всех термов, поэтому «что»
(df 15 205) весит не меньше уникального идентификатора, и на коротких чанках
выигрывает запись с бóльшим числом служебных слов. Замер на honesty-наборе
(вопрос называет термин из иглы): база 146/200, MRR 0.40; при весе канала 1.0 —
176/200, MRR 0.76. Подробности — docs/research/rare-channel.md.

Что проверяем:
  1. FTS5 режет `validate_model_spec` на три токена, и частота считается у
     ФРАЗЫ (6 записей), а не у слова (`model` — 5 305): иначе канал не включится;
  2. частый терм и служебные обороты («напомни») в канал не попадают;
  3. порог редкости работает: фраза из 6 записей проходит при df≤10 и не
     проходит при df≤3;
  4. кеш фраз живёт по тому же TTL и не путает базы;
  5. канал действительно двигает иглу в выдаче, а `rare_w=0` его выключает.
"""
import contextd

_Q = ("INSERT INTO facts(topic,kind,text,created_at,updated_at,valid_from,priority) "
      "VALUES('test','fact',?,'2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00',"
      "'2026-12-01T00:00:00+00:00',60)")


def _reset(con) -> None:
    con.execute("DELETE FROM facts")
    con.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
    con.commit()
    contextd._DF_CACHE.clear()
    contextd._DF_TOTAL.clear()
    contextd._PHRASE_DF.clear()


def _rebuild(con) -> None:
    con.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
    con.commit()
    contextd._PHRASE_DF.clear()


def test_phrase_df_measures_whole_term_not_words(client):
    """`validate_model_spec` редок целиком, хотя каждое слово обычное."""
    con = contextd._conn()
    try:
        _reset(con)
        for i in range(300):
            con.execute(_Q, (f"model spec валидация номер {i}",))
        for i in range(6):
            con.execute(_Q, (f"validate_model_spec ловит ошибку {i}",))
        _rebuild(con)

        assert contextd._phrase_df(con, "validate model spec") == 6
        assert contextd._term_df(con, "model") == 306

        rare = contextd._rare_terms("что сказано про validate_model_spec", con, 10)
        assert "validate model spec" in rare, rare
    finally:
        con.close()


def test_frequent_term_and_service_words_not_rare(client):
    con = contextd._conn()
    try:
        _reset(con)
        for i in range(300):
            con.execute(_Q, (f"порт наполнитель запись {i}",))
        _rebuild(con)
        rare = contextd._rare_terms("напомни что сказано про порт", con, 10)
        assert rare == [], f"служебное слово и частый терм попали в канал: {rare}"
    finally:
        con.close()


def test_threshold_filters_by_count(client):
    con = contextd._conn()
    try:
        _reset(con)
        for i in range(6):
            con.execute(_Q, (f"sketch.arc.three_poi вызов {i}",))
        _rebuild(con)
        assert "sketch arc three poi" in contextd._rare_terms("sketch.arc.three_poi", con, 10)
        assert contextd._rare_terms("sketch.arc.three_poi", con, 3) == [], (
            "шесть записей выше порога 3 — канал должен молчать"
        )
    finally:
        con.close()


def test_phrase_cache_isolated_between_databases(client, tmp_path):
    """Частота фразы из базы A не должна применяться к базе B."""
    import sqlite3
    a = contextd._conn()
    b = sqlite3.connect(str(tmp_path / "other.db"))
    try:
        b.executescript(contextd.SCHEMA)
        _reset(a)
        for i in range(4):
            a.execute(_Q, (f"custom_key_alpha строка {i}",))
        _rebuild(a)
        contextd._PHRASE_DF.clear()
        assert contextd._phrase_df(a, "custom key alpha") == 4
        assert contextd._phrase_df(b, "custom key alpha") == 0
    finally:
        a.close()
        b.close()


def test_channel_lifts_needle_and_switch_off(client):
    """Игла с редким фразовым термином — первая; при `rare_w=0` канал молчит."""
    con = contextd._conn()
    try:
        for i in range(300):
            con.execute(_Q, (f"что сказано про порт и наполнитель, раздел {i}",))
        con.execute(_Q, ("normalise_steps перед сборкой детали: сначала чистить кромку",))
        _rebuild(con)
        target = con.execute(
            "SELECT id FROM facts WHERE text LIKE 'normalise_steps%'").fetchone()[0]
    finally:
        con.close()

    body = client.get("/recall", params={
        "q": "что сказано про normalise_steps", "limit": 5, "budget": 800,
        "fts_w": 1, "vec_w": 0, "ent_w": 0, "rare_w": 1.0, "rare_df": 10,
    }).json()
    assert body["items"][0]["id"] == target, [i["id"] for i in body["items"]]
    assert body["channels"]["rare"] > 0

    off = client.get("/recall", params={
        "q": "что сказано про normalise_steps", "limit": 5, "budget": 800,
        "fts_w": 1, "vec_w": 0, "ent_w": 0, "rare_w": 0,
    }).json()
    assert off["channels"]["rare"] == 0
