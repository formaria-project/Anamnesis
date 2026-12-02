"""Переиндексация без потери истории: --refresh вместо --force.

`--force` сначала забывает старые чанки файла и заливает новые: id, `hits` и
`pinned` теряются, хотя файл мог не измениться вовсе. `--refresh` заливает
поверх и забывает только те чанки, которых в файле больше нет — неизменённые
получают тот же id (sha-дубль) и заодно дозаполняют провенанс.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "ingest"))
import skills_index as si  # noqa: E402

PATH = "C:/skills/ref/SKILL.md"


def _chunk(client, text, line):
    r = client.post("/remember", json={
        "text": text, "topic": "skill/ref", "kind": "skill", "source": "skills-index",
        "source_path": PATH, "source_line": line, "episode_id": "skill:ref",
    })
    assert r.status_code == 200, r.text
    got = r.json()
    assert got.get("id"), f"запись не создана: {got}"
    return got["id"]


def test_stale_ids_keeps_order_and_dedups():
    assert si.stale_ids([5, 6, 7, 8], [5, 8]) == [6, 7]
    assert si.stale_ids([5, 5, 6], [5]) == [6]
    assert si.stale_ids([], [1]) == []
    assert si.stale_ids([1, 2], [1, 2]) == []


def test_stale_ids_tolerates_strings_from_state():
    """В state.json id лежат как JSON-числа, но старые версии писали строки."""
    assert si.stale_ids(["11", "12"], [11]) == [12]


def test_refresh_keeps_ids_and_drops_only_removed_chunks(client):
    a = _chunk(client, "первый чанк файла про сопло 0.6 и поток 0.95", 1)
    b = _chunk(client, "второй чанк файла, который потом перепишут", 40)
    c = _chunk(client, "третий чанк файла, который потом удалят насовсем", 80)
    old_ids = [a, b, c]

    # «Правка файла»: первый чанк тот же, второй переписан, третий убран.
    new_ids = [_chunk(client, "первый чанк файла про сопло 0.6 и поток 0.95", 1),
               _chunk(client, "второй чанк файла переписан про стол и адгезию", 40)]

    for fid in si.stale_ids(old_ids, new_ids):
        client.delete("/forget", params={"id": fid})

    got = client.get("/source", params={"path": PATH}).json()
    assert [i["id"] for i in got["items"]] == [a, new_ids[1]]
    assert [i["source_line"] for i in got["items"]] == [1, 40]
    assert b not in [i["id"] for i in got["items"]], "переписанный чанк должен уйти"


def test_refresh_resend_fills_provenance_without_new_id(client):
    """Чанк, залитый раньше без пути, при refresh получает путь и тот же id."""
    r = client.post("/remember", json={
        "text": "чанк файла, залитый до появления провенанса",
        "topic": "skill/ref", "kind": "skill", "source": "skills-index",
    })
    fid = r.json()["id"]
    assert fid
    again = _chunk(client, "чанк файла, залитый до появления провенанса", 120)
    assert again == fid, "sha-дубль возвращает существующий id, а не создаёт новый"
    got = client.get("/source", params={"path": PATH, "limit": 50}).json()
    mine = [i for i in got["items"] if i["id"] == fid]
    assert mine and mine[0]["source_line"] == 120
