"""Отсев частых термов в FTS-запросе: шумные слова не должны размывать топ.

Замер, ради которого это сделано (gold-200 на снимке боевой базы): без фильтра
114 попаданий при MRR 0.338, с фильтром df ≤ 10 % — 124 при 0.377. На золотом
наборе человеческих вопросов 40/40 в обоих случаях, то есть фильтр не режет
полезное.

Проверяем не цифры (они ловятся бенчем), а три свойства механики:
  1. на большой базе частый терм уходит из MATCH, редкий остаётся;
  2. если после фильтра не осталось ни одного терма — берётся исходный список
     (иначе MATCH был бы пустым, и «нет результатов» врало бы про содержимое);
  3. на маленькой базе фильтр выключен целиком: там «частый» терм — половина
     корпуса, и выкидывать его значит ломать поиск по этой самой базе.

Фильтр по умолчанию выключен (`CONTEXTD_DF_MAX=0`): на полном пайплайне он
попаданий не добавил, а на техническом наборе отнял 7 из 220 — замер и вывод
в docs/research/pool-and-channels.md. Тесты выставляют DF_MAX руками, чтобы
механика не сгнила, пока флаг спит.
"""
import contextd


def _seed(con, n_filler: int, n_target: int = 1) -> None:
    """n_filler записей со словом «наполнитель», n_target — с уникальным словом."""
    for i in range(n_filler):
        con.execute(
            "INSERT INTO facts(topic,kind,text,created_at,updated_at,valid_from,priority) "
            "VALUES('test','fact',?,'2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00',"
            "'2026-12-01T00:00:00+00:00',60)",
            (f"наполнитель про порт номер {i}",),
        )
    for i in range(n_target):
        con.execute(
            "INSERT INTO facts(topic,kind,text,created_at,updated_at,valid_from,priority) "
            "VALUES('test','fact',?,'2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00',"
            "'2026-12-01T00:00:00+00:00',60)",
            (f"квинтовый порт {i} и Nextcloud WebDAV 8085",),
        )
    con.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
    con.commit()


def _reset(con) -> None:
    con.execute("DELETE FROM facts")
    con.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
    con.commit()
    contextd._DF_CACHE.clear()
    contextd._DF_TOTAL[1] = 0


def test_frequent_term_dropped_rare_kept(client, monkeypatch):
    monkeypatch.setattr(contextd, "DF_MAX", 0.10)
    monkeypatch.setattr(contextd, "FTS_PREFIX", True)  # здесь проверяется df, не форма
    con = contextd._conn()
    try:
        _reset(con)
        _seed(con, 1200)
        expr = contextd._fts_match("порт квинтовый", con)
    finally:
        con.close()
    assert '"квинтовый"*' in expr, "редкий терм обязан остаться"
    assert '"порт"*' not in expr, "терм в 100 % базы — шум, его в MATCH быть не должно"


def test_all_frequent_falls_back_to_raw(client, monkeypatch):
    monkeypatch.setattr(contextd, "DF_MAX", 0.10)
    monkeypatch.setattr(contextd, "FTS_PREFIX", True)
    con = contextd._conn()
    try:
        _reset(con)
        _seed(con, 1200)
        # оба слова есть в каждой записи-наполнителе
        expr = contextd._fts_match("наполнитель порт", con)
    finally:
        con.close()
    assert '"наполнитель"*' in expr and '"порт"*' in expr, (
        "если отбросить нечего оставить, MATCH не должен становиться пустым"
    )


def test_small_base_filter_disabled(client, monkeypatch):
    monkeypatch.setattr(contextd, "DF_MAX", 0.10)
    monkeypatch.setattr(contextd, "FTS_PREFIX", True)
    con = contextd._conn()
    try:
        _reset(con)
        _seed(con, 20)
        expr = contextd._fts_match("наполнитель порт", con)
    finally:
        con.close()
    assert '"наполнитель"*' in expr and '"порт"*' in expr, (
        "на 20 записях «порт» в 100 % базы, но фильтр обязан молчать до 500 записей"
    )


def test_prefix_off_uses_exact_wordforms(client, monkeypatch):
    """По умолчанию MATCH — точные словоформы: без `*` и без усечённой основы.

    Префиксные формы матчат в разы больше строк и переворачивают bm25: на
    gold-200 правильный факт уезжал с 4-го места на 8–29-е. Флаг
    `CONTEXTD_FTS_PREFIX=1` возвращает старое поведение.
    """
    monkeypatch.setattr(contextd, "FTS_PREFIX", False)
    expr = contextd._fts_match("скиле manim-video", None)
    assert expr == '"скиле" OR "manim" OR "video"', expr


def test_prefix_on_keeps_stemming(client, monkeypatch):
    monkeypatch.setattr(contextd, "FTS_PREFIX", True)
    expr = contextd._fts_match("скиле manim-video", None)
    assert '"скиле"*' in expr and '"скил"*' in expr, expr
    assert '"mani"*' in expr, "длинный токен даёт усечённую основу"
