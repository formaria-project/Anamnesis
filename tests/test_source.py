"""Источник целиком: `/source` и `/source/forget`.

Файл — единица правки: его читают по порядку строк и убирают из памяти
целиком, когда файла больше нет.
"""
import anamnesis

PATH = "C:/skills/fdm/SKILL.md"
OTHER = "C:/skills/other/SKILL.md"


def _put(client, text, path, line, kind="skill"):
    r = client.post("/remember", json={
        "text": text, "topic": "skill/fdm", "kind": kind, "source": "skills-index",
        "source_path": path, "source_line": line, "episode_id": "skill:fdm",
    })
    assert r.status_code == 200, r.text
    got = r.json()
    assert got.get("id"), f"запись не создана: {got}"
    return got["id"]


def test_source_returns_chunks_in_file_order(client):
    _put(client, "третий по строке чанк про поток 0.95 на PETG на PRN1", PATH, 300)
    _put(client, "первый по строке чанк про зазоры и сопло 0.6 на PRN1", PATH, 10)
    _put(client, "второй по строке чанк про первый слой и стол на PRN1", PATH, 120)
    got = client.get("/source", params={"path": PATH}).json()
    assert got["reason"] == "ok"
    assert [i["source_line"] for i in got["items"]] == [10, 120, 300]
    assert got["total_live"] == 3


def test_unknown_path_is_not_indexed(client):
    got = client.get("/source", params={"path": "C:/nowhere/SKILL.md"}).json()
    assert got["reason"] == "not_indexed"
    assert got["items"] == []


def test_source_crops_text(client):
    _put(client, "ч" * 500, PATH, 1)
    got = client.get("/source", params={"path": PATH, "max_chars": 100}).json()
    assert got["items"][0]["text"].endswith("…")
    assert len(got["items"][0]["text"]) == 101


def test_dry_run_counts_without_deleting(client):
    _put(client, "чанк про зазоры, который не должен умереть", PATH, 5)
    got = client.post("/source/forget", params={"path": PATH, "dry_run": True}).json()
    assert got["would_delete"] == 1
    assert client.get("/source", params={"path": PATH}).json()["total_live"] == 1


def test_forget_removes_only_that_file(client):
    _put(client, "чанк обречённого файла про сопло 0.6 и поток 0.95 на PETG", PATH, 5)
    _put(client, "чанк соседнего файла про сопло 0.6 и поток 0.95", OTHER, 7)
    got = client.post("/source/forget", params={"path": PATH}).json()
    assert got["deleted"] == 1
    assert client.get("/source", params={"path": PATH}).json()["reason"] == "not_indexed"
    assert client.get("/source", params={"path": OTHER}).json()["total_live"] == 1


def test_forget_twice_is_noop(client):
    _put(client, "чанк, который удалят дважды подряд в этом тесте", PATH, 5)
    first = client.post("/source/forget", params={"path": PATH}).json()
    second = client.post("/source/forget", params={"path": PATH}).json()
    assert (first["deleted"], second["deleted"]) == (1, 0)


def test_forgotten_chunk_leaves_search(client):
    rid = _put(client, "уникум-термин приборкраш для проверки удаления", PATH, 5)
    hit = client.get("/recall", params={"q": "приборкраш", "limit": 5}).json()
    assert any(i["id"] == rid for i in hit["items"])
    client.post("/source/forget", params={"path": PATH})
    after = client.get("/recall", params={"q": "приборкраш", "limit": 5}).json()
    assert not any(i["id"] == rid for i in after["items"])
