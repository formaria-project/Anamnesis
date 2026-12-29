"""Эпизод: что лежит вокруг найденного чанка.

Провенанс бесполезен, если по нему нельзя пройти: `episode_id`/`source_path`
дают список соседей, отсортированный по расстоянию до строки иглы.
"""
import anamnesis


def _ingest(client, items):
    r = client.post("/ingest", json={"items": items})
    assert r.status_code == 200, r.text


def _by_path(client, text, topic, path, line, episode="", kind="skill"):
    """Записать чанк с провенансом и вернуть id.

    Тексты в тестах длиннее 40 символов не из вредности: `_resid` отбраковывает
    короткий текст для любого `kind`, кроме `fact`/`constraint`, и запись молча
    уходит в `skipped` с `id: null` — дальше падает уже на параметре.
    """
    r = client.post("/remember", json={
        "text": text, "topic": topic, "kind": kind, "source": "skills-index",
        "source_path": path, "source_line": line, "episode_id": episode,
    })
    assert r.status_code == 200, r.text
    got = r.json()
    assert got.get("id"), f"запись не создана: {got}"
    return got["id"]


def test_neighbours_ordered_by_distance(client):
    path = "C:/skills/demo/SKILL.md"
    a = _by_path(client, "чанк про зазоры FDM: первый абзац про сопло 0.6", "skill/demo", path, 10)
    b = _by_path(client, "чанк про зазоры FDM: второй абзац про поток 0.95", "skill/demo", path, 18)
    c = _by_path(client, "чанк про зазоры FDM: третий абзац, далеко от иглы", "skill/demo", path, 90)
    _by_path(client, "чужой файл про зазоры FDM с тем же словами", "skill/other",
             "C:/skills/other/SKILL.md", 12)

    got = client.get("/episode", params={"id": a, "limit": 8}).json()
    assert got["reason"] == "ok"
    ids = [i["id"] for i in got["items"]]
    assert c not in ids or ids.index(b) < ids.index(c)
    assert ids[0] == b, "ближайший по строке чанк должен идти первым"
    assert len(ids) == 2, "чужая тема и чужой файл сюда не попадают"
    lines = [i["source_line"] for i in got["items"]]
    assert lines == sorted(lines)


def test_episode_id_wins_over_path(client):
    """Один файл может кормить два эпизода — привязка по эпизоду точнее."""
    path = "C:/skills/demo/SKILL.md"
    a = _by_path(client, "чанк эпизода один про печать PETG на PRN1", "skill/demo", path, 5, episode="skill:one")
    _by_path(client, "чанк эпизода два про печать PETG на PRN1", "skill/demo", path, 6, episode="skill:two")
    got = client.get("/episode", params={"id": a}).json()
    assert got["episode_id"] == "skill:one"
    assert [i["text"] for i in got["items"]] == []


def test_no_provenance_reports_no_episode(client):
    rid = client.post("/remember", json={
        "text": "ручная заметка про зазоры без всякого источника",
    }).json()["id"]
    got = client.get("/episode", params={"id": rid}).json()
    assert got["reason"] == "no_episode"
    assert got["items"] == []


def test_unknown_id_404(client):
    r = client.get("/episode", params={"id": 999999})
    assert r.status_code == 404


def test_expired_neighbour_hidden(client):
    path = "C:/skills/exp/SKILL.md"
    a = _by_path(client, "живой чанк эпизода про сопло и стол для PETG", "skill/exp", path, 1)
    client.post("/remember", json={
        "text": "протухший чанк того же эпизода", "topic": "skill/exp", "kind": "skill",
        "source_path": path, "source_line": 2, "episode_id": "",
        "expires_at": "2020-01-01T00:00:00",
    })
    got = client.get("/episode", params={"id": a}).json()
    assert [i["source_line"] for i in got["items"]] == []


def test_text_cropped_to_max_chars(client):
    path = "C:/skills/crop/SKILL.md"
    a = _by_path(client, "короткий чанк эпизода про сопло 0.6 и стол", "skill/crop", path, 1)
    _by_path(client, "д" * 600, "skill/crop", path, 2)
    got = client.get("/episode", params={"id": a, "max_chars": 100}).json()
    assert len(got["items"][0]["text"]) <= 101
    assert got["items"][0]["text"].endswith("…")
