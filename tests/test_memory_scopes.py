"""Этап 2: области памяти — agent_id, episode_id, metadata и фильтры.

Проверяем запись через /remember, bulk, /ingest и /source/version; валидацию
agent_id/metadata (плоскость, типы, размер, секреты); whitelisted-фильтры
/recall и /memories (FTS, пустой запрос, теги, даты, typed metadata); keyset-
пагинацию /memories; scoped /forget и /expire; роли и физическую изоляцию
tenant/profile/team; индексы и планы SQLite.
"""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

import anamnesis


MARK = "зюзьглоб"


def _h(token: str = "", team: str = "") -> dict:
    headers: dict[str, str] = {}
    if token:
        headers["X-Context-Token"] = token
    if team:
        headers["X-Context-Team"] = team
    return headers


def _remember(client, text, headers=None, **kw):
    body = {"text": text, "embed": False}
    body.update(kw)
    r = client.post("/remember", json=body, headers=headers or {})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got.get("id"), got
    return got["id"]


def _recall_raw(client, headers=None, **params):
    q = {"q": MARK, "limit": 50, "budget": 8000, "max_chars": 4000,
         "per_topic": 50, "dedup": "false", "layers": "false",
         "vec_w": 0, "ent_w": 0, "graph_w": 0, "rare_w": 0}
    q.update(params)
    return client.get("/recall", params=q, headers=headers or {})


def _recall(client, headers=None, **params):
    r = _recall_raw(client, headers=headers, **params)
    assert r.status_code == 200, r.text
    return r.json()


def _recall_ids(client, headers=None, **params):
    return {it["id"] for it in _recall(client, headers=headers, **params)["items"]}


def _memories(client, headers=None, expect=200, **params):
    r = client.get("/memories", params=params, headers=headers or {})
    assert r.status_code == expect, (r.status_code, r.text)
    return r.json()


def _set_col(mod, fid, col, value):
    con = mod._conn()
    try:
        con.execute(f"UPDATE facts SET {col}=? WHERE id=?", (value, fid))
        con.commit()
    finally:
        con.close()


def _seed_scope(client, mod):
    """Пять фактов с разными областями, тегами, датами и metadata."""
    ids = {}
    ids["f1"] = _remember(
        client, f"{MARK} альфа один: кварцевый резонатор для телеметрии",
        topic="scope/f1", kind="fact", agent_id="alpha", episode_id="ep-a",
        tags="red blue", source="manual", occurred_at="2026-01-10T10:00:00Z",
        metadata={"env": "prod", "n": 5, "flag": True, "ratio": 1.5,
                  "empty": None})
    ids["f2"] = _remember(
        client, f"{MARK} альфа два: решение о кварцевом фильтре на входе",
        topic="scope/f2", kind="decision", agent_id="alpha", episode_id="ep-b",
        tags="red", source="agent",
        metadata={"env": "stage", "n": 7, "flag": False})
    ids["f3"] = _remember(
        client, f"{MARK} бета один: кварцевая антенна на крыше здания",
        topic="scope/f3", kind="fact", agent_id="beta", episode_id="ep-a",
        tags="green", source="agent", occurred_at="2026-03-10T10:00:00+02:00",
        metadata={"env": "prod", "n": 5, "flag": True})
    ids["f4"] = _remember(
        client, f"{MARK} без области: кварцевый генератор строковых значений",
        topic="scope/f4", kind="fact", tags="", source="manual",
        metadata={"flag": "true", "n": "5"})
    ids["f5"] = _remember(
        client, f"{MARK} совсем без метаданных: кварцевый осциллятор шума",
        topic="scope/f5", kind="fact", tags="", source="manual")
    # created_at для детерминированных проверок диапазонов (относительно now).
    now = datetime.now(timezone.utc).replace(microsecond=0)
    d3 = now - timedelta(days=11)
    d1 = (now - timedelta(days=10)).replace(hour=23, minute=30, second=0)
    d2 = d1 + timedelta(hours=1)
    _set_col(mod, ids["f1"], "created_at", d1.isoformat())
    _set_col(mod, ids["f2"], "created_at", d2.isoformat())
    _set_col(mod, ids["f3"], "created_at", d3.isoformat())
    return ids, {"d1": d1, "d2": d2, "d3": d3}


# --- запись и валидация -------------------------------------------------------

def test_remember_agent_metadata_roundtrip(client, mod):
    plain = _remember(client, "без области: обычная ручная заметка про память",
                      topic="rt/plain")
    full = _remember(
        client, "с областью: заметка планировщика про очередь задач",
        topic="rt/full", agent_id="planner-1", episode_id="run-42",
        metadata={"env": "prod", "retries": 3, "urgent": True,
                  "empty": None, "ratio": 0.25, "label": "очередь"})
    items = {it["id"]: it for it in _memories(client, agent_id="planner-1")["items"]}
    assert list(items) == [full]
    got = items[full]
    assert got["agent_id"] == "planner-1" and got["episode_id"] == "run-42"
    assert got["metadata"] == {"env": "prod", "retries": 3, "urgent": True,
                               "empty": None, "ratio": 0.25, "label": "очередь"}
    # fact_meta: типизированные пары, типы канонические.
    con = mod._conn()
    try:
        rows = {(r["key"]): (r["value_type"], r["value_text"]) for r in con.execute(
            "SELECT key, value_type, value_text FROM fact_meta WHERE fact_id=?",
            (full,))}
    finally:
        con.close()
    assert rows == {"env": ("s", "prod"), "retries": ("n", "3"),
                    "urgent": ("b", "true"), "empty": ("z", "null"),
                    "ratio": ("n", "0.25"), "label": ("s", "очередь")}

    plain_item = next(it for it in _memories(client, limit=200)["items"]
                      if it["id"] == plain)
    assert plain_item["agent_id"] is None and plain_item["metadata"] is None
    assert plain_item["episode_id"] == ""


@pytest.mark.parametrize("bad", [
    "Bad", "UPPER", "-lead", "a b", "a/b", "агент", "x" * 65, "a" * 65,
])
def test_remember_rejects_bad_agent_id(client, bad):
    r = client.post("/remember", json={"text": "проверка agent_id", "agent_id": bad})
    assert r.status_code == 422, (bad, r.status_code, r.text)
    assert _memories(client)["count"] == 0


@pytest.mark.parametrize("good", ["a", "agent0", "planner-1", "team.lead_2",
                                  "x" * 64])
def test_remember_accepts_good_agent_id(client, good):
    rid = _remember(client, f"валидный agent_id {good}", agent_id=good)
    got = _memories(client, agent_id=good)
    assert [it["id"] for it in got["items"]] == [rid]


@pytest.mark.parametrize("bad_meta", [
    ["a", "b"],
    {"nested": {"x": 1}},
    {"list": [1, 2]},
    {"Bad": 1},
    {"1key": 1},
    {"a.b": 1},
    {"": 1},
    {"key-" + "x" * 70: 1},
    {f"k{i}": i for i in range(33)},
    {"long": "x" * 1025},
    {f"k{i}": "x" * 1000 for i in range(5)},
    {"token": "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"},
    {"note": "password=hunter2"},
])
def test_remember_rejects_bad_metadata(client, mod, bad_meta):
    r = client.post("/remember", json={"text": "проверка metadata",
                                       "metadata": bad_meta})
    assert r.status_code == 422, (bad_meta, r.status_code, r.text)
    if isinstance(bad_meta, dict):
        con = mod._conn()
        try:
            assert con.execute("SELECT count(*) FROM facts").fetchone()[0] == 0
            assert con.execute("SELECT count(*) FROM fact_meta").fetchone()[0] == 0
        finally:
            con.close()


def test_metadata_helper_rejects_nonfinite_and_keeps_scalars(mod):
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            mod._validate_metadata({"x": value})
    assert mod._meta_scalar(5) == ("n", "5")
    assert mod._meta_scalar(5.0) == ("n", "5")
    assert mod._meta_scalar(1.5) == ("n", "1.5")
    assert mod._meta_scalar(True) == ("b", "true")
    assert mod._meta_scalar(False) == ("b", "false")
    assert mod._meta_scalar(None) == ("z", "null")
    assert mod._meta_scalar("5") == ("s", "5")
    assert mod._meta_scalar("") == ("s", "")
    # Строки "true"/"5" не равны bool/number — это разные типы.
    assert mod._meta_scalar("true") == ("s", "true")


def test_bulk_remember_fields(client, mod):
    r = client.post("/remember_bulk", json={"items": [
        {"text": f"{MARK} bulk один с областью", "topic": "bulk/1",
         "embed": False, "agent_id": "bulk-agent", "episode_id": "bulk-ep",
         "metadata": {"batch": "b1", "num": 2}},
        {"text": f"{MARK} bulk два без области", "topic": "bulk/2",
         "embed": False},
    ]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2 and all(it.get("id") for it in body["items"])
    scoped = _memories(client, agent_id="bulk-agent", episode_id="bulk-ep")
    assert scoped["count"] == 1
    assert scoped["items"][0]["metadata"]["batch"] == "b1"
    assert scoped["items"][0]["metadata"]["num"] == 2
    # Ошибка в metadata одного элемента отклоняет весь bulk (422), база пуста.
    bad = client.post("/remember_bulk", json={"items": [
        {"text": "bulk bad", "embed": False, "metadata": {"nested": {"a": 1}}}]})
    assert bad.status_code == 422
    assert _memories(client)["count"] == 2


def test_ingest_fields_reach_fact(client, mod):
    text = f"{MARK} запись из очереди ingest с областью агента и metadata"
    r = client.post("/ingest", json={"items": [{
        "text": text, "topic": "ingest/scope", "kind": "fact", "embed": False,
        "agent_id": "ingest-agent", "episode_id": "ingest-ep",
        "metadata": {"stage": "queued", "attempt": 2}}]})
    assert r.status_code == 200, r.text
    assert r.json()["queued"] == 1
    deadline = time.time() + 25
    rows = []
    while time.time() < deadline:
        rows = _memories(client, agent_id="ingest-agent")["items"]
        if rows:
            break
        time.sleep(0.1)
    assert rows, "ingest-воркер не создал факт"
    assert rows[0]["text"] == text
    assert rows[0]["episode_id"] == "ingest-ep"
    assert rows[0]["metadata"] == {"stage": "queued", "attempt": 2}
    # Невалидная metadata в ingest отклоняется моделью до очереди.
    bad = client.post("/ingest", json={"items": [{
        "text": "ingest bad", "embed": False, "metadata": {"bad": [1]}}]})
    assert bad.status_code == 422


def test_source_version_fields(client, mod):
    path = "C:/scope/source-doc.md"
    text = f"{MARK} чанк версии источника с областью и metadata"
    r = client.post("/source/version", params={"path": path}, json={
        "hash": "scope-v1",
        "items": [{"text": text, "topic": "scope/source", "kind": "fact",
                   "embed": False, "source_line": 1, "agent_id": "source-agent",
                   "episode_id": "doc-ep", "metadata": {"doc": "scope-v1"}}]})
    assert r.status_code == 200, r.text
    found = _memories(client, agent_id="source-agent")["items"]
    assert len(found) == 1 and found[0]["metadata"] == {"doc": "scope-v1"}
    assert found[0]["episode_id"] == "doc-ep"


# --- /recall: фильтры ---------------------------------------------------------

def test_recall_filters_agent_episode_kind_tags_source(client, mod):
    ids, _ = _seed_scope(client, mod)
    f1, f2, f3, f4, f5 = (ids[k] for k in ("f1", "f2", "f3", "f4", "f5"))
    # Без фильтра видны все; чужие записи не исчезают из общего запроса.
    assert _recall_ids(client) == {f1, f2, f3, f4, f5}
    # Явный фильтр агента: чужие записи не видны.
    assert _recall_ids(client, agent_id="alpha") == {f1, f2}
    assert _recall_ids(client, agent_id="beta") == {f3}
    assert _recall_ids(client, agent_id="gamma") == set()
    # Эпизод — идентификатор сессии/прогона.
    assert _recall_ids(client, episode_id="ep-a") == {f1, f3}
    assert _recall_ids(client, episode_id="ep-b") == {f2}
    assert _recall_ids(client, episode_id="ep-none") == set()
    # Пересечение условий (AND).
    assert _recall_ids(client, agent_id="alpha", episode_id="ep-a") == {f1}
    assert _recall_ids(client, agent_id="alpha", episode_id="ep-b") == {f2}
    assert _recall_ids(client, agent_id="beta", episode_id="ep-b") == set()
    # kind.
    assert _recall_ids(client, kind="decision") == {f2}
    assert _recall_ids(client, kind="fact") == {f1, f3, f4, f5}
    assert _recall_ids(client, kind="trace") == set()
    # source.
    assert _recall_ids(client, source="agent") == {f2, f3}
    assert _recall_ids(client, source="manual") == {f1, f4, f5}
    assert _recall_ids(client, source="unknown") == set()
    assert _recall_ids(client, source="agent", agent_id="alpha") == {f2}
    # tags: все перечисленные теги обязательны; строка через запятую и
    # повторяющиеся query-параметры дают одно и то же.
    assert _recall_ids(client, tags="red") == {f1, f2}
    assert _recall_ids(client, tags="red,blue") == {f1}
    assert _recall_ids(client, tags=["red", "blue"]) == {f1}
    assert _recall_ids(client, tags="green") == {f3}
    assert _recall_ids(client, tags="red,missing") == set()
    assert _recall_ids(client, tags="blue", kind="fact") == {f1}


def test_recall_filters_created_and_occurred_ranges(client, mod):
    ids, dates = _seed_scope(client, mod)
    f1, f2, f3, f4, f5 = (ids[k] for k in ("f1", "f2", "f3", "f4", "f5"))
    d1, d2, d3 = dates["d1"], dates["d2"], dates["d3"]
    # created: дата YYYY-MM-DD покрывает весь день; from включителен, to
    # включителен (для даты — через конец дня, для timestamp — включительно).
    assert _recall_ids(client, created_from=d1.date().isoformat(),
                       created_to=d1.date().isoformat()) == {f1}
    assert _recall_ids(client, created_from=d1.date().isoformat(),
                       created_to=d2.date().isoformat()) == {f1, f2}
    assert _recall_ids(client, created_to=d1.date().isoformat()) == {f3, f1}
    assert _recall_ids(client, created_from=d1.date().isoformat()) == {
        f1, f2, f4, f5}
    assert _recall_ids(client, created_from=d1.isoformat(),
                       created_to=d2.isoformat()) == {f1, f2}
    assert _recall_ids(client, created_from=d1.isoformat(),
                       created_to=(d2 - timedelta(seconds=1)).isoformat()) == {f1}
    assert _recall_ids(client, created_from="2999-01-01T00:00:00Z") == set()
    assert _recall_ids(client, created_to="2000-01-01") == set()
    assert _recall_ids(client, created_from=d1.isoformat(),
                       created_to=d2.isoformat(), agent_id="alpha") == {f1, f2}
    assert _recall_ids(client, created_to=d1.date().isoformat(),
                       agent_id="beta") == {f3}

    # occurred: явная дата события; записи без occurred_at в диапазон не идут.
    assert _recall_ids(client, occurred_from="2026-01-01",
                       occurred_to="2026-01-31") == {f1}
    assert _recall_ids(client, occurred_from="2026-03-01",
                       occurred_to="2026-03-31") == {f3}
    assert _recall_ids(client, occurred_from="2026-01-01",
                       occurred_to="2026-12-31", agent_id="alpha") == {f1}
    assert _recall_ids(client, occurred_from="2026-03-10",
                       occurred_to="2026-03-10") == {f3}
    assert _recall_ids(client, occurred_from="2026-03-10T08:00:00Z",
                       occurred_to="2026-03-10T08:00:00Z") == {f3}
    assert _recall_ids(client, occurred_from="2026-03-10T08:00:01Z") == set()
    assert _recall_ids(client, occurred_to="2025-01-01") == set()
    # occurred_to без from — верхняя граница; from без to — нижняя.
    assert _recall_ids(client, occurred_to="2026-01-10T10:00:00Z") == {f1}
    assert _recall_ids(client, occurred_from="2026-03-10") == {f3}


def test_recall_filter_metadata_typed(client, mod):
    ids, _ = _seed_scope(client, mod)
    f1, f2, f3, f4, f5 = (ids[k] for k in ("f1", "f2", "f3", "f4", "f5"))
    assert _recall_ids(client, **{"metadata.env": "prod"}) == {f1, f3}
    assert _recall_ids(client, **{"metadata.env": "stage"}) == {f2}
    assert _recall_ids(client, **{"metadata.env": "missing"}) == set()
    # AND нескольких ключей.
    assert _recall_ids(client, **{"metadata.env": "prod",
                                  "metadata.n": "5"}) == {f1, f3}
    assert _recall_ids(client, **{"metadata.env": "stage",
                                  "metadata.n": "5"}) == set()
    # Типизация: число 5 не равно строке "5" и наоборот.
    assert _recall_ids(client, **{"metadata.n": "5"}) == {f1, f3}
    assert _recall_ids(client, **{"metadata.n": '"5"'}) == {f4}
    # boolean true не равно строке "true".
    assert _recall_ids(client, **{"metadata.flag": "true"}) == {f1, f3}
    assert _recall_ids(client, **{"metadata.flag": "false"}) == {f2}
    assert _recall_ids(client, **{"metadata.flag": '"true"'}) == {f4}
    # Дробное число и null.
    assert _recall_ids(client, **{"metadata.ratio": "1.5"}) == {f1}
    assert _recall_ids(client, **{"metadata.empty": "null"}) == {f1}
    # Комбинация с другими фильтрами.
    assert _recall_ids(client, agent_id="alpha",
                       **{"metadata.env": "prod"}) == {f1}
    assert _recall_ids(client, **{"metadata.n": "5", "tags": "green"}) == {f3}
    assert _recall_ids(client, episode_id="ep-a",
                       **{"metadata.flag": "true"}) == {f1, f3}
    # Записи без metadata не попадают под metadata-фильтр, но видны в общем.
    assert _recall_ids(client) >= {f4, f5}
    assert _recall_ids(client, **{"metadata.env": "prod"}) == {f1, f3}


def test_recall_empty_query_uses_filters(client, mod):
    ids, _ = _seed_scope(client, mod)
    f1, f2, f3, f4, f5 = (ids[k] for k in ("f1", "f2", "f3", "f4", "f5"))
    assert _recall_ids(client, q="", agent_id="alpha") == {f1, f2}
    assert _recall_ids(client, q="", episode_id="ep-a") == {f1, f3}
    assert _recall_ids(client, q="", kind="decision") == {f2}
    assert _recall_ids(client, q="", tags="green") == {f3}
    assert _recall_ids(client, q="", **{"metadata.env": "prod"}) == {f1, f3}
    assert _recall_ids(client, q="", **{"metadata.flag": '"true"'}) == {f4}
    assert _recall_ids(client, q="", agent_id="alpha", tags="red") == {f1, f2}
    assert _recall_ids(client, q="", agent_id="no-such") == set()


@pytest.mark.parametrize("params", [
    {"agent_id": "Bad Agent"},
    {"agent_id": "x" * 65},
    {"episode_id": "x" * 129},
    {"kind": "x" * 129},
    {"tags": "bad tag"},
    {"tags": "x" * 65},
    {"created_from": "not-a-date"},
    {"created_to": "2026-13-40"},
    {"created_from": "2026-05-02", "created_to": "2026-05-01"},
    {"occurred_from": "2026-05-02", "occurred_to": "2026-05-01"},
    {"occurred_from": "2026-05-02T00:00:00"},
    {"created_from": "2026-05-02", "created_to": "2026-05-01T00:00:00Z"},
    {"agent_id": "ok", "metadata.Bad": "1"},
    {"metadata.env.x": "1"},
    {"metadata.env": "[1,2]"},
    {"metadata.env": "{\"a\":1}"},
    {"metadata.env": "x" * 1025},
    {"metadata.env": "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"},
    {"metadata.env": "password=hunter2"},
])
def test_recall_rejects_bad_filters(client, params):
    r = _recall_raw(client, **params)
    assert r.status_code == 422, (params, r.status_code, r.text)


def test_recall_rejects_duplicate_metadata_key(client):
    r = client.get("/recall", params=[
        ("q", MARK), ("metadata.env", "prod"), ("metadata.env", "stage")])
    assert r.status_code == 422
    r = client.get("/memories", params=[
        ("metadata.env", "prod"), ("metadata.env", "stage")])
    assert r.status_code == 422


def test_recall_output_fields_agent_episode_occurred_metadata(client, mod):
    ids, _ = _seed_scope(client, mod)
    res = _recall(client, agent_id="alpha", episode_id="ep-a")
    assert [it["id"] for it in res["items"]] == [ids["f1"]]
    it = res["items"][0]
    assert it["agent_id"] == "alpha"
    assert it["episode_id"] == "ep-a"
    assert it["occurred_at"] == "2026-01-10T10:00:00+00:00"
    assert it["metadata"] == {"env": "prod", "n": 5, "flag": True,
                              "ratio": 1.5, "empty": None}
    # Отсутствующие поля: agent_id/metadata → None, episode_id → "", occurred_at → "".
    res = _recall(client)
    by_id = {it["id"]: it for it in res["items"]}
    f4 = by_id[ids["f4"]]
    assert f4["agent_id"] is None and f4["episode_id"] == ""
    assert f4["metadata"] == {"flag": "true", "n": "5"}
    assert f4["occurred_at"] == ""
    f5 = by_id[ids["f5"]]
    assert f5["agent_id"] is None and f5["metadata"] is None
    f2 = by_id[ids["f2"]]
    assert f2["agent_id"] == "alpha"
    assert f2["metadata"] == {"env": "stage", "n": 7, "flag": False}


def test_recall_explicit_kind_trace_overrides_default_hiding(client):
    tool_id = _remember(client, f"{MARK} след инструмента: проверил журнал сборки",
                        topic="trace/scope", kind="tool", embed=False)
    fact_id = _remember(client, f"{MARK} обычный факт про журнал сборки",
                        topic="trace/fact", kind="fact")
    # По умолчанию следовые kind скрыты.
    assert _recall_ids(client) == {fact_id}
    # Явный whitelisted-фильтр kind=tool показывает именно их (без traces=true).
    assert _recall_ids(client, kind="tool") == {tool_id}
    assert _recall_ids(client, kind="reasoning") == set()
    # traces=true по-прежнему показывает всё.
    assert _recall_ids(client, traces="true") == {tool_id, fact_id}


def test_recall_agent_filter_does_not_break_hybrid_post_filter(client, mod):
    a = _remember(client, f"{MARK} гибрид альфа: насос и датчик давления",
                  topic="hyb/a", agent_id="alpha", occurred_at="2026-02-01")
    b = _remember(client, f"{MARK} гибрид бета: насос и датчик давления",
                  topic="hyb/b", agent_id="beta", occurred_at="2026-02-01")
    # Включаем все каналы (вектор без EMBED_URL не работает, остальное — да).
    res = _recall(client, agent_id="alpha", ent_w=0.5, graph_w=0.5, rare_w=0.5,
                  limit=10)
    got = {it["id"] for it in res["items"]}
    assert got == {a} and b not in got
    res = _recall(client, agent_id="beta", ent_w=0.5, graph_w=0.5, rare_w=0.5,
                  limit=10)
    assert {it["id"] for it in res["items"]} == {b}


# --- /memories ----------------------------------------------------------------

def test_memories_keyset_pagination(client, mod):
    made = []
    for i in range(5):
        made.append(_remember(
            client, f"{MARK} пагинация {i}: запись для проверки курсора",
            topic=f"pager/{i}", agent_id="pager", episode_id="pager-ep",
            metadata={"i": i, "group": "pager"}))
    first = _memories(client, agent_id="pager", limit=2)
    assert first["ok"] is True and first["count"] == 2
    assert first["items"][0]["id"] > first["items"][1]["id"]
    assert first["next_cursor"]
    seen = [it["id"] for it in first["items"]]
    cur = first["next_cursor"]
    pages = 1
    while cur:
        page = _memories(client, agent_id="pager", limit=2, cursor=cur)
        pages += 1
        assert page["count"] == len(page["items"])
        seen.extend(it["id"] for it in page["items"])
        cur = page["next_cursor"]
        assert pages < 10
        if len(page["items"]) == 1:
            assert cur == ""
    assert pages == 3
    assert seen == sorted(made, reverse=True)
    # Элемент /memories содержит полный набор полей.
    item = first["items"][0]
    for key in ("id", "topic", "kind", "text", "tags", "source", "pinned",
                "priority", "created_at", "updated_at", "occurred_at", "hits",
                "use_count", "last_used_at",
                "valid_from", "invalid_at", "superseded_by", "expires_at",
                "review_after", "verified_at", "duplicate_count",
                "revision_count", "ent_at", "source_path", "source_line",
                "episode_id", "agent_id", "metadata", "source_hash",
                "archived_at"):
        assert key in item, key
    assert item["metadata"] == {"i": 4, "group": "pager"}
    # page через limit=5 возвращает все за один раз и пустой курсор.
    allp = _memories(client, agent_id="pager", limit=5)
    assert [it["id"] for it in allp["items"]] == sorted(made, reverse=True)
    assert allp["next_cursor"] == ""


def test_memories_filters_and_shape(client, mod):
    ids, dates = _seed_scope(client, mod)
    f1, f2, f3, f4, f5 = (ids[k] for k in ("f1", "f2", "f3", "f4", "f5"))
    got = _memories(client, agent_id="alpha")
    assert {it["id"] for it in got["items"]} == {f1, f2}
    assert _memories(client, episode_id="ep-a")["count"] == 2
    assert {it["id"] for it in _memories(client, kind="decision")["items"]} == {f2}
    assert {it["id"] for it in _memories(client, tags="red,blue")["items"]} == {f1}
    assert {it["id"] for it in _memories(client, source="agent")["items"]} == {f2, f3}
    assert {it["id"] for it in _memories(client, **{"metadata.env": "prod"})["items"]} == {f1, f3}
    assert {it["id"] for it in _memories(client, **{"metadata.flag": '"true"'})["items"]} == {f4}
    d1, d2 = dates["d1"], dates["d2"]
    assert {it["id"] for it in _memories(
        client, created_from=d1.date().isoformat(),
        created_to=d2.date().isoformat())["items"]} == {f1, f2}
    assert {it["id"] for it in _memories(
        client, occurred_from="2026-01-01", occurred_to="2026-01-31")["items"]} == {f1}
    assert _memories(client, agent_id="alpha", episode_id="ep-b")["count"] == 1
    assert _memories(client, agent_id="alpha", episode_id="ep-b",
                     **{"metadata.env": "prod"})["count"] == 0
    # Фильтр с курсором: продолжение только внутри выборки.
    p1 = _memories(client, source="manual", limit=2)
    assert p1["count"] == 2 and p1["next_cursor"]  # count — размер страницы
    p2 = _memories(client, source="manual", limit=2, cursor=p1["next_cursor"])
    ids_all = [it["id"] for it in p1["items"]] + [it["id"] for it in p2["items"]]
    assert set(ids_all) == {f1, f4, f5}
    assert p2["count"] == 1 and p2["next_cursor"] == ""
    # items содержат metadata объектом, а пустые поля — None/"".
    all_items = {it["id"]: it for it in _memories(client, limit=200)["items"]}
    assert all_items[f1]["metadata"]["flag"] is True
    assert all_items[f1]["occurred_at"] == "2026-01-10T10:00:00+00:00"
    assert all_items[f5]["metadata"] is None
    assert all_items[f5]["agent_id"] is None


def test_memories_visibility_flags_and_as_of(client, mod):
    active = _remember(client, f"{MARK} видимость активная запись", topic="vis/a",
                       agent_id="vis", metadata={"state": "active"})
    archived = _remember(client, f"{MARK} видимость архивная запись", topic="vis/b",
                         agent_id="vis")
    expired = _remember(client, f"{MARK} видимость протухшая запись", topic="vis/c",
                        agent_id="vis")
    invalid = _remember(client, f"{MARK} видимость погашенная запись", topic="vis/d",
                        agent_id="vis")
    future = _remember(client, f"{MARK} видимость будущая замена", topic="vis/e",
                       agent_id="vis")
    assert client.post("/archive", params={"id": archived}).status_code == 200
    now = datetime.now(timezone.utc).replace(microsecond=0)
    _set_col(mod, expired, "expires_at", "2000-01-01T00:00:00+00:00")
    _set_col(mod, invalid, "invalid_at", (now - timedelta(hours=1)).isoformat())
    _set_col(mod, invalid, "superseded_by", active)
    future_inv = (now + timedelta(days=10)).isoformat()
    _set_col(mod, future, "valid_from", "2020-01-01T00:00:00+00:00")
    _set_col(mod, future, "invalid_at", future_inv)

    def _ids(**params):
        return {it["id"] for it in _memories(client, agent_id="vis",
                                             limit=200, **params)["items"]}

    assert _ids() == {active}
    assert _ids(include_archived="true") == {active, archived}
    assert _ids(include_expired="true") == {active, expired}
    assert _ids(include_superseded="true") == {active, invalid, future}
    assert _ids(include_archived="true", include_expired="true") == {
        active, archived, expired}
    # as_of: срез на вчера — future действовал (valid_from 2020, invalid_at
    # через 10 дней), active ещё не вступил (valid_from сегодня), остальные
    # скрыты архивом/сроком/погашением.
    as_of = (now - timedelta(days=1)).date().isoformat()
    assert _ids(as_of=as_of) == {future}
    # /recall тоже не отдаёт архивное/протухшее по умолчанию (без q фильтр).
    assert _recall_ids(client, q="", agent_id="vis") == {active}


def test_memories_cursor_and_limit_validation(client, mod):
    _remember(client, f"{MARK} курсорная проверка", agent_id="cursor-agent")
    assert client.get("/memories", params={"limit": 0}).status_code == 422
    assert client.get("/memories", params={"limit": 201}).status_code == 422
    r = client.get("/memories", params={"cursor": "not-a-cursor"})
    assert r.status_code == 400
    # cursor — корректный base64 JSON, но без положительного id.
    bad = mod._encode_cursor({"v": 1, "id": 0})
    assert client.get("/memories", params={"cursor": bad}).status_code == 400
    bad2 = mod._encode_cursor({"v": 2, "id": 5})
    assert client.get("/memories", params={"cursor": bad2}).status_code == 400
    # Пустой курсор допустим и означает первую страницу.
    assert client.get("/memories", params={"cursor": ""}).status_code == 200
    # /memories — read-only: POST не поддерживается.
    assert client.post("/memories").status_code == 405


# --- scoped /forget -----------------------------------------------------------

def _seed_forget(client):
    ids = {}
    ids["a1"] = _remember(client, f"{MARK} область альфа: первая запись про фильтры",
                          topic="fg/1", agent_id="alpha", episode_id="ep-a",
                          metadata={"k": "v1"})
    ids["a2"] = _remember(client, f"{MARK} область альфа: вторая запись про очереди",
                          topic="fg/2", agent_id="alpha", episode_id="ep-b")
    ids["b1"] = _remember(client, f"{MARK} область бета: первая запись про фильтры",
                          topic="fg/1", agent_id="beta", episode_id="ep-a",
                          metadata={"k": "v2"})
    ids["b2"] = _remember(client, f"{MARK} область бета: вторая запись про очереди",
                          topic="fg/3", agent_id="beta", episode_id="ep-b")
    return ids


def _db_ids(mod):
    con = mod._conn()
    try:
        return {int(r["id"]) for r in con.execute("SELECT id FROM facts")}
    finally:
        con.close()


def test_forget_scoped_agent_dry_run_then_apply(client, mod):
    ids = _seed_forget(client)
    dry = client.delete("/forget", params={"agent_id": "alpha", "dry_run": "true"})
    assert dry.status_code == 200, dry.text
    j = dry.json()
    assert j["dry_run"] is True and j["would_delete"] == 2
    assert set(j["ids"]) == {ids["a1"], ids["a2"]}
    assert _db_ids(mod) == {ids["a1"], ids["a2"], ids["b1"], ids["b2"]}
    # Чужая область не удаляется.
    res = client.delete("/forget", params={"agent_id": "alpha"}).json()
    assert res["deleted"] == 2 and res["count"] == 2
    assert _db_ids(mod) == {ids["b1"], ids["b2"]}
    # fact_meta удалённых записей вычищен; чужие пары целы.
    con = mod._conn()
    try:
        left = {int(r["fact_id"]) for r in con.execute("SELECT fact_id FROM fact_meta")}
    finally:
        con.close()
    assert left == {ids["b1"]}


def test_forget_scoped_episode_only_deletes_that_episode(client, mod):
    ids = _seed_forget(client)
    res = client.delete("/forget", params={"episode_id": "ep-a"}).json()
    assert res["deleted"] == 2
    assert _db_ids(mod) == {ids["a2"], ids["b2"]}
    # И scoped по двум областям — только пересечение.
    ids2 = _seed_forget(client)
    res2 = client.delete("/forget", params={
        "agent_id": "alpha", "episode_id": "ep-a"}).json()
    assert res2["deleted"] == 1
    assert _db_ids(mod) == {ids2["a2"], ids2["b1"], ids2["b2"]}


def test_forget_topic_and_scope_combinations(client, mod):
    ids = _seed_forget(client)
    # topic + agent: удаляется только beta в теме fg/1, alpha та же тема цела.
    res = client.delete("/forget", params={"topic": "fg/1",
                                           "agent_id": "beta"}).json()
    assert res["deleted"] == 1
    assert _db_ids(mod) == {ids["a1"], ids["a2"], ids["b2"]}
    # id + scope: id вне области не удаляется (deleted=0, не 404).
    res = client.delete("/forget", params={"id": ids["a1"],
                                           "agent_id": "beta"}).json()
    assert res["deleted"] == 0
    assert ids["a1"] in _db_ids(mod)
    # id + совпадающая область — удаляется.
    res = client.delete("/forget", params={"id": ids["a1"],
                                           "agent_id": "alpha"}).json()
    assert res["deleted"] == 1 and ids["a1"] not in _db_ids(mod)
    # dry_run по topic+scope не пишет.
    dry = client.delete("/forget", params={"topic": "fg/2", "agent_id": "alpha",
                                           "dry_run": "true"}).json()
    assert dry["would_delete"] == 1 and ids["a2"] in _db_ids(mod)


def test_forget_scope_validation(client, mod):
    ids = _seed_forget(client)
    assert client.delete("/forget").status_code == 400
    assert client.delete("/forget", params={"agent_id": ""}).status_code == 400
    assert client.delete("/forget", params={"episode_id": ""}).status_code == 400
    assert client.delete("/forget", params={"agent_id": "Bad Agent"}).status_code == 422
    assert client.delete("/forget", params={"episode_id": "x" * 129}).status_code == 422
    assert client.delete("/forget", params={"agent_id": "no-such"}).json()["deleted"] == 0
    assert _db_ids(mod) == {ids["a1"], ids["a2"], ids["b1"], ids["b2"]}


# --- scoped /expire -----------------------------------------------------------

def _seed_old_tools(client, mod):
    ids = {}
    for key, agent, ep in (("ta", "alpha", "ep-a"), ("tb", "beta", "ep-b")):
        ids[key] = _remember(
            client, f"{MARK} старый след тула {key} для проверки scoped expire",
            topic="expr/trace", kind="tool", agent_id=agent, episode_id=ep,
            ttl_days=0, embed=False)
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
    con = mod._conn()
    try:
        con.execute("UPDATE facts SET created_at=? WHERE id IN (?,?)",
                    (old, ids["ta"], ids["tb"]))
        con.commit()
    finally:
        con.close()
    return ids


def test_expire_scoped_agent_dry_run_and_apply(client, mod):
    ids = _seed_old_tools(client, mod)
    dry = client.post("/expire", params={"kinds": "tool", "days": 7,
                                         "agent_id": "alpha"}).json()
    assert dry["dry_run"] is True and dry["would_expire"] == 1
    con = mod._conn()
    try:
        assert all(r["expires_at"] in (None, "") for r in con.execute(
            "SELECT expires_at FROM facts WHERE id IN (?,?)",
            (ids["ta"], ids["tb"])))
    finally:
        con.close()
    got = client.post("/expire", params={"kinds": "tool", "days": 7,
                                         "agent_id": "alpha",
                                         "dry_run": "false"}).json()
    assert got["dry_run"] is False and got["expired"] == 1
    con = mod._conn()
    try:
        ta = con.execute("SELECT expires_at FROM facts WHERE id=?",
                         (ids["ta"],)).fetchone()["expires_at"]
        tb = con.execute("SELECT expires_at FROM facts WHERE id=?",
                         (ids["tb"],)).fetchone()["expires_at"]
    finally:
        con.close()
    assert ta and not tb
    # beta остался активен и виден в /memories; alpha скрыт до include_expired.
    vis_a = {it["id"] for it in _memories(client, agent_id="alpha",
                                          limit=200)["items"]}
    assert ids["ta"] not in vis_a
    vis_b = {it["id"] for it in _memories(client, agent_id="beta",
                                          limit=200)["items"]}
    assert ids["tb"] in vis_b
    assert _memories(client, agent_id="alpha", include_expired="true")["count"] == 1
    # episode-фильтр тоже сужает: второго прогона для beta нет.
    got2 = client.post("/expire", params={"kinds": "tool", "days": 7,
                                          "episode_id": "ep-b",
                                          "dry_run": "false"}).json()
    assert got2["expired"] == 1
    con = mod._conn()
    try:
        tb2 = con.execute("SELECT expires_at FROM facts WHERE id=?",
                          (ids["tb"],)).fetchone()["expires_at"]
    finally:
        con.close()
    assert tb2


def test_expire_scope_validation_and_defaults(client, mod):
    _seed_old_tools(client, mod)
    assert client.post("/expire", params={
        "kinds": "tool", "days": 7, "agent_id": "Bad Agent"}).status_code == 422
    assert client.post("/expire", params={
        "kinds": "tool", "days": 7, "episode_id": "x" * 129}).status_code == 422
    # Без области — прежнее поведение: считает оба тула.
    dry = client.post("/expire", params={"kinds": "tool", "days": 7}).json()
    assert dry["dry_run"] is True and dry["would_expire"] == 2


# --- роли и изоляция ----------------------------------------------------------

def _tenant(client, slug):
    r = client.post("/platform/tenants", json={"slug": slug})
    assert r.status_code == 200, r.text
    return r


def _token(client, tenant, role="editor", name=""):
    r = client.post("/platform/tokens", json={
        "tenant": tenant, "role": role, "name": name or role})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_scoped_ops_require_write_role(client, mod):
    _tenant(client, "roa")
    reader = _token(client, "roa", "reader")
    editor = _token(client, "roa", "editor")
    reader_fid = _remember(
        client, f"{MARK} читательская запись про доступ к областям",
        topic="roles/r", agent_id="role-agent", metadata={"k": "v"},
        headers=_h(editor))
    # reader может читать filtered recall/memories, но не забывать и не expire.
    assert _recall_ids(client, agent_id="role-agent", headers=_h(reader)) == {reader_fid}
    assert _memories(client, agent_id="role-agent",
                     headers=_h(reader))["count"] == 1
    assert client.delete("/forget", params={"agent_id": "role-agent"},
                         headers=_h(reader)).status_code == 403
    assert client.post("/expire", params={"kinds": "tool", "agent_id": "role-agent"},
                       headers=_h(reader)).status_code == 403
    # Ничего не удалено.
    assert client.delete("/forget", params={"agent_id": "role-agent",
                                            "dry_run": "true"},
                         headers=_h(editor)).json()["would_delete"] == 1
    # editor своей области удаляет.
    res = client.delete("/forget", params={"agent_id": "role-agent"},
                        headers=_h(editor)).json()
    assert res["deleted"] == 1
    assert client.get("/stats", headers=_h(editor)).json()["facts"] == 0


def test_scoped_ops_team_store_isolation(client, mod):
    assert client.post("/platform/teams", json={"slug": "acme"}).status_code == 200
    assert client.post("/platform/profiles", json={
        "slug": "alice", "team": "acme", "role": "editor"}).status_code == 200
    assert client.post("/platform/profiles", json={
        "slug": "bob", "team": "acme", "role": "reader"}).status_code == 200
    alice = client.post("/platform/tokens", json={
        "profile": "alice", "role": "editor"}).json()["token"]
    bob = client.post("/platform/tokens", json={
        "profile": "bob", "role": "editor"}).json()["token"]
    personal = _remember(
        client, f"{MARK} личная запись алисы с тем же агентом",
        topic="tm/personal", agent_id="team-agent", metadata={"k": "personal"},
        headers=_h(alice))
    t1 = _remember(
        client, f"{MARK} общая запись команды первый регламент",
        topic="tm/1", agent_id="team-agent", metadata={"k": "team1"},
        headers=_h(alice, "acme"))
    t2 = _remember(
        client, f"{MARK} общая запись команды второй регламент",
        topic="tm/2", agent_id="team-agent", headers=_h(alice, "acme"))
    # Личный store alice и командный t_acme — разные физические хранилища.
    assert _memories(client, agent_id="team-agent",
                     headers=_h(alice))["items"][0]["id"] == personal
    shared = _memories(client, agent_id="team-agent",
                       headers=_h(alice, "acme"))
    assert {it["id"] for it in shared["items"]} == {t1, t2}
    # bob с токеном editor, но membership reader: читать может, удалять — нет.
    assert {it["id"] for it in _memories(
        client, agent_id="team-agent", headers=_h(bob, "acme"))["items"]} == {t1, t2}
    assert client.delete("/forget", params={"agent_id": "team-agent"},
                         headers=_h(bob, "acme")).status_code == 403
    # bob без team-header видит только свой личный store (там пусто).
    assert _memories(client, agent_id="team-agent",
                     headers=_h(bob))["count"] == 0
    # alice editor в команде: scoped forget удаляет только выбранную тему в
    # командном store; личная запись и вторая командная целы.
    dry = client.delete("/forget", params={"agent_id": "team-agent",
                                           "topic": "tm/1", "dry_run": "true"},
                        headers=_h(alice, "acme")).json()
    assert dry["would_delete"] == 1
    res = client.delete("/forget", params={"agent_id": "team-agent",
                                           "topic": "tm/1"},
                        headers=_h(alice, "acme")).json()
    assert res["deleted"] == 1
    assert {it["id"] for it in _memories(
        client, agent_id="team-agent", headers=_h(alice, "acme"))["items"]} == {t2}
    assert _memories(client, agent_id="team-agent",
                     headers=_h(alice))["items"][0]["id"] == personal
    # root (default admin) в team-контексте тоже управляет в рамках команды,
    # не задевая default store и личный store alice.
    root_id = _remember(client, f"{MARK} запись root в default store",
                        topic="tm/root", agent_id="team-agent")
    res = client.delete("/forget", params={"agent_id": "team-agent"},
                        headers=_h("", "acme")).json()
    assert res["deleted"] == 1
    assert _memories(client, agent_id="team-agent",
                     headers=_h(alice, "acme"))["count"] == 0
    assert _db_ids(mod) == {root_id}
    assert _memories(client, agent_id="team-agent",
                     headers=_h(alice))["items"][0]["id"] == personal


def test_scoped_ops_tenant_isolation(client, mod):
    _tenant(client, "iso_a")
    _tenant(client, "iso_b")
    ta = _token(client, "iso_a", "editor", "a")
    tb = _token(client, "iso_b", "editor", "b")
    a_id = _remember(client, f"{MARK} тенант A общая запись про фильтры",
                     topic="iso/1", agent_id="shared-agent", episode_id="ep-1",
                     metadata={"tenant": "a"}, headers=_h(ta))
    b_id = _remember(client, f"{MARK} тенант B общая запись про фильтры",
                     topic="iso/1", agent_id="shared-agent", episode_id="ep-1",
                     metadata={"tenant": "b"}, headers=_h(tb))
    # /memories и /recall с явным agent_id в каждом тенанте видят только своё.
    got_a = _memories(client, agent_id="shared-agent", headers=_h(ta))
    got_b = _memories(client, agent_id="shared-agent", headers=_h(tb))
    assert [it["id"] for it in got_a["items"]] == [a_id]
    assert [it["id"] for it in got_b["items"]] == [b_id]
    assert got_a["items"][0]["metadata"] == {"tenant": "a"}
    assert _recall_ids(client, agent_id="shared-agent", headers=_h(ta)) == {a_id}
    assert _recall_ids(client, agent_id="shared-agent", headers=_h(tb)) == {b_id}
    # metadata-фильтр по чужому значению не находит записи в другом тенанте.
    assert _memories(client, **{"metadata.tenant": "b"},
                     headers=_h(ta))["count"] == 0
    # Root в default не видит тенантские области.
    assert _memories(client, agent_id="shared-agent")["count"] == 0
    assert _recall_ids(client, agent_id="shared-agent") == set()
    # Scoped forget в A не трогает B.
    res = client.delete("/forget", params={"agent_id": "shared-agent"},
                        headers=_h(ta)).json()
    assert res["deleted"] == 1
    assert _memories(client, agent_id="shared-agent",
                     headers=_h(ta))["count"] == 0
    assert _memories(client, agent_id="shared-agent",
                     headers=_h(tb))["items"][0]["id"] == b_id
    assert _recall_ids(client, agent_id="shared-agent", headers=_h(tb)) == {b_id}


# --- индексы и планы SQLite ---------------------------------------------------

def test_sqlite_filter_plans_use_indexes(mod, tmp_path):
    if mod.BACKEND != "sqlite":
        pytest.skip("SQLite EXPLAIN QUERY PLAN")
    con = sqlite3.connect(str(tmp_path / "plan.db"))
    con.row_factory = sqlite3.Row
    try:
        con.executescript(mod.SCHEMA)
        mod._migrate(con)

        def _plan(flt):
            sql, params = mod._filter_sql(flt, "")
            rows = con.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM facts WHERE 1=1" + sql +
                " ORDER BY id DESC LIMIT ?", (*params, 10)).fetchall()
            return " | ".join(str(r["detail"]) for r in rows)

        meta_only = _plan(mod._parse_fact_filters(
            metadata_pairs=[("env", "s", "prod")]))
        assert "ix_fact_meta_lookup" in meta_only, meta_only
        assert "SCAN fact_meta" not in meta_only, meta_only
        assert "SEARCH fm" in meta_only, meta_only

        agent_meta = _plan(mod._parse_fact_filters(
            agent_id="alpha",
            metadata_pairs=[("env", "s", "prod")]))
        assert "ix_facts_agent" in agent_meta, agent_meta
        assert "ix_fact_meta_lookup" in agent_meta, agent_meta
        assert "SCAN fact_meta" not in agent_meta, agent_meta

        ep = _plan(mod._parse_fact_filters(episode_id="ep-a"))
        assert "ix_facts_episode_scope" in ep, ep
        # Для диапазона created_at порядок id DESC на пустой таблице даёт SCAN
        # (PK-порядок), поэтому проверяем индекс на селективной форме запроса.
        created = " | ".join(str(r["detail"]) for r in con.execute(
            "EXPLAIN QUERY PLAN SELECT count(*) FROM facts WHERE created_at >= ?",
            ("2026-01-01",)).fetchall())
        assert "ix_facts_created" in created, created
        names = {r["name"] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"ix_facts_agent", "ix_facts_episode_scope", "ix_facts_created",
                "ix_fact_meta_lookup"} <= names
    finally:
        con.close()


def test_sqlite_metadata_trigger_rejects_non_object(mod, tmp_path):
    if mod.BACKEND != "sqlite":
        pytest.skip("SQLite JSON1 triggers")
    con = sqlite3.connect(str(tmp_path / "trig.db"))
    try:
        con.executescript(mod.SCHEMA)
        mod._migrate(con)
        now = mod._now()
        # Объект принимается, массив/строка/битый JSON — нет (и CHECK, и триггер).
        con.execute(
            "INSERT INTO facts(topic,kind,text,created_at,updated_at,metadata) "
            "VALUES('t','fact','ok',?,?,?)", (now, now, '{"a":1}'))
        for bad in ('[1,2]', '"str"', '{"a":', '[]'):
            with pytest.raises(sqlite3.IntegrityError):
                con.execute(
                    "INSERT INTO facts(topic,kind,text,created_at,updated_at,metadata) "
                    "VALUES('t','fact','bad',?,?,?)", (now, now, bad))
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                "UPDATE facts SET metadata=? WHERE text='ok'", ('[1]',))
    finally:
        con.close()
