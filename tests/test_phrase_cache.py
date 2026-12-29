"""Кеш частоты фраз не должен расти без предела.

`_PHRASE_DF` кеширует «сколько документов содержит фразу» на `_DF_TTL` секунд,
но размером не ограничен: каждый новый термин из запроса добавлял запись.
Долгая работа → словарь растёт монотонно, потому что истёкшие записи никто не
убирает (TTL проверяется только при чтении того же ключа). У соседнего
`_DF_CACHE` предел есть; у фразового кеша его не было.
"""
import anamnesis


def test_phrase_cache_is_bounded(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "_PHRASE_DF_MAX", 5)
    anamnesis._PHRASE_DF.clear()
    con = anamnesis._conn()
    try:
        for i in range(20):
            anamnesis._phrase_df(con, "уникальная фраза номер %d" % i)
    finally:
        con.close()
    assert len(anamnesis._PHRASE_DF) <= 5, len(anamnesis._PHRASE_DF)


def test_phrase_cache_still_returns_value(client):
    anamnesis._PHRASE_DF.clear()
    con = anamnesis._conn()
    try:
        n = anamnesis._phrase_df(con, "фраза которой нет в базе совсем")
        again = anamnesis._phrase_df(con, "фраза которой нет в базе совсем")
    finally:
        con.close()
    assert n == 0 and again == 0
