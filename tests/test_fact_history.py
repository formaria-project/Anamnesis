"""История версий факта: линия, состояния, ветвление и unified diff."""
import anamnesis


SHORT = ("Очередь заказов использует доставку at-least-once для обработки "
         "платежей и уведомлений клиентов")
LONG = SHORT + " и возвратов"
DICT = {"embed": False}


def _remember(client, **kw):
    body = {**DICT, **kw}
    r = client.post("/remember", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _history(client, fid, **params):
    r = client.get(f"/fact/{fid}/history", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_single_fact_history(client):
    fact = _remember(client, text="Отдельный факт без истории изменений",
                     topic="fact-history", kind="fact")
    h = _history(client, fact["id"])
    assert h["ok"] is True
    assert h["fact_id"] == fact["id"] and h["head_id"] == fact["id"]
    assert h["count"] == 1 and h["order"] == "oldest_first"
    v = h["versions"][0]
    assert v["id"] == fact["id"] and v["state"] == "active"
    assert v["text"] == "Отдельный факт без истории изменений"
    assert v["parents"] == [] and v["children"] == []
    assert h["changes"] == []


def test_short_near_duplicate_from_review_stays_two_single_version_facts(client):
    """Пример из отзыва на 0.2.0: у короткого текста меньше 5 основ, поэтому
    Jaccard 0.375 не запускает near-dup и обе записи остаются активными."""
    short = "Деплой на прод только по команде."
    long = "Деплой на прод только по прямой команде Евгения, через GitLab CI."
    a = _remember(client, text=short, topic="fact-history/deploy", kind="fact")
    b = _remember(client, text=long, topic="fact-history/deploy", kind="fact")
    assert a["action"] == b["action"] == "inserted", (a, b)
    assert a["id"] != b["id"]

    for fid, text in ((a["id"], short), (b["id"], long)):
        h = _history(client, fid)
        assert h["count"] == 1 and h["head_id"] == fid
        assert len(h["versions"]) == 1
        assert h["versions"][0]["state"] == "active"
        assert h["versions"][0]["text"] == text
        assert h["changes"] == []


def test_merged_fact_lineage_and_diff(client):
    a = _remember(client, text=SHORT, topic="fact-history/queue", kind="fact")
    b = _remember(client, text=LONG, topic="fact-history/queue", kind="fact")
    assert b["action"] == "merged" and b["id"] != a["id"]

    # Запрос по любой версии возвращает одну и ту же линию.
    for fid in (a["id"], b["id"]):
        h = _history(client, fid)
        assert h["fact_id"] == fid
        assert h["count"] == 2 and h["head_id"] == b["id"]
        assert [v["id"] for v in h["versions"]] == [a["id"], b["id"]]
        old, new = h["versions"]
        assert old["state"] == "superseded"
        assert old["text"] == SHORT
        assert old["children"] == [b["id"]]
        assert new["state"] == "active"
        assert new["text"] == LONG
        assert new["parents"] == [a["id"]]

        assert len(h["changes"]) == 1
        ch = h["changes"][0]
        assert ch["from_id"] == a["id"] and ch["to_id"] == b["id"]
        assert ch["at"] == old["invalid_at"] and ch["at"]
        assert ch["added"] == 1 and ch["removed"] == 1
        assert ch["lines"][0].startswith("--- ")
        assert ch["lines"][1].startswith("+++ ")
        assert f"-{SHORT}" in ch["lines"]
        assert f"+{LONG}" in ch["lines"]


def test_lineage_survives_re_remember_of_old_text(client):
    topic = "fact-history/reactivated"
    a = _remember(client, text=SHORT, topic=topic, kind="fact")
    b = _remember(client, text=LONG, topic=topic, kind="fact")
    assert b["action"] == "merged" and b["id"] != a["id"]

    # Повторный remember старого текста реактивирует a и сбрасывает
    # superseded_by, но явная связь b --supersedes--> a остаётся.
    again = _remember(client, text=SHORT, topic=topic, kind="fact")
    assert again["id"] == a["id"] and again["action"] == "duplicate"

    h = _history(client, a["id"])
    assert [v["id"] for v in h["versions"]] == [a["id"], b["id"]]
    assert h["head_id"] == b["id"]
    assert [v["state"] for v in h["versions"]] == ["active", "active"]
    assert h["versions"][0]["children"] == [b["id"]]
    assert h["versions"][1]["parents"] == [a["id"]]
    assert len(h["changes"]) == 1
    assert h["changes"][0]["from_id"] == a["id"]
    assert h["changes"][0]["to_id"] == b["id"]


def test_history_diff_counts_header_like_content(client):
    topic = "fact-history/diff"
    a = _remember(client, text="Первый текст для diff", topic=topic, kind="fact")
    b = _remember(client, text="Второй текст для diff", topic=topic, kind="fact")
    old_text = "head\n--- old marker\n+++ old marker\n@@ old marker\ntail"
    new_text = "head\n--- new marker\n+++ new marker\n@@ new marker\ntail"
    con = anamnesis._conn()
    try:
        con.execute("UPDATE facts SET text=? WHERE id=?", (old_text, a["id"]))
        con.execute("UPDATE facts SET text=? WHERE id=?", (new_text, b["id"]))
        con.execute(
            "UPDATE facts SET invalid_at=?, superseded_by=? WHERE id=?",
            ("2026-01-02T03:04:05+00:00", b["id"], a["id"]))
        con.commit()
    finally:
        con.close()

    h = _history(client, a["id"], context_lines=0)
    ch = h["changes"][0]
    assert ch["added"] == 3 and ch["removed"] == 3, ch
    for line in ("---- old marker", "-+++ old marker", "-@@ old marker",
                 "+--- new marker", "++++ new marker", "+@@ new marker"):
        assert line in ch["lines"], ch["lines"]


def test_three_version_chain(client):
    a = _remember(client, text="Порог почти-дубля установлен в 0.72 по основам слов текста",
                  topic="fact-history/versions", kind="decision")
    b = _remember(client, text="Порог почти-дубля установлен в 0.85 по основам слов текста",
                  topic="fact-history/versions", kind="decision")
    c = _remember(client, text="Порог почти-дубля установлен в 0.91 по основам слов текста",
                  topic="fact-history/versions", kind="decision")
    assert b["action"] == "superseded" and c["action"] == "superseded"

    h = _history(client, a["id"])
    assert [v["id"] for v in h["versions"]] == [a["id"], b["id"], c["id"]]
    assert [v["state"] for v in h["versions"]] == ["superseded", "superseded", "active"]
    assert [v["children"] for v in h["versions"]] == [[b["id"]], [c["id"]], []]
    assert [v["parents"] for v in h["versions"]] == [[], [a["id"]], [b["id"]]]
    assert h["head_id"] == c["id"]
    assert [ch["from_id"] for ch in h["changes"]] == [a["id"], b["id"]]
    assert [ch["to_id"] for ch in h["changes"]] == [b["id"], c["id"]]
    assert all(ch["added"] == 1 and ch["removed"] == 1 for ch in h["changes"])

    # Запрос по старой версии и по середине линии даёт ту же историю.
    assert _history(client, b["id"])["versions"] == h["versions"]
    assert _history(client, c["id"])["versions"] == h["versions"]


def test_lineage_keeps_both_parents_of_merge(client):
    a = _remember(client, text="Старая запись про красную дверь и ключ 111",
                  topic="fact-history/merge", kind="fact")
    b = _remember(client, text="Старая запись про синий поезд и билет 222",
                  topic="fact-history/merge", kind="fact")
    c = _remember(client, text="Общая запись про красную дверь, синий поезд и билет 333",
                  topic="fact-history/merge", kind="fact")
    assert a["action"] == b["action"] == c["action"] == "inserted"

    # Одна новая запись заменила две старые: граф с двумя родителями.
    con = anamnesis._conn()
    try:
        for old in (a, b):
            con.execute(
                "UPDATE facts SET invalid_at=?, superseded_by=? WHERE id=?",
                ("2026-01-02T03:04:05+00:00", c["id"], old["id"]))
        con.commit()
    finally:
        con.close()

    h = _history(client, a["id"])
    assert h["count"] == 3 and h["head_id"] == c["id"]
    assert [v["id"] for v in h["versions"]] == [a["id"], b["id"], c["id"]]
    merged = h["versions"][2]
    assert merged["state"] == "active"
    assert sorted(merged["parents"]) == sorted([a["id"], b["id"]])
    assert merged["children"] == []
    assert len(h["changes"]) == 2
    assert {ch["from_id"] for ch in h["changes"]} == {a["id"], b["id"]}
    assert {ch["to_id"] for ch in h["changes"]} == {c["id"]}
    assert all(ch["added"] >= 1 for ch in h["changes"])

    # Из состояния новой версии видны те же две ветви истории.
    back = _history(client, c["id"])
    assert [v["id"] for v in back["versions"]] == [a["id"], b["id"], c["id"]]
    assert sorted(back["versions"][2]["parents"]) == sorted([a["id"], b["id"]])


def test_history_includes_archived_and_inactive_versions(client):
    a = _remember(client, text=SHORT, topic="fact-history/archive", kind="fact")
    b = _remember(client, text=LONG, topic="fact-history/archive", kind="fact")
    assert b["action"] == "merged" and b["id"] != a["id"]

    # Архивная старая версия не исчезает из истории и помечена state=archived.
    r = client.post("/archive", params={"ids": str(a["id"])})
    assert r.status_code == 200, r.text
    h = _history(client, a["id"])
    assert [v["id"] for v in h["versions"]] == [a["id"], b["id"]]
    assert h["versions"][0]["state"] == "archived"
    assert h["versions"][0]["archived_at"]
    assert h["versions"][1]["state"] == "active"
    assert len(h["changes"]) == 1

    # Погашенная запись без преемника — inactive, а не superseded.
    gone = _remember(client, text="Устаревшая запись без преемника",
                     topic="fact-history/inactive", kind="fact")
    r = client.post("/verify", json={"ids": [gone["id"]], "action": "outdated"})
    assert r.status_code == 200, r.text
    h = _history(client, gone["id"])
    assert h["count"] == 1 and h["head_id"] == gone["id"]
    v = h["versions"][0]
    assert v["state"] == "inactive" and v["invalid_at"]
    assert v["children"] == [] and h["changes"] == []


def test_history_404_for_unknown_fact(client):
    r = client.get("/fact/999999/history")
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "факт не найден"


def test_history_dangling_link_after_forget(client):
    topic = "fact-history/dangling"
    a = _remember(client, text=SHORT, topic=topic, kind="fact")
    b = _remember(client, text=LONG, topic=topic, kind="fact")
    assert b["action"] == "merged" and b["id"] != a["id"]
    r = client.delete("/forget", params={"id": b["id"]})
    assert r.status_code == 200, r.text

    h = _history(client, a["id"])
    assert h["count"] == 1 and h["head_id"] == a["id"]
    assert h["versions"][0]["id"] == a["id"]
    assert h["versions"][0]["state"] == "inactive"
    assert h["versions"][0]["children"] == [] and h["changes"] == []


def test_history_out_of_range_id(client):
    for bad in (0, -1, 10 ** 30):
        r = client.get(f"/fact/{bad}/history")
        assert r.status_code == 404, (bad, r.status_code, r.text)
        assert r.json()["detail"] == "факт не найден"
