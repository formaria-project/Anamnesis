"""Выдача без запроса: контекст, а не «последнее» — и HTTP-дефолты = константы.

Зачем. `/recall` с пустым `q` — это «дай базовый контекст в начале сессии».
До правки порядок был `updated_at DESC`, поэтому на копии боевой базы 30 из
50 мест занимали свежие записи класса `code` (замер: code 30, settings 17,
constraint 2): правила, решения и настройки — то, ради чего контекст
запрашивают, — в выдачу не попадали вовсе. Порядок только по `priority`
лечит одну крайность другой: 48 из 50 мест занимает `constraint`. Поэтому
порядок по приоритету и частоте обращений плюс кэп на `kind`.

Вторая проверка — рассинхрон дефолтов. Эндпоинт объявлял `fts_w=0.3`,
`vec_w=1.0`, а `_recall_run` (через него ходят `recall_hook` и скрипты) —
`FTS_W=1.0`, `VEC_W=0.5`. Один и тот же запрос получал разный порядок в
зависимости от того, пришёл он по HTTP или из хука.
"""
import contextd

_INS = ("INSERT INTO facts(topic,kind,text,created_at,updated_at,valid_from,priority,hits) "
        "VALUES(?,?,?,?,?,?,?,?)")


def _reset(con) -> None:
    con.execute("DELETE FROM facts")
    con.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
    con.commit()


def _add(con, kind: str, text: str, ts: str, priority: int, hits: int = 0,
         topic: str = "test") -> None:
    con.execute(_INS, (topic, kind, text, ts, ts, ts, priority, hits))


def test_empty_query_prefers_rules_over_fresh_code(client):
    con = contextd._conn()
    try:
        _reset(con)
        for i in range(30):
            _add(con, "code", f"свежий кусок кода номер {i}", "2026-12-02T12:00:00+00:00", 55)
        for i in range(3):
            _add(con, "constraint", f"правило безопасности номер {i}",
                 "2026-08-01T00:00:00+00:00", 75, topic=f"r{i}")
        con.commit()
    finally:
        con.close()

    r = client.get("/recall", params={"q": "", "limit": 10, "track_hits": False, "per_topic": 50, "dedup": False}).json()
    kinds = [i["kind"] for i in r["items"]]
    assert "constraint" in kinds, kinds
    assert kinds.count("code") < len(kinds), kinds


def test_empty_query_caps_single_kind(client):
    con = contextd._conn()
    try:
        _reset(con)
        for i in range(40):
            _add(con, "code", f"код {i}", "2026-12-02T12:00:00+00:00", 55, topic=f"c{i}")
        for i in range(6):
            _add(con, "decision", f"решение {i}", "2026-11-01T00:00:00+00:00", 70,
                 topic=f"d{i}")
        for i in range(6):
            _add(con, "settings", f"настройка {i}", "2026-11-01T00:00:00+00:00", 65,
                 topic=f"s{i}")
        con.commit()
    finally:
        con.close()

    r = client.get("/recall", params={"q": "", "limit": 20, "track_hits": False, "per_topic": 50, "dedup": False}).json()
    kinds = [i["kind"] for i in r["items"]]
    assert len(set(kinds)) >= 3, kinds
    assert kinds.count("code") <= max(1, len(kinds) // 2), kinds


def test_empty_query_survives_single_kind_base(client):
    """Кэп не должен обнулять выдачу, если база состоит из одного класса."""
    con = contextd._conn()
    try:
        _reset(con)
        for i in range(5):
            _add(con, "code", f"единственный код {i}", "2026-12-02T12:00:00+00:00", 55,
             topic=f"c{i}")
        con.commit()
    finally:
        con.close()

    r = client.get("/recall", params={"q": "", "limit": 5, "track_hits": False, "per_topic": 50, "dedup": False}).json()
    assert len(r["items"]) == 5, r["items"]
    assert r["matched"] is True and r["reason"] == "empty_query"


def test_http_defaults_match_module_constants(client):
    """`/recall` без весов и `/recall` с явными константами — один порядок."""
    con = contextd._conn()
    try:
        _reset(con)
        for i, kind in enumerate(("fact", "decision", "constraint", "settings", "skill")):
            _add(con, kind, f"запись про сопло {i} и печать", "2026-12-01T00:00:00+00:00",
                 60, hits=i, topic=f"t{i}")
        con.commit()
    finally:
        con.close()

    params = {"q": "сопло печать", "limit": 5, "track_hits": False,
              "fts_w": contextd.FTS_W, "vec_w": contextd.VEC_W, "ent_w": contextd.ENT_W}
    a = client.get("/recall", params={"q": "сопло печать", "limit": 5,
                                      "track_hits": False}).json()
    b = client.get("/recall", params=params).json()
    assert [i["id"] for i in a["items"]] == [i["id"] for i in b["items"]]
