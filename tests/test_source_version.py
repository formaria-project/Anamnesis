"""Новая версия файла: старые чанки гаснут, а не удаляются.

Пункт 1.1 бэклога. Сейчас `skills_index --refresh` для изменившегося файла
удаляет старые чанки через `/forget`: история правки теряется, `hits` и
`pinned` уходят вместе с записью, а «состояние файла на дату» восстановить
нельзя. Нужно, чтобы правка создавала НОВУЮ версию, старую гасила
(`invalid_at`/`superseded_by`), а счётчики и закрепление переезжали.

Тест держит поведение: живая выдача `/source` — только новая версия; старая
видна в базе как погашенная; неизменившиеся чанки сохраняют свой id; правка
одного файла не трогает другие.
"""
import asyncio

import contextd

PATH_A = "C:/skills/alpha/SKILL.md"
PATH_B = "C:/skills/beta/SKILL.md"
TOPIC = "skill/alpha"

V1_A = ("## Когда использовать\n\nПервый вариант инструкции, версия один, "
        "проверяем обновление файла и сохранение истории у старой записи.")
V2_A = ("## Когда использовать\n\nВторой вариант инструкции, версия два, "
        "текст переписан и старая запись должна погаснуть, а не исчезнуть.")
STABLE = ("## Описание\n\nЭтот раздел не менялся между версиями файла, поэтому "
          "чанк обязан сохранить свой id, закрепление и счётчик обращений.")


def _version(client, path, digest, items, topic=TOPIC):
    body = {"hash": digest,
            "items": [{"text": text, "topic": topic, "kind": "skill",
                       "source": "skills-index", "source_path": path,
                       "source_line": line, **extra}
                      for text, line, extra in items]}
    r = client.post("/source/version", params={"path": path}, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _live(client, path):
    r = client.get("/source", params={"path": path, "max_chars": 2000})
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _all_rows(text_part):
    con = contextd._conn()
    try:
        return [dict(r) for r in con.execute(
            "SELECT id, text, invalid_at, superseded_by, pinned, hits, source_hash "
            "FROM facts WHERE text LIKE ?", (f"%{text_part}%",))]
    finally:
        con.close()


def test_edit_supersedes_old_version(client):
    first = _version(client, PATH_A, "hash-v1",
                     [(f"U: {V1_A}", 1, {}), (STABLE, 40, {})])
    assert first["inserted"] == 2 and first["superseded"] == 0

    second = _version(client, PATH_A, "hash-v2",
                      [(f"U: {V2_A}", 1, {}), (STABLE, 40, {})])
    assert second["superseded"] == 1, second

    live = _live(client, PATH_A)
    assert len(live) == 2, live
    texts = " ".join(i["text"] for i in live)
    assert "версия два" in texts, "в живой выдаче должна быть новая версия"
    assert "версия один" not in texts, "старый чанк не должен быть живим"

    old = [r for r in _all_rows("версия один") if r["source_hash"] == "hash-v1"]
    assert old and old[0]["invalid_at"], "старая версия остаётся в базе как погашенная"
    assert old[0]["superseded_by"] is not None, "ссылка на новую версию"


def test_stable_chunk_keeps_id_and_counters(client):
    _version(client, PATH_A, "hash-v1", [(f"U: {V1_A}", 1, {}),
                                         (STABLE, 40, {"pinned": True})])
    before = _all_rows("Этот раздел не менялся")
    assert before and before[0]["pinned"] == 1
    con = contextd._conn()
    try:
        con.execute("UPDATE facts SET hits=7 WHERE id=?", (before[0]["id"],))
        con.commit()
    finally:
        con.close()

    _version(client, PATH_A, "hash-v2", [(f"U: {V2_A}", 1, {}), (STABLE, 40, {})])
    after = _all_rows("Этот раздел не менялся")
    assert len(after) == 1, "неизменившийся чанк не должен дублироваться"
    assert after[0]["id"] == before[0]["id"], "id сохраняется"
    assert after[0]["pinned"] == 1 and after[0]["hits"] == 7
    assert after[0]["invalid_at"] is None and after[0]["source_hash"] == "hash-v2"


def test_changed_chunk_carries_pinned_and_hits(client):
    _version(client, PATH_A, "hash-v1", [(f"U: {V1_A}", 1, {"pinned": True})])
    before = _all_rows("версия один")[0]
    con = contextd._conn()
    try:
        con.execute("UPDATE facts SET hits=5 WHERE id=?", (before["id"],))
        con.commit()
    finally:
        con.close()

    _version(client, PATH_A, "hash-v2", [(f"U: {V2_A}", 1, {})])
    after = [r for r in _all_rows("версия два") if r["invalid_at"] is None][0]
    assert after["id"] != before["id"], "изменённый текст — новая запись"
    assert after["pinned"] == 1 and after["hits"] == 5, "история обращений переезжает"


def test_other_paths_untouched(client):
    beta = _version(client, PATH_B, "hash-b1", [(f"U: {STABLE}", 1, {})],
                    topic="skill/beta")
    beta_ids = sorted(i["id"] for i in _live(client, PATH_B))
    _version(client, PATH_A, "hash-v1", [(f"U: {V1_A}", 1, {})])
    _version(client, PATH_A, "hash-v2", [(f"U: {V2_A}", 1, {})])
    assert beta["inserted"] == 1
    assert sorted(i["id"] for i in _live(client, PATH_B)) == beta_ids, \
        "файл beta не должен пострадать от правки alpha"
    assert _live(client, PATH_B)[0]["text"], "beta живой"


def test_same_version_twice_is_idempotent(client):
    _version(client, PATH_A, "hash-v2", [(f"U: {V2_A}", 1, {}), (STABLE, 40, {})])
    ids_before = sorted(i["id"] for i in _live(client, PATH_A))
    again = _version(client, PATH_A, "hash-v2", [(f"U: {V2_A}", 1, {}), (STABLE, 40, {})])
    assert again["superseded"] == 0, again
    ids_after = sorted(i["id"] for i in _live(client, PATH_A))
    assert ids_before == ids_after, "повтор той же версии не меняет состав"
