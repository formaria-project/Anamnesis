"""Отсев частых термов в FTS-запросе: шумные слова не должны размывать топ.

Сырая проба на bm25 обещала много (114 → 124 на gold-200), в полном пайплайне
это не воспроизвелось: 127 → 125 попаданий на лексическом канале, 106 → 99 на
дефолтных весах, 32 → 32 и 38 → 38 на человеческом наборе. Зато MRR 0.293 →
0.317 и медиана 2308 → 1102 мс. Замер и вывод — docs/research/pool-and-channels.md.

Проверяем не цифры (они ловятся бенчем), а свойства механики:
  1. на большой базе частый терм уходит из MATCH, редкий остаётся;
  2. если после фильтра не осталось ни одного терма — берётся исходный список
     (иначе MATCH был бы пустым, и «нет результатов» врало бы про содержимое);
  3. на маленькой базе фильтр выключен целиком: там «частый» терм — половина
     корпуса, и выкидывать его значит ломать поиск по этой самой базе;
  4. кеш df не переезжает между базами в одном процессе;
  5. точка по краям токена не делает терм «редким»;
  6. основа оценивается по своей частоте, а не по частоте слова.

Фильтр по умолчанию выключен (`CONTEXTD_DF_MAX=0`). Тесты выставляют DF_MAX
руками, чтобы механика не сгнила, пока флаг спит.
"""
import sqlite3
import contextd

_Q = ('INSERT INTO facts(topic,kind,text,created_at,updated_at,valid_from,priority) '
      "VALUES('test','fact',?,'2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00',"
      "'2026-12-01T00:00:00+00:00',60)")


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
    contextd._DF_TOTAL.clear()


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


def test_df_cache_isolated_between_databases(client, tmp_path, monkeypatch):
    """Кеш частот не должен переезжать из одной базы в другую.

    В одном процессе живут два приложения (тесты, bench, прод + снимок). Если
    ключ кеша — только терм, слово, частое в базе A, выбрасывается в базе B по
    чужому порогу, и наоборот: редкое в A протаскивает шум в B.
    """
    monkeypatch.setattr(contextd, 'FTS_PREFIX', True)
    a = contextd._conn()
    b = sqlite3.connect(str(tmp_path / 'other.db'))
    try:
        b.executescript(contextd.SCHEMA)
        _reset(a)
        _seed(a, 1200)
        contextd._DF_CACHE.clear()
        contextd._DF_TOTAL.clear()
        assert contextd._term_df(a, 'порт') == 1201  # 1200 наполнителей + 1 целевая
        assert contextd._fts_total(a) > 500
        assert contextd._term_df(b, 'порт') == 0, (
            'частота слова из базы A не должна применяться к базе B'
        )
        assert contextd._fts_total(b) == 0
    finally:
        a.close()
        b.close()


def test_trailing_dot_does_not_hide_frequent_term(client, monkeypatch):
    """`порт.` — это слово «порт» с точкой, а не отдельный редкий терм.

    В словаре FTS терма «порт.» нет, df был бы 0, фильтр молчал бы, и шумное
    слово возвращалось в MATCH через префикс.
    """
    monkeypatch.setattr(contextd, 'DF_MAX', 0.10)
    monkeypatch.setattr(contextd, 'FTS_PREFIX', True)
    con = contextd._conn()
    try:
        _reset(con)
        _seed(con, 1200)
        expr = contextd._fts_match('порт. квинтовый', con)
    finally:
        con.close()
    assert '"квинтовый"*' in expr, expr
    assert '"порт"' not in expr, f'частый терм с точкой прошёл фильтр: {expr}'


def test_stem_frequency_judges_group(client, monkeypatch):
    """Редкое слово с частой основой выбрасывается.

    `locale` есть в одной записи, его основа `loca*` — в 1201. Префиксный MATCH
    по основе матчит всю базу, поэтому судить по частоте целого слова нельзя.
    """
    monkeypatch.setattr(contextd, 'DF_MAX', 0.10)
    monkeypatch.setattr(contextd, 'FTS_PREFIX', True)
    con = contextd._conn()
    try:
        _reset(con)
        for i in range(1200):
            con.execute(_Q, (f'located в порту {i}',))
        con.execute(_Q, ('locale квинтовый в одной записи',))
        con.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
        con.commit()
        expr = contextd._fts_match('locale квинтовый', con)
    finally:
        con.close()
    assert '"locale"' not in expr, f'слово с частой основой осталось в MATCH: {expr}'
    assert '"квинтовый"' in expr, expr


def test_prefix_on_keeps_stemming(client, monkeypatch):
    monkeypatch.setattr(contextd, "FTS_PREFIX", True)
    expr = contextd._fts_match("скиле manim-video", None)
    assert '"скиле"*' in expr and '"скил"*' in expr, expr
    assert '"mani"*' in expr, "длинный токен даёт усечённую основу"
