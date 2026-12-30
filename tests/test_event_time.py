"""Время события (occurred_at) и временная основа recall.

Контракт этапа 1:
  * occurred_at — когда произошло событие; nullable; пусто = «неизвестно»,
    created_at не подставляется (кроме явного fallback при time_basis=occurred);
  * вход: YYYY-MM-DD = полночь UTC, timestamp только с Z/смещением, naive → 422;
  * /recall: reference_date (опорная дата свежести), time_basis=created|occurred,
    occurred_from/occurred_to по явной дате события; без фильтров старые записи
    не исчезают; дефолт time_basis=created сохраняет прежнее ранжирование.

Модуль backend-agnostic: гоняется и на SQLite, и на PostgreSQL.
"""
import hashlib
import time
from datetime import datetime, timedelta, timezone

import pytest

import anamnesis


_NO_DATE = object()


def _remember(client, text, topic, occurred_at=_NO_DATE, **extra):
    body = {"text": text, "topic": topic, "kind": "fact", "embed": False,
            "priority": 60}
    body.update(extra)
    if occurred_at is not _NO_DATE:
        body["occurred_at"] = occurred_at
    r = client.post("/remember", json=body)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got.get("id"), f"запись не создана: {got}"
    return int(got["id"])


def _row(mod, fid):
    con = mod._conn()
    try:
        row = con.execute("SELECT * FROM facts WHERE id=?", (int(fid),)).fetchone()
        return dict(row) if row is not None else None
    finally:
        con.close()


def _update(mod, sql, params):
    con = mod._conn()
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


def _recall(client, **params):
    p = {"q": "", "limit": 50, "budget": 8000, "max_chars": 200, "layers": "false",
         "vec_w": 0, "ent_w": 0, "rare_w": 0, "graph_w": 0,
         "track_hits": "false"}
    p.update(params)
    return client.get("/recall", params=p)


def _items_by_id(response):
    assert response.status_code == 200, response.text
    return {int(it["id"]): it for it in response.json()["items"]}


# --- строгий разбор дат ---------------------------------------------------------

def test_parse_event_time_contract(mod):
    assert mod._parse_event_time("2026-03-05") == datetime(
        2026, 3, 5, 0, 0, tzinfo=timezone.utc)
    assert mod._parse_event_time("2026-03-05T12:30:00+03:00") == datetime(
        2026, 3, 5, 9, 30, tzinfo=timezone.utc)
    assert mod._parse_event_time("2026-03-05T12:30:00Z") == datetime(
        2026, 3, 5, 12, 30, tzinfo=timezone.utc)
    # пустое значение = «неизвестно», а не «сейчас»
    assert mod._parse_event_time("") is None
    assert mod._parse_event_time("   ") is None
    assert mod._parse_event_time(None) is None
    # смещение нормализуется в UTC, в том числе при переходе через дату
    assert mod._parse_event_time("2026-03-05T01:30:00+03:00") == datetime(
        2026, 3, 4, 22, 30, tzinfo=timezone.utc)
    assert mod._normalize_event_time("2026-03-05T12:30:00.250+03:00") == \
        "2026-03-05T09:30:00.250000+00:00"
    # разные смещения одного момента дают одно и то же UTC-время
    assert mod._parse_event_time("2026-10-25T03:30:00+03:00") == mod._parse_event_time(
        "2026-10-25T00:30:00Z")


def test_parse_event_time_non_integer_offsets_and_dst_wall_clock(mod):
    """Смещения не из целого часа и один пояс до/после перехода на летнее время."""
    # +05:30 и +05:45 — валидные смещения, не только целые часы.
    assert mod._parse_event_time("2026-03-05T12:30:00+05:30") == datetime(
        2026, 3, 5, 7, 0, tzinfo=timezone.utc)
    assert mod._parse_event_time("2026-03-05T12:30:00+0545") == datetime(
        2026, 3, 5, 6, 45, tzinfo=timezone.utc)
    # Один и тот же пояс: зимой -05:00, летом -04:00.
    assert mod._parse_event_time("2026-01-15T12:00:00-05:00") == datetime(
        2026, 1, 15, 17, 0, tzinfo=timezone.utc)
    assert mod._parse_event_time("2026-07-15T12:00:00-04:00") == datetime(
        2026, 7, 15, 16, 0, tzinfo=timezone.utc)
    # Осенний повторяющийся час: разные смещения — разные моменты UTC.
    assert mod._parse_event_time("2026-11-01T01:30:00-04:00") == datetime(
        2026, 11, 1, 5, 30, tzinfo=timezone.utc)
    assert mod._parse_event_time("2026-11-01T01:30:00-05:00") == datetime(
        2026, 11, 1, 6, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("bad", [
    "2026-03-05T12:30",            # naive timestamp
    "2026-03-05T12:30:00",         # naive timestamp
    "2026-03-05 12:30:00",         # пробел не отменяет требования зоны
    "2026-02-30",                  # нет такой даты
    "2026-13-01",
    "2026-03-05T25:00:00Z",
    "2026-03-05T12:30:00+25:00",
    "05.03.2026",
    "not-a-date",
    "2026-03-05T12:30:00 Europe/Moscow",  # имя зоны во входе не поддерживается
    "2026-03-05T12:30:00+03:00:00",
])
def test_parse_event_time_rejects_bad_values(mod, bad):
    with pytest.raises(mod.EventTimeError):
        mod._parse_event_time(bad)


# --- запись: /remember, bulk, source/version, /ingest ---------------------------

def test_remember_occurred_at_roundtrip_and_validation(client, mod):
    fid_date = _remember(client, "Дата события без времени: проверка полночи UTC.",
                         "evt/date", "2026-03-05")
    assert _row(mod, fid_date)["occurred_at"] == "2026-03-05T00:00:00+00:00"

    fid_ts = _remember(client, "Дата события со смещением: нормализация в UTC.",
                       "evt/ts", "2026-03-05T12:30:00+03:00")
    assert _row(mod, fid_ts)["occurred_at"] == "2026-03-05T09:30:00+00:00"

    fid_z = _remember(client, "Дата события с суффиксом Z: проверка UTC.",
                      "evt/z", "2026-03-05T12:30:00Z")
    assert _row(mod, fid_z)["occurred_at"] == "2026-03-05T12:30:00+00:00"

    for topic, value in (("evt/null", None), ("evt/empty", ""), ("evt/spaces", "  ")):
        fid = _remember(client, f"Пустая дата события в теме {topic}: это неизвестно.",
                        topic, value)
        assert _row(mod, fid)["occurred_at"] is None, topic

    fid_absent = _remember(client, "Дата события не передана вовсе: остаётся NULL.",
                           "evt/absent")
    assert _row(mod, fid_absent)["occurred_at"] is None

    for i, bad in enumerate(("2026-03-05T12:30", "2026-02-30",
                             "2026-03-05T12:30:00+25:00", "not-a-date")):
        r = client.post("/remember", json={
            "text": f"Невалидная дата события: проверка 422, случай {i}.",
            "topic": f"evt/bad{i}", "kind": "fact", "embed": False,
            "occurred_at": bad,
        })
        assert r.status_code == 422, (bad, r.status_code, r.text)


def test_remember_bulk_occurred_at_roundtrip(client, mod):
    r = client.post("/remember_bulk", json={"items": [
        {"text": "Bulk-запись с датой события: первый элемент.", "topic": "evt/bulk1",
         "kind": "fact", "embed": False, "occurred_at": "2026-03-05T10:00:00+02:00"},
        {"text": "Bulk-запись без даты события: второй элемент.", "topic": "evt/bulk2",
         "kind": "fact", "embed": False},
    ]})
    assert r.status_code == 200, r.text
    ids = [int(it["id"]) for it in r.json()["items"]]
    assert _row(mod, ids[0])["occurred_at"] == "2026-03-05T08:00:00+00:00"
    assert _row(mod, ids[1])["occurred_at"] is None


def test_remember_bulk_invalid_occurred_at_is_422(client, mod):
    r = client.post("/remember_bulk", json={"items": [
        {"text": "Bulk с наивным временем должен быть отклонён целиком.",
         "topic": "evt/bulkbad", "kind": "fact", "embed": False,
         "occurred_at": "2026-03-05T10:00:00"},
    ]})
    assert r.status_code == 422, r.text
    con = mod._conn()
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM facts WHERE topic='evt/bulkbad'").fetchone()[0] == 0
    finally:
        con.close()


def test_ingest_occurred_at_roundtrip_and_validation(client, mod):
    first = "Ingest-запись с временем события: дата должна дойти до факта."
    second = "Ingest-запись без времени события: пустое значение остаётся пустым."
    r = client.post("/ingest", json={"items": [
        {"text": first, "topic": "evt/ingest1", "kind": "fact", "embed": False,
         "occurred_at": "2026-03-05T12:00:00+03:00"},
        {"text": second, "topic": "evt/ingest2", "kind": "fact", "embed": False},
    ]})
    assert r.status_code == 200, r.text
    assert r.json()["queued"] == 2

    deadline = time.time() + 25
    rows = {}
    while time.time() < deadline:
        con = mod._conn()
        try:
            for text in (first, second):
                row = con.execute(
                    "SELECT occurred_at FROM facts WHERE text=?", (text,)).fetchone()
                if row is not None:
                    rows[text] = row["occurred_at"]
        finally:
            con.close()
        if len(rows) == 2:
            break
        time.sleep(0.1)
    assert len(rows) == 2, rows
    assert rows[first] == "2026-03-05T09:00:00+00:00"
    assert rows[second] is None

    bad = "Ingest с наивным временем события: должен вернуться 422."
    for value in ("2026-03-05T12:00", "2026-13-40"):
        r = client.post("/ingest", json={"items": [
            {"text": bad, "topic": "evt/ingestbad", "kind": "fact",
             "embed": False, "occurred_at": value}]})
        assert r.status_code == 422, (value, r.status_code, r.text)


def test_source_version_occurred_at_roundtrip_and_source_output(client, mod):
    path = "C:/evt/source-doc.md"
    first = "Чанк источника с датой события: первая строка версии."
    second = "Чанк источника без даты события: вторая строка версии."
    r = client.post("/source/version", params={"path": path}, json={
        "hash": "evt-v1",
        "items": [
            {"text": first, "topic": "evt/source", "kind": "fact",
             "embed": False, "source_line": 1,
             "occurred_at": "2026-01-10T10:00:00Z"},
            {"text": second, "topic": "evt/source", "kind": "fact",
             "embed": False, "source_line": 2},
        ],
    })
    assert r.status_code == 200, r.text
    con = mod._conn()
    try:
        rows = {row["source_line"]: dict(row) for row in con.execute(
            "SELECT id, source_line, occurred_at FROM facts WHERE source_path=?",
            (path,))}
    finally:
        con.close()
    assert set(rows) == {1, 2}
    assert rows[1]["occurred_at"] == "2026-01-10T10:00:00+00:00"
    assert rows[2]["occurred_at"] is None

    # /source отдаёт occurred_at вместе с остальными полями чанка
    got = client.get("/source", params={"path": path})
    assert got.status_code == 200, got.text
    items = {it["source_line"]: it for it in got.json()["items"]}
    assert items[1]["occurred_at"] == "2026-01-10T10:00:00+00:00"
    assert items[2]["occurred_at"] == ""

    # Повтор версии: известная дата не перезаписывается, пустая — дозаполняется.
    r2 = client.post("/source/version", params={"path": path}, json={
        "hash": "evt-v2",
        "items": [
            {"text": first, "topic": "evt/source", "kind": "fact",
             "embed": False, "source_line": 1,
             "occurred_at": "2026-02-20T10:00:00Z"},
            {"text": second, "topic": "evt/source", "kind": "fact",
             "embed": False, "source_line": 2,
             "occurred_at": "2026-02-21T10:00:00Z"},
        ],
    })
    assert r2.status_code == 200, r2.text
    con = mod._conn()
    try:
        after = {row["source_line"]: row["occurred_at"] for row in con.execute(
            "SELECT source_line, occurred_at FROM facts "
            "WHERE source_path=? AND invalid_at IS NULL", (path,))}
    finally:
        con.close()
    assert after[1] == "2026-01-10T10:00:00+00:00"  # не перезаписано
    assert after[2] == "2026-02-21T10:00:00+00:00"  # дозаполнено

    # История факта включает occurred_at
    hist = client.get(f"/fact/{int(rows[1]['id'])}/history")
    assert hist.status_code == 200, hist.text
    versions = hist.json()["versions"]
    assert versions[0]["occurred_at"] == "2026-01-10T10:00:00+00:00"
    null_hist = client.get(f"/fact/{int(rows[2]['id'])}/history")
    # после дозаполнения история показывает уже сохранённую дату
    assert null_hist.json()["versions"][0]["occurred_at"] == \
        "2026-02-21T10:00:00+00:00"


def test_source_version_invalid_occurred_at_is_422(client, mod):
    r = client.post("/source/version", params={"path": "C:/evt/bad.md"}, json={
        "hash": "bad", "items": [
            {"text": "Источник с наивным временем события отклоняется.",
             "topic": "evt/sourcebad", "kind": "fact", "embed": False,
             "occurred_at": "2026-02-01T10:00:00"}]})
    assert r.status_code == 422, r.text


# --- дедупликация и слияние -----------------------------------------------------

def test_duplicate_keeps_known_event_date_and_fills_empty(client, mod):
    text = "Повтор записи не должен переписывать уже известную дату события."
    fid = _remember(client, text, "evt/dedup", "2026-01-01")
    r = client.post("/remember", json={
        "text": text, "topic": "evt/dedup", "kind": "fact", "embed": False,
        "priority": 60, "occurred_at": "2026-01-05T12:00:00Z"})
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "duplicate"
    assert int(r.json()["id"]) == fid
    assert _row(mod, fid)["occurred_at"] == "2026-01-01T00:00:00+00:00"

    text2 = "Запись без даты события: повтор с датой должен дозаполнить пустое."
    fid2 = _remember(client, text2, "evt/dedup2")
    assert _row(mod, fid2)["occurred_at"] is None
    r2 = client.post("/remember", json={
        "text": text2, "topic": "evt/dedup2", "kind": "fact", "embed": False,
        "priority": 60, "occurred_at": "2026-01-07T12:00:00+02:00"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["action"] == "duplicate"
    assert int(r2.json()["id"]) == fid2
    assert _row(mod, fid2)["occurred_at"] == "2026-01-07T10:00:00+00:00"


def test_sha_duplicate_fills_event_date_only_if_empty(client, mod):
    """sha-дубль выходит раньше основного INSERT: дата не должна теряться."""
    text = "Запись из индексатора: sha-повтор приносит время события."
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    fid = _remember(client, text, "evt/sha", source="skills-index",
                    source_path="C:/evt/sha.md", source_line=4)
    assert _row(mod, fid)["occurred_at"] is None
    r = client.post("/ingest", json={"items": [{
        "text": text, "topic": "evt/sha", "kind": "fact", "sha": digest,
        "source": "skills-index", "source_path": "C:/evt/sha.md",
        "source_line": 4, "embed": False,
        "occurred_at": "2026-03-02T12:00:00Z"}]})
    assert r.status_code == 200, r.text
    deadline = time.time() + 25
    while time.time() < deadline:
        if _row(mod, fid)["occurred_at"]:
            break
        time.sleep(0.1)
    assert _row(mod, fid)["occurred_at"] == "2026-03-02T12:00:00+00:00"

    # Повтор с другим occurred_at не переписывает уже известную дату.
    r2 = client.post("/remember", json={
        "text": text, "topic": "evt/sha", "kind": "fact", "embed": False,
        "source": "skills-index", "source_path": "C:/evt/sha.md",
        "source_line": 4, "occurred_at": "2026-04-02T12:00:00Z"})
    assert r2.status_code == 200, r2.text
    assert _row(mod, fid)["occurred_at"] == "2026-03-02T12:00:00+00:00"


# --- ранжирование: basis и reference_date ---------------------------------------

def test_age_and_temporal_follow_basis_and_reference(mod):
    ref = datetime(2026, 1, 11, tzinfo=timezone.utc)
    fact = {
        "kind": "decision",
        "valid_from": "2026-01-01T00:00:00+00:00",
        "created_at": "2026-01-01T00:00:00+00:00",
        "occurred_at": "2025-12-01T00:00:00+00:00",
    }
    assert mod._age_days(fact, "created", ref) == pytest.approx(10.0)
    assert mod._age_days(fact, "occurred", ref) == pytest.approx(41.0)
    assert mod._temporal_ts(fact, "occurred", ref) < mod._temporal_ts(
        fact, "created", ref)
    # fallback на created_at только при отсутствии occurred_at; valid_from не
    # используется как время события
    no_event = dict(fact, occurred_at=None, valid_from="2025-11-01T00:00:00+00:00")
    assert mod._age_days(no_event, "created", ref) == pytest.approx(71.0)
    assert mod._age_days(no_event, "occurred", ref) == pytest.approx(10.0)
    assert mod._temporal_ts(no_event, "occurred", ref) > mod._temporal_ts(
        fact, "occurred", ref)

    # temporal/recency реально используют basis и reference_date
    new_event = dict(fact, occurred_at="2026-01-09T00:00:00+00:00")
    assert mod._final_score((new_event, 0.02), temporal_w=0.03, max_rrf=0.02,
                            time_basis="occurred", ref_dt=ref) > \
        mod._final_score((fact, 0.02), temporal_w=0.03, max_rrf=0.02,
                         time_basis="occurred", ref_dt=ref)
    assert mod._final_score((new_event, 0.02), recency_w=0.5,
                            time_basis="occurred", ref_dt=ref) > \
        mod._final_score((fact, 0.02), recency_w=0.5,
                         time_basis="occurred", ref_dt=ref)
    # без basis occurred прежний дефолт не изменился
    assert mod._final_score((new_event, 0.02), temporal_w=0.03, max_rrf=0.02) \
        == mod._final_score((fact, 0.02), temporal_w=0.03, max_rrf=0.02)


def test_recall_occurred_basis_reference_date_and_fallback(client, mod):
    old_created = "2026-01-01T00:00:00+00:00"
    old_valid = "2025-12-01T00:00:00+00:00"
    fid = _remember(client, "Событие произошло раньше, чем запись попала в память: "
                            "recall должен видеть возраст по occurred_at.",
                    "evt/basis", "2025-12-01T00:00:00Z", kind="decision")
    _update(mod, "UPDATE facts SET created_at=?, updated_at=?, valid_from=? WHERE id=?",
            (old_created, old_created, old_created, fid))

    got = _recall(client, time_basis="created", reference_date="2026-01-11")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["time_basis"] == "created"
    assert body["reference_date"] == "2026-01-11T00:00:00+00:00"
    item = _items_by_id(got)[fid]
    assert item["age_days"] == pytest.approx(10.0, abs=0.11)
    assert item["occurred_at"] == "2025-12-01T00:00:00+00:00"
    created_temporal = item["temporal"]

    got = _recall(client, time_basis="occurred", reference_date="2026-01-11")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["time_basis"] == "occurred"
    item = _items_by_id(got)[fid]
    assert item["age_days"] == pytest.approx(41.0, abs=0.11)
    assert item["temporal"] < created_temporal

    # Без occurred_at в режиме occurred берётся created_at, а не valid_from.
    fid2 = _remember(client, "Запись без даты события: fallback идёт на created_at, "
                             "а не на valid_from.",
                     "evt/fallback", kind="decision")
    assert _row(mod, fid2)["occurred_at"] is None
    _update(mod, "UPDATE facts SET created_at=?, updated_at=?, valid_from=? WHERE id=?",
            (old_created, old_created, old_valid, fid2))
    created = _items_by_id(_recall(client, time_basis="created",
                                   reference_date="2026-01-11"))
    occurred = _items_by_id(_recall(client, time_basis="occurred",
                                    reference_date="2026-01-11"))
    assert created[fid2]["age_days"] == pytest.approx(41.0, abs=0.11)
    assert occurred[fid2]["age_days"] == pytest.approx(10.0, abs=0.11)

    # Дефолтный вызов не задаёт time_basis и опирается на created.
    default = client.get("/recall", params={"q": "", "limit": 50, "budget": 8000,
                                            "layers": "false", "vec_w": 0,
                                            "ent_w": 0, "rare_w": 0, "graph_w": 0,
                                            "track_hits": "false"})
    assert default.status_code == 200, default.text
    dbody = default.json()
    assert dbody["time_basis"] == "created"
    assert dbody["occurred_from"] == "" and dbody["occurred_to"] == ""
    # reference_date по умолчанию — текущий UTC (не пустой и разбирается)
    assert datetime.fromisoformat(dbody["reference_date"]).tzinfo is not None


def test_recall_reference_date_accepts_zoned_timestamp(client):
    r = _recall(client, reference_date="2026-01-11T03:00:00+03:00")
    assert r.status_code == 200, r.text
    assert r.json()["reference_date"] == "2026-01-11T00:00:00+00:00"


# --- фильтры по occurred_from/occurred_to ---------------------------------------

def _seed_range_facts(client, mod):
    ids = {}
    specs = {
        "before": "2026-02-28T23:59:59Z",
        "start": "2026-03-01T00:00:00Z",
        "mid": "2026-03-15T12:00:00Z",
        "end_late": "2026-03-31T23:59:59Z",
        "after": "2026-04-01T00:00:00Z",
        "null": _NO_DATE,
    }
    for name, when in specs.items():
        fid = _remember(client, f"Факт диапазона дат события: {name}, контроль границ.",
                        f"evt/range-{name}", when)
        ids[name] = fid
    # У записи без даты события created_at внутри диапазона: фильтр по
    # occurred_at не должен подставлять created_at и включать её.
    _update(mod, "UPDATE facts SET created_at=?, updated_at=? WHERE id=?",
            ("2026-03-10T00:00:00+00:00", "2026-03-10T00:00:00+00:00",
             ids["null"]))
    return ids


def test_recall_occurred_range_inclusivity_and_scope(client, mod):
    ids = _seed_range_facts(client, mod)

    r = _recall(client, occurred_from="2026-03-01", occurred_to="2026-03-31")
    got = set(_items_by_id(r)) & set(ids.values())
    assert got == {ids["start"], ids["mid"], ids["end_late"]}

    # occurred_from с timezone-смещением = 00:00 UTC, включительно
    r = _recall(client, occurred_from="2026-03-01T03:00:00+03:00",
                occurred_to="2026-03-15T12:00:00Z")
    got = set(_items_by_id(r)) & set(ids.values())
    assert got == {ids["start"], ids["mid"]}  # точная верхняя граница включена

    # дата в occurred_to покрывает весь день UTC включительно
    r = _recall(client, occurred_to="2026-02-28")
    got = set(_items_by_id(r)) & set(ids.values())
    assert got == {ids["before"]}
    r = _recall(client, occurred_to="2026-03-01")
    got = set(_items_by_id(r)) & set(ids.values())
    assert got == {ids["before"], ids["start"]}

    r = _recall(client, occurred_from="2026-03-31T23:59:59Z",
                occurred_to="2026-03-31T23:59:59Z")
    got = set(_items_by_id(r)) & set(ids.values())
    assert got == {ids["end_late"]}

    # filters работают одинаково при обеих basis; явный диапазон всегда по
    # occurred_at, fallback на created_at в него не входит
    for basis in ("created", "occurred"):
        r = _recall(client, time_basis=basis, occurred_from="2026-03-01",
                    occurred_to="2026-03-31")
        assert r.status_code == 200, r.text
        body = r.json()
        got = set(_items_by_id(r)) & set(ids.values())
        assert got == {ids["start"], ids["mid"], ids["end_late"]}, basis
        assert body["occurred_from"] == "2026-03-01T00:00:00+00:00"
        assert body["occurred_to"] == "2026-03-31T00:00:00+00:00"

    # Без фильтров старые/бездатные записи не исчезают.
    for basis in ("created", "occurred"):
        seen = set(_items_by_id(_recall(client, time_basis=basis))) & set(ids.values())
        assert seen == set(ids.values()), basis
        null_item = _items_by_id(_recall(client, time_basis=basis))[ids["null"]]
        assert null_item["occurred_at"] == ""
        assert null_item["age_days"] >= 0.0


def test_recall_occurred_range_track_hits_false_keeps_counters(client, mod):
    fid = _remember(client, "Факт для проверки счётчика hits при фильтре по дате.",
                    "evt/hits", "2026-03-10T00:00:00Z")
    r = _recall(client, occurred_from="2026-03-01", occurred_to="2026-03-31",
                track_hits="false")
    assert fid in _items_by_id(r)
    assert int(_row(mod, fid)["hits"]) == 0
    r = _recall(client, occurred_from="2026-03-01", occurred_to="2026-03-31",
                track_hits="true")
    assert fid in _items_by_id(r)
    assert int(_row(mod, fid)["hits"]) == 1


@pytest.mark.parametrize("params", [
    {"time_basis": "bogus"},
    {"reference_date": "2026-03-01T12:00"},          # naive
    {"reference_date": "not-a-date"},
    {"occurred_from": "not-a-date"},
    {"occurred_from": "2026-03-01T12:00"},           # naive
    {"occurred_to": "2026-03-01T12:00"},              # naive
    {"occurred_to": "2026-02-30"},
    {"occurred_from": "2026-04-01", "occurred_to": "2026-03-01"},
    {"occurred_from": "2026-03-02", "occurred_to": "2026-03-01"},
    {"occurred_from": "2026-03-02T00:00:00Z",
     "occurred_to": "2026-03-02T00:00:00Z"},           # точный timestamp допустим
])
def test_recall_time_params_validation(client, params):
    r = _recall(client, **params)
    if params == {"occurred_from": "2026-03-02T00:00:00Z",
                  "occurred_to": "2026-03-02T00:00:00Z"}:
        # равные точные границы — это одна точка времени, не инверсия
        assert r.status_code == 200, r.text
    else:
        assert r.status_code == 422, (params, r.status_code, r.text)


def test_recall_inverted_range_same_day_upper_is_valid(client):
    # from == to для даты задаёт один день; это не инверсия
    r = _recall(client, occurred_from="2026-03-01", occurred_to="2026-03-01")
    assert r.status_code == 200, r.text


# --- миграция SQLite ------------------------------------------------------------

@pytest.mark.skipif(anamnesis.BACKEND != "sqlite",
                    reason="SQLite schema migration only")
def test_sqlite_migrate_adds_nullable_occurred_at_without_backfill(client, mod):
    fid = _remember(client, "Старая запись до появления колонки occurred_at.",
                    "evt/migrate", "2026-03-05")
    con = mod._conn()
    try:
        con.execute("DROP INDEX IF EXISTS ix_facts_occurred")
        con.execute("ALTER TABLE facts DROP COLUMN occurred_at")
        con.commit()
        cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
        assert "occurred_at" not in cols
        mod._migrate(con)
        assert "occurred_at" in {r[1] for r in con.execute("PRAGMA table_info(facts)")}
        row = con.execute("SELECT occurred_at FROM facts WHERE id=?", (fid,)).fetchone()
        assert row["occurred_at"] is None  # backfill не выдумывает дату
        idx = [r for r in con.execute("PRAGMA index_list(facts)")
               if r[1] == "ix_facts_occurred"]
        assert idx
    finally:
        con.close()
