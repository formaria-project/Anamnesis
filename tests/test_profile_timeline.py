"""Профиль (слоты) и таймлайн: SQLite по умолчанию, тем же файлом на PG."""
from datetime import datetime, timezone

import pytest


def _slot(client, topic, sub, value, **extra):
    body = {"topic": topic, "sub_topic": sub, "value": value, **extra}
    r = client.post("/profile/slot", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _event(client, occurred_at, title="t", **extra):
    body = {"occurred_at": occurred_at, "title": title, **extra}
    r = client.post("/timeline", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_profile_slot_lifecycle_and_fact_link_cleanup(client):
    fid = client.post("/remember", json={
        "text": "zzprofile факт-источник", "topic": "test/profile",
        "kind": "fact", "embed": False}).json()["id"]
    j1 = _slot(client, "user", "city", "Москва", kind="preference",
               confidence=0.9, source="manual", source_fact_id=fid)
    assert j1["action"] == "inserted" and j1["slot"]["version"] == 1
    assert j1["slot"]["created_at"] == j1["slot"]["updated_at"]
    j2 = _slot(client, "user", "city", "Москва", kind="preference",
               confidence=0.9, source="manual", source_fact_id=fid)
    assert j2["action"] == "unchanged" and j2["slot"]["version"] == 1
    j3 = _slot(client, "user", "city", "Казань")
    assert j3["action"] == "updated" and j3["slot"]["version"] == 2
    assert j3["slot"]["kind"] == "preference"
    assert j3["slot"]["confidence"] == 0.9
    assert j3["slot"]["source_fact_id"] == fid
    assert j3["slot"]["created_at"] == j1["slot"]["created_at"]
    assert j3["slot"]["updated_at"] >= j1["slot"]["updated_at"]
    got = client.get("/profile/slot", params={
        "topic": "user", "sub_topic": "city"}).json()["slot"]
    assert got["value"] == "Казань" and got["version"] == 2
    assert client.get("/profile/slot", params={
        "topic": "user", "sub_topic": "nope"}).status_code == 404
    assert client.post("/profile/slot", json={
        "topic": " ", "sub_topic": "x", "value": "v"}).status_code == 400
    assert client.post("/profile/slot", json={
        "topic": "user", "sub_topic": "x", "value": "v",
        "source_fact_id": 999999}).status_code == 404
    assert client.post("/profile/slot", json={
        "topic": "user", "sub_topic": "x", "value": "v",
        "confidence": 1.5}).status_code == 422

    # Слот не попадает в recall и не меняет число фактов.
    assert "Казань" not in [
        x["text"] for x in client.get("/recall", params={
            "q": "Казань", "track_hits": "false"}).json()["items"]]
    facts_before = client.get("/stats").json()["facts"]
    assert facts_before == 1

    # Жёсткое удаление факта обнуляет ссылку, слот и его version целы.
    assert client.delete("/forget", params={"id": fid}).json()["deleted"] == 1
    got2 = client.get("/profile/slot", params={
        "topic": "user", "sub_topic": "city"}).json()["slot"]
    assert got2["source_fact_id"] is None and got2["value"] == "Казань"
    assert got2["version"] == 2 and got2["updated_at"] == j3["slot"]["updated_at"]


def test_profile_list_cursor_filters_delete_and_clear(client):
    for i in range(12):
        _slot(client, f"team/{i:02d}", "role", f"value{i}")
    _slot(client, "user", "name", "Иван", kind="identity")
    _slot(client, "literal%_topic", "x", "v")
    first = client.get("/profile", params={"limit": 7}).json()
    assert first["count"] == 7 and first["has_more"] is True and first["next_cursor"]
    rest = client.get("/profile", params={
        "limit": 7, "cursor": first["next_cursor"]}).json()
    assert rest["has_more"] is False and rest["next_cursor"] is None
    pairs = [(x["topic"], x["sub_topic"]) for x in first["items"] + rest["items"]]
    assert len(pairs) == 14 and len(set(pairs)) == 14 and pairs == sorted(pairs)
    desc = client.get("/profile", params={"order": "desc", "limit": 50}).json()
    assert desc["order"] == "desc" and desc["items"][0]["topic"] == "user"
    assert client.get("/profile", params={
        "order": "desc", "cursor": first["next_cursor"]}).status_code == 400
    assert client.get("/profile", params={"topic": "user"}).json()["count"] == 1
    pref = client.get("/profile", params={"topic_prefix": "team/"}).json()
    assert pref["count"] == 12
    literal = client.get("/profile", params={"topic_prefix": "literal%_"}).json()
    assert literal["count"] == 1
    assert client.get("/profile", params={
        "topic": "user", "topic_prefix": "user"}).status_code == 400
    assert client.get("/profile", params={"kind": "identity"}).json()["count"] == 1
    assert client.get("/profile", params={"cursor": "%%%"}).status_code == 400
    assert client.delete("/profile/slot", params={
        "topic": "user", "sub_topic": "name"}).json()["deleted"] == 1
    assert client.delete("/profile/slot", params={
        "topic": "user", "sub_topic": "name"}).json()["deleted"] == 0
    assert client.delete("/profile", params={"topic": "team"}).json()["deleted"] == 0
    assert client.delete("/profile").status_code == 400
    assert client.delete("/profile", params={"all": "true"}).json()["deleted"] == 13
    assert client.get("/profile").json()["count"] == 0


def test_timeline_time_granularity_and_overlap(client):
    y = _event(client, "2026", title="год")
    assert y["event"]["occurred_at"] == "2026-01-01T00:00:00+00:00"
    assert y["event"]["occurred_end"] == "2027-01-01T00:00:00+00:00"
    assert y["event"]["granularity"] == "year"
    m = _event(client, "2026-03", title="март")
    assert m["event"]["occurred_at"] == "2026-03-01T00:00:00+00:00"
    assert m["event"]["occurred_end"] == "2026-04-01T00:00:00+00:00"
    d = _event(client, "2026-03-15", title="день")
    assert d["event"]["occurred_end"] == "2026-03-16T00:00:00+00:00"
    s = _event(client, "2026-03-15T10:20:30+03:00", title="секунда")
    assert s["event"]["occurred_at"] == "2026-03-15T07:20:30+00:00"
    assert s["event"]["occurred_end"] == "2026-03-15T07:20:31+00:00"
    off = _event(client, "2026-03-15T10:20:30+03:00",
                 granularity="day", title="день по поясу")
    assert off["event"]["occurred_at"] == "2026-03-14T21:00:00+00:00"
    assert off["event"]["occurred_end"] == "2026-03-15T21:00:00+00:00"
    assert client.post("/timeline", json={
        "occurred_at": "2026-03-15", "granularity": "second",
        "title": "нельзя"}).status_code == 400
    assert client.post("/timeline", json={
        "occurred_at": "2026-02-30", "title": "нельзя"}).status_code == 400
    assert client.post("/timeline", json={
        "occurred_at": "2026-01-01", "title": " "}).status_code == 400

    # Недельное окно внутри марта находит месячное событие (overlap).
    items = client.get("/timeline", params={
        "from": "2026-03-15", "to": "2026-03-20", "limit": 200}).json()["items"]
    titles = {x["title"] for x in items}
    assert {"год", "март", "день", "секунда", "день по поясу"} <= titles
    # 16 марта событие-день уже не пересекает диапазон, месячное — да.
    titles = {x["title"] for x in client.get("/timeline", params={
        "from": "2026-03-16", "to": "2026-03-20"}).json()["items"]}
    assert "день" not in titles and "март" in titles
    # to=дата включает весь день.
    titles = {x["title"] for x in client.get("/timeline", params={
        "from": "2026-03-15", "to": "2026-03-15", "limit": 200}).json()["items"]}
    assert {"день", "секунда", "день по поясу"} <= titles
    # from=to=секунда включает ровно этот бакет.
    titles = {x["title"] for x in client.get("/timeline", params={
        "from": "2026-03-15T10:20:30+03:00",
        "to": "2026-03-15T10:20:30+03:00"}).json()["items"]}
    assert "секунда" in titles and "день" in titles
    assert client.get("/timeline", params={
        "from": "2026-03-20", "to": "2026-03-15"}).status_code == 400
    assert client.get("/timeline", params={"from": "мусор"}).status_code == 400


def test_timeline_crud_links_search_dedupe_and_forget(client):
    fid = client.post("/remember", json={
        "text": "zztimeline факт для события", "topic": "test/timeline",
        "kind": "fact", "embed": False}).json()["id"]
    r = client.post("/timeline", json={
        "occurred_at": "2026-03-15T10:20", "title": "Привет Ёлка",
        "detail": "Событие с деталями", "source": "agent",
        "topic": "test/timeline", "fact_ids": [fid, fid],
        "dedupe_key": "ev-1"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["action"] == "inserted" and j["event"]["fact_ids"] == [fid]
    assert j["event"]["occurred_at"] == "2026-03-15T10:20:00+00:00"
    assert "search_text" not in j["event"]
    eid = j["id"]
    dup = client.post("/timeline", json={
        "occurred_at": "2030-01-01", "title": "Другой",
        "dedupe_key": "ev-1", "fact_ids": [999999]})
    assert dup.status_code == 200 and dup.json()["action"] == "duplicate"
    assert dup.json()["id"] == eid and dup.json()["event"]["title"] == "Привет Ёлка"
    got = client.get("/timeline/event", params={"id": eid}).json()
    assert got["facts"][0]["id"] == fid and got["facts"][0]["live"] is True
    assert got["event"]["fact_ids"] == [fid]

    # Unicode casefold/поиск по title+detail, спецсимволы LIKE — буквально.
    for q in ("привет", "ПРИВЕТ", "ёлка", "деталями"):
        assert client.get("/timeline", params={"q": q}).json()["count"] >= 1, q
    assert client.get("/timeline", params={"q": "%"}).json()["count"] == 0
    assert client.get("/timeline", params={
        "q": "test/timeline"}).json()["count"] == 0
    assert client.get("/timeline", params={"fact_id": fid}).json()["count"] == 1
    assert client.get("/timeline", params={"source": "agent"}).json()["count"] == 1
    assert client.get("/timeline", params={"topic": "test/timeline"}).json()["count"] == 1
    assert client.get("/timeline", params={"topic": "test/timeline",
                                            "topic_prefix": "test"}).status_code == 400

    p = client.patch("/timeline/event", params={"id": eid}, json={"title": "Новый"})
    assert p.status_code == 200, p.text
    assert p.json()["changed"] is True and p.json()["event"]["version"] == 2
    assert p.json()["event"]["detail"] == "Событие с деталями"
    p2 = client.patch("/timeline/event", params={"id": eid}, json={"title": "Новый"})
    assert p2.json()["changed"] is False and p2.json()["event"]["version"] == 2
    assert client.patch("/timeline/event", params={"id": eid},
                        json={}).json()["changed"] is False
    assert client.patch("/timeline/event", params={"id": eid},
                        json={"title": " "}).status_code == 400
    assert client.patch("/timeline/event", params={"id": eid},
                        json={"granularity": "day"}).status_code == 400
    assert client.patch("/timeline/event", params={"id": eid},
                        json={"fact_ids": [999999]}).status_code == 404
    assert client.get("/timeline/event", params={"id": eid}).json(
        )["event"]["fact_ids"] == [fid]
    assert client.patch("/timeline/event", params={"id": eid},
                        json={"fact_ids": [], "detail": " ", "dedupe_key": ""}
                        ).json()["changed"] is True
    got = client.get("/timeline/event", params={"id": eid}).json()
    assert got["event"]["fact_ids"] == [] and got["event"]["detail"] == ""
    assert got["event"]["dedupe_key"] == "" and got["facts"] == []
    assert client.patch("/timeline/event", params={"id": eid},
                        json={"occurred_at": "2026-03-15T10:20:30+03:00",
                              "granularity": "day"}).json()["event"][
                                  "occurred_at"] == "2026-03-14T21:00:00+00:00"

    # Ссылка снова, затем /forget: событие остаётся, id исчезает из ссылок.
    client.patch("/timeline/event", params={"id": eid}, json={"fact_ids": [fid]})
    client.delete("/forget", params={"id": fid})
    got = client.get("/timeline/event", params={"id": eid}).json()
    assert got["event"]["fact_ids"] == [] and got["facts"] == []
    assert got["event"]["title"] == "Новый"
    assert client.delete("/timeline/event", params={"id": eid}).json()["deleted"] == 1
    assert client.get("/timeline/event", params={"id": eid}).status_code == 404
    assert client.delete("/timeline/event", params={"id": eid}).json()["deleted"] == 0


def test_timeline_cursor_and_ties(client):
    for i in range(23):
        _event(client, "2026-05-01T12:00:00Z", title=f"событие-{i:02d}")
    got_ids = []
    cursor = ""
    pages = 0
    while True:
        r = client.get("/timeline", params={
            "limit": 7, "order": "desc", "cursor": cursor}).json()
        got_ids.extend(x["id"] for x in r["items"])
        pages += 1
        assert r["count"] <= 7
        if not r["has_more"]:
            assert r["next_cursor"] is None
            break
        cursor = r["next_cursor"]
        assert pages < 10
    assert len(got_ids) == 23 and len(set(got_ids)) == 23
    assert got_ids == sorted(got_ids, reverse=True)
    asc = client.get("/timeline", params={
        "order": "asc", "limit": 200}).json()["items"]
    assert [x["id"] for x in asc] == sorted(got_ids)
    bad = client.get("/timeline", params={
        "order": "asc", "cursor": r["next_cursor"] or "e30"}).status_code
    assert bad in (400, 422)


def test_profile_timeline_do_not_touch_facts_or_require_embeddings(client, monkeypatch):
    monkeypatch.setattr("anamnesis._embed", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("embedding called")))
    before = client.get("/stats").json()["facts"]
    _slot(client, "pref", "lang", "ru")
    _event(client, "2026-01-01", title="без эмбеддингов", fact_ids=[])
    assert client.get("/profile").json()["count"] == 1
    assert client.get("/timeline").json()["count"] == 1
    assert client.get("/stats").json()["facts"] == before


def test_profile_timeline_scopes(client):
    assert client.post("/platform/tenants", json={"slug": "ptscope"}).status_code == 200
    rt = client.post("/platform/tokens", json={
        "tenant": "ptscope", "role": "reader", "name": "r"}).json()["token"]
    et = client.post("/platform/tokens", json={
        "tenant": "ptscope", "role": "editor", "name": "e"}).json()["token"]
    rh = {"X-Context-Token": rt}
    eh = {"X-Context-Token": et}
    assert client.get("/profile", headers=rh).status_code == 200
    assert client.get("/timeline", headers=rh).status_code == 200
    assert client.post("/profile/slot", headers=rh, json={
        "topic": "a", "sub_topic": "b", "value": "c"}).status_code == 403
    assert client.post("/timeline", headers=rh, json={
        "occurred_at": "2026-01-01", "title": "x"}).status_code == 403
    assert client.post("/profile/slot", headers=eh, json={
        "topic": "a", "sub_topic": "b", "value": "c"}).status_code == 200
    eid = client.post("/timeline", headers=eh, json={
        "occurred_at": "2026-01-01", "title": "x"}).json()["id"]
    assert client.patch("/timeline/event", headers=eh, params={"id": eid},
                        json={"title": "y"}).status_code == 200
    assert client.delete("/timeline/event", headers=eh,
                         params={"id": eid}).status_code == 200
    assert client.get("/profile").json()["count"] == 0
    assert client.get("/profile", headers=eh).json()["count"] == 1
