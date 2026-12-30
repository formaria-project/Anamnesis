"""Трансляция sqlite-плейсхолдеров в psycopg без регулярки по всему SQL."""
import pytest

from pg_store import PgConnection, _translate_sql


@pytest.mark.parametrize("sql, expected", [
    ("SELECT * FROM facts WHERE id=? AND topic=?",
     "SELECT * FROM facts WHERE id=%s AND topic=%s"),
    ("SELECT '?', \"?\", ? FROM t",
     "SELECT '?', \"?\", %s FROM t"),
    ("SELECT '100%', 'x %s y', '%%' FROM t WHERE t LIKE '%foo%' AND id=?",
     "SELECT '100%%', 'x %%s y', '%%' FROM t WHERE t LIKE '%%foo%%' AND id=%s"),
    ("-- comment ? 100%\nSELECT ? /* ? 50% */ FROM t",
     "-- comment ? 100%%\nSELECT %s /* ? 50%% */ FROM t"),
    ("SELECT $$? 100%$$, $tag$? 50%$tag$, ?",
     "SELECT $$? 100%%$$, $tag$? 50%%$tag$, %s"),
    ("SELECT 'it''s ? 100%' AS x, ?",
     "SELECT 'it''s ? 100%%' AS x, %s"),
    (r"SELECT E'it\'s ? 100%' AS x, ?",
     r"SELECT E'it\'s ? 100%%' AS x, %s"),
    ("SELECT %s FROM t WHERE a=? AND b LIKE '100%'",
     "SELECT %s FROM t WHERE a=%s AND b LIKE '100%%'"),
    ("SELECT /* outer /* inner ? */ ? */ ?",
     "SELECT /* outer /* inner ? */ ? */ %s"),
    ("SELECT 10 % 3, ?", "SELECT 10 %% 3, %s"),
    ("SELECT %% FROM t WHERE id=?", "SELECT %% FROM t WHERE id=%s"),
    ("SELECT %(name)s, ? FROM t", "SELECT %(name)s, %s FROM t"),
    ("SELECT \"col%\" FROM t", "SELECT \"col%%\" FROM t"),
])
def test_translate(sql, expected):
    assert _translate_sql(sql) == expected
    assert PgConnection._translate(sql) == expected


def test_no_placeholders_but_percent_is_escaped():
    assert _translate_sql("SELECT 10 % 3") == "SELECT 10 %% 3"


def test_empty_sql():
    assert _translate_sql("") == ""
