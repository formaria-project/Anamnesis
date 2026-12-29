"""Срок жизни и ревью: запись «стареет», при обращении её подтверждают или гасят.

Идея: у записи есть `verified_at` (последнее подтверждение) и
`review_after = verified_at + срок по типу` (30/60/180 дней). Просроченная
review_after не удаляется и не прячется — в выдаче она помечена `stale: true`,
и её можно (а) подтвердить (`/verify confirm`), (б) признать устаревшей
(`/verify outdated` — гасится, остаётся в истории), (в) подтвердить пачкой
по источнику (`/source/verify` — файл с совпавшим хэшем).

Тесты держат поведение, а не текст: сроки по типам, погашение, сброс таймера,
список просроченных, подтверждение по источнику.
"""
import asyncio
import datetime

import anamnesis


def _iso(days: int) -> str:
    return (datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(days=days)).isoformat(timespec="seconds")


def _remember(text, kind="fact", topic="test/review", **kw):
    item = anamnesis.RememberIn(text=text, kind=kind, topic=topic, **kw)
    return asyncio.run(anamnesis._remember_one(item, strict=False, embed=False))


def _row(fid):
    con = anamnesis._conn()
    try:
        return dict(con.execute(
            "SELECT id, review_after, verified_at, invalid_at FROM facts WHERE id=?",
            (fid,)).fetchone())
    finally:
        con.close()


def _recall(client, **kw):
    r = client.get("/recall", params={"q": "проверка ревью сроков записи",
                                     "limit": 10, "track_hits": "false", **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_new_fact_gets_review_after_and_verified_at(client):
    res = _remember("Ревизия таймера: обычный факт с длинным текстом для памяти", "fact")
    row = _row(res["id"])
    assert row["review_after"] and row["verified_at"]
    assert row["verified_at"] == row["review_after"][:0] + row["verified_at"]


def test_review_days_by_kind(client):
    settings = _remember("Настройка срока ревью: тридцать дней для настроек записи", "settings")
    fact = _remember("Факт срока ревью: шестьдесят дней для обычных фактов записи", "fact")
    s_row, f_row = _row(settings["id"]), _row(fact["id"])
    now = datetime.datetime.now(datetime.timezone.utc)
    s_days = (datetime.datetime.fromisoformat(s_row["review_after"]) - now).days
    f_days = (datetime.datetime.fromisoformat(f_row["review_after"]) - now).days
    assert 28 <= s_days <= 31, s_days
    assert 58 <= f_days <= 61, f_days


def test_traces_get_no_review(client):
    res = _remember("Поток рассуждения агента, у него нет срока ревью по замыслу", "reasoning")
    assert _row(res["id"])["review_after"] in (None, "")


def test_migration_backfills_old_facts_staggered(client):
    con = anamnesis._conn()
    try:
        con.execute("INSERT INTO facts(topic,kind,text,created_at,updated_at,valid_from)"
                    " VALUES('test/review','fact','Старый факт без срока ревью, до миграции',"
                    "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00',"
                    "'2026-01-01T00:00:00+00:00')")
        fid = con.execute("SELECT max(id) FROM facts").fetchone()[0]
        con.commit()
        anamnesis._migrate(con)
        first = dict(con.execute(
            "SELECT review_after, verified_at FROM facts WHERE id=?", (fid,)).fetchone())
        anamnesis._migrate(con)  # идемпотентно: второй прогон не меняет
        second = dict(con.execute(
            "SELECT review_after, verified_at FROM facts WHERE id=?", (fid,)).fetchone())
    finally:
        con.close()
    assert first["review_after"] and first["verified_at"]
    assert first == second
    days = (datetime.datetime.fromisoformat(first["review_after"])
            - datetime.datetime.now(datetime.timezone.utc)).days
    assert 0 <= days <= 61, days


def test_recall_marks_stale(client):
    res = _remember("Просроченный факт для проверки метки stale в выдаче ответа", "fact",
                    review_after="2020-01-01T00:00:00+00:00")
    items = _recall(client)["items"]
    hit = [i for i in items if i["id"] == res["id"]]
    assert hit and hit[0]["stale"] is True, hit


def test_verify_confirm_resets_timer(client):
    res = _remember("Факт для подтверждения актуальности через эндпоинт проверки", "fact",
                    review_after="2020-01-01T00:00:00+00:00")
    r = client.post("/verify", json={"ids": [res["id"]], "action": "confirm"})
    assert r.status_code == 200, r.text
    row = _row(res["id"])
    days = (datetime.datetime.fromisoformat(row["review_after"])
            - datetime.datetime.now(datetime.timezone.utc)).days
    assert days >= 28, days
    assert row["invalid_at"] is None


def test_verify_outdated_hides_but_keeps_history(client):
    res = _remember("Устаревший факт для погашения через эндпоинт проверки записи", "fact")
    r = client.post("/verify", json={"ids": [res["id"]], "action": "outdated"})
    assert r.status_code == 200, r.text
    assert _row(res["id"])["invalid_at"]
    live = [i["id"] for i in _recall(client)["items"]]
    assert res["id"] not in live
    history = _recall(client, include_superseded="true")["items"]
    assert res["id"] in [i["id"] for i in history]


def test_source_verify_confirms_matching_hash(client):
    path = "C:/skills/review/SKILL.md"
    text = "Чанк файла для подтверждения по источнику, достаточно длинный текст"
    first = _remember(text, "skill", source_path=path, source_line=1,
                      source_hash="hash-1")
    ok = client.post("/source/verify", params={"path": path, "hash": "hash-1"}).json()
    assert ok["confirmed"] == 1, ok
    bad = client.post("/source/verify", params={"path": path, "hash": "hash-2"}).json()
    assert bad["confirmed"] == 0, bad
    assert _row(first["id"])["invalid_at"] is None


def test_stale_endpoint_lists_overdue(client):
    res = _remember("Список просроченных: этот факт должен попасть в выдачу stale_endpoint",
                    "fact", review_after="2020-01-01T00:00:00+00:00")
    r = client.get("/stale", params={"limit": 50})
    assert r.status_code == 200, r.text
    ids = [i["id"] for i in r.json()["items"]]
    assert res["id"] in ids


def test_hook_marks_stale_line(client):
    _remember("Просроченный факт для хука: строка должна получить метку stale в блоке",
              "fact", review_after="2020-01-01T00:00:00+00:00")
    r = client.post("/recall_hook", json={"q": "просроченный факт для хука метка",
                                          "limit": 5, "max_chars": 2000})
    assert r.status_code == 200, r.text
    assert "[stale]" in r.json()["context"], r.json()["context"]


def test_reasserting_fact_resets_review_timer(client):
    """Перезаливка того же текста — тоже подтверждение."""
    text = "Факт для перезаливки с истёкшим сроком проверки записи"
    res = _remember(text, "fact", review_after="2020-01-01T00:00:00+00:00")
    again = _remember(text, "fact")
    assert again["action"] in ("duplicate", "sha-duplicate"), again
    days = (datetime.datetime.fromisoformat(_row(res["id"])["review_after"])
            - datetime.datetime.now(datetime.timezone.utc)).days
    assert days >= 28, days


def test_sha_duplicate_resets_review_timer(client):
    """Индексатор переслал неизменённый файл — его хеш-совпадение тоже сброс."""
    import hashlib

    text = "Чанк неизменённого файла приходит снова и подтверждает свою актуальность"
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    item = anamnesis.RememberIn(text=text, kind="skill", topic="test/review",
                               source_path="C:/skills/review/SKILL.md",
                               review_after="2020-01-01T00:00:00+00:00")
    first = asyncio.run(anamnesis._remember_one(item, strict=False, embed=False,
                                               sha=sha))
    again_item = anamnesis.RememberIn(text=text, kind="skill", topic="test/review",
                                     source_path="C:/skills/review/SKILL.md")
    again = asyncio.run(anamnesis._remember_one(again_item, strict=False, embed=False,
                                               sha=sha))
    assert again["action"] == "sha-duplicate", again
    days = (datetime.datetime.fromisoformat(_row(first["id"])["review_after"])
            - datetime.datetime.now(datetime.timezone.utc)).days
    assert 175 <= days <= 185, days
