"""История памяти как git: версии, дифф, откат, /doctor.

Фундамент уже был: чанки файла гасятся (`invalid_at`/`superseded_by`) при
публикации новой версии. Не было реестра версий и команд поверх него:
посмотреть, что изменилось, откатить, проверить целостность. Эти тесты держат
контракты: версия = строка реестра, дифф по тексту чанков, откат возвращает
старое содержимое живым и не даёт индексатору сразу же перезаписать его
обратно, doctor ловит расхождения.
"""
import asyncio

import anamnesis

PATH = "C:/skills/history/SKILL.md"


def _publish(client, items: list[tuple[int, str]], digest: str):
    body = {"hash": digest, "items": [
        {"text": text, "topic": "skill/history", "kind": "skill",
         "source_path": PATH, "source_line": line, "embed": False}
        for line, text in items]}
    r = client.post("/source/version", params={"path": PATH}, json=body)
    assert r.status_code == 200, r.text
    return r.json()


V1 = [(1, "Первая версия навыка: печатаем деталь соплом 0.4 мм, слой 0.2 мм.\n"
          "Поддержки включаем при угле больше 45 градусов от стола."),
      (5, "Калибровка первого слоя: Z-offset проверять на юбке, не на детали.")]
V2 = [(1, "Первая версия навыка: печатаем деталь соплом 0.4 мм, слой 0.2 мм.\n"
          "Поддержки включаем при угле больше 50 градусов от стола."),
      (5, "Калибровка первого слоя: Z-offset проверять на юбке, не на детали."),
      (9, "Новый раздел: после смены сопла перекалибровать поток.")]


def _history(client):
    r = client.get("/history", params={"path": PATH})
    assert r.status_code == 200, r.text
    return r.json()


def _live_texts(client):
    r = client.get("/source", params={"path": PATH, "limit": 100})
    assert r.status_code == 200, r.text
    return [i["text"] for i in r.json()["items"]]


def test_publish_creates_history_version(client):
    res = _publish(client, V1, "hash-v1")
    assert res["inserted"] == 2, res
    hist = _history(client)
    assert len(hist["versions"]) == 1, hist
    v1 = hist["versions"][0]
    assert v1["hash"] == "hash-v1" and v1["status"] == "live"
    assert v1["n_chunks"] == 2
    assert hist["live"]["hash"] == "hash-v1"


def test_new_version_chains_and_supersedes(client):
    _publish(client, V1, "hash-v1")
    _publish(client, V2, "hash-v2")
    hist = _history(client)
    versions = hist["versions"]
    assert [v["hash"] for v in versions] == ["hash-v2", "hash-v1"]
    live, old = versions
    assert live["status"] == "live" and old["status"] == "superseded"
    assert live["prev_id"] == old["id"], live
    assert live["n_chunks"] == 3


def test_diff_between_versions(client):
    _publish(client, V1, "hash-v1")
    _publish(client, V2, "hash-v2")
    versions = _history(client)["versions"]
    r = client.get("/diff", params={"path": PATH, "from_id": versions[1]["id"],
                                    "to_id": versions[0]["id"]})
    assert r.status_code == 200, r.text
    diff = r.json()
    added = [line for line in diff["lines"] if line.startswith("+") and not line.startswith("+++")]
    removed = [line for line in diff["lines"] if line.startswith("-") and not line.startswith("---")]
    assert any("50 градусов" in line for line in added), added
    assert any("45 градусов" in line for line in removed), removed
    assert any("перекалибровать поток" in line for line in added), added


def test_rollback_restores_old_content(client):
    _publish(client, V1, "hash-v1")
    _publish(client, V2, "hash-v2")
    versions = _history(client)["versions"]
    target = versions[1]["id"]
    r = client.post("/rollback", params={"path": PATH, "to_id": target})
    assert r.status_code == 200, r.text
    rolled = r.json()
    assert rolled["restored"] >= 2, rolled
    live_texts = "\n".join(_live_texts(client))
    assert "45 градусов" in live_texts, live_texts
    assert "перекалибровать поток" not in live_texts, live_texts
    hist = _history(client)
    top = hist["versions"][0]
    assert top["hash"] == "hash-v1" and top["status"] == "live"
    assert "rollback" in top["note"], top


def test_rollback_suppresses_same_file_hash(client):
    _publish(client, V1, "hash-v1")
    _publish(client, V2, "hash-v2")
    versions = _history(client)["versions"]
    client.post("/rollback", params={"path": PATH, "to_id": versions[1]["id"]})
    # индексатор прислал файл как есть (хеш текущего файла) — не перезаписываем откат
    again = _publish(client, V2, "hash-v2")
    assert again.get("suppressed") is True, again
    assert "45 градусов" in "\n".join(_live_texts(client))
    # файл изменился — обычная публикация
    fresh = _publish(client, V2, "hash-v3")
    assert not fresh.get("suppressed"), fresh
    live = "\n".join(_live_texts(client))
    assert "перекалибровать поток" in live, live


def test_doctor_reports_counts(client):
    _publish(client, V1, "hash-v1")
    r = client.get("/doctor")
    assert r.status_code == 200, r.text
    body = r.json()
    names = {c["name"] for c in body["checks"]}
    for expected in ("facts_keys", "facts_fts", "vec_orphans", "versions"):
        assert expected in names, names
    assert all("hint" in c for c in body["checks"])


def test_doctor_catches_broken_key(client):
    _publish(client, V1, "hash-v1")
    con = anamnesis._conn()
    try:
        con.execute("DELETE FROM fact_keys")
        con.commit()
    finally:
        con.close()
    body = client.get("/doctor").json()
    check = [c for c in body["checks"] if c["name"] == "facts_keys"][0]
    assert check["ok"] is False, check
    assert "fact_keys" in check["hint"] or "ключ" in check["hint"].lower(), check


def test_history_backfilled_from_existing_facts(client):
    """У старых баз реестра нет: миграция строит версии по фактам с путём."""
    item = anamnesis.RememberIn(text="Чанк старого файла без реестра версий, но с путём",
                               topic="skill/history", kind="skill",
                               source_path="C:/skills/legacy/SKILL.md", source_line=3,
                               source_hash="hash-legacy", embed=False)
    asyncio.run(anamnesis._remember_one(item, strict=False, embed=False))
    con = anamnesis._conn()
    try:
        anamnesis._migrate(con)
        rows = con.execute(
            "SELECT id, path, hash, status FROM source_version WHERE path=?",
            ("C:/skills/legacy/SKILL.md",)).fetchall()
    finally:
        con.close()
    assert rows, "версия должна появиться из фактов"
    assert rows[0]["hash"] == "hash-legacy" and rows[0]["status"] == "live"


def _stamp_version(hash_value: str, when: str) -> None:
    """Проставить версии дату вручную: публикации подряд попадают в одну секунду."""
    con = anamnesis._conn()
    try:
        con.execute("UPDATE source_version SET created_at=? WHERE hash=?",
                    (when, hash_value))
        con.commit()
    finally:
        con.close()


def test_version_content_by_id_and_as_of(client):
    """«Что говорил файл тогда-то» — одной командой: текст версии на дату."""
    _publish(client, V1, "hash-v1")
    _publish(client, V2, "hash-v2")
    _stamp_version("hash-v1", "2026-01-01T00:00:00+00:00")
    _stamp_version("hash-v2", "2026-06-01T00:00:00+00:00")
    v1, v2 = _history(client)["versions"][1], _history(client)["versions"][0]

    by_id = client.get("/version", params={"path": PATH, "id": v1["id"]})
    assert by_id.status_code == 200, by_id.text
    text = by_id.json()["text"]
    assert "45 градусов" in text and "перекалибровать поток" not in text, text

    as_of = client.get("/version", params={"path": PATH, "as_of": v1["created_at"]})
    assert as_of.status_code == 200, as_of.text
    assert "45 градусов" in as_of.json()["text"]
    assert as_of.json()["version"]["id"] == v1["id"]

    now = client.get("/version", params={"path": PATH, "as_of": v2["created_at"]})
    assert now.json()["version"]["id"] == v2["id"]
    assert "50 градусов" in now.json()["text"]


def test_version_content_404(client):
    r = client.get("/version", params={"path": PATH, "id": 999999})
    assert r.status_code == 404, r.text
    r2 = client.get("/version", params={"path": PATH, "as_of": "2000-01-01T00:00:00+00:00"})
    assert r2.status_code == 404, r2.text


def test_diff_by_dates(client):
    _publish(client, V1, "hash-v1")
    _publish(client, V2, "hash-v2")
    _stamp_version("hash-v1", "2026-01-01T00:00:00+00:00")
    _stamp_version("hash-v2", "2026-06-01T00:00:00+00:00")
    v1, v2 = _history(client)["versions"][1], _history(client)["versions"][0]
    r = client.get("/diff", params={"path": PATH, "from_as_of": v1["created_at"],
                                    "to_as_of": v2["created_at"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["added"] >= 2 and body["removed"] >= 1, body
    assert body["from"]["id"] == v1["id"] and body["to"]["id"] == v2["id"]
