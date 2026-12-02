"""Одинаковый текст из двух файлов — два источника, а не один.

Скрипт, скопированный в два скила, при индексации давал один id: ключ дедупа
считался по тексту, второй файл получал id первого, путь склеивался в один на
первый пришедший, а `/source` по второму отвечал `not_indexed`. Путь теперь
входит в ключ — но только когда он известен: у чата дедуп по тексту остаётся.
"""
A = "C:/skills/alpha/run.py"
B = "C:/skills/beta/run.py"
TEXT = (
    "def run(step_file):\n"
    "    model = load(step_file)\n"
    "    return compare(model, golden)\n"
)


def _put(client, path, text=TEXT, line=1):
    r = client.post("/remember", json={
        "text": text, "kind": "code", "topic": "solidcraft",
        "source_path": path, "source_line": line,
    })
    assert r.status_code == 200, r.text
    got = r.json()
    assert got.get("id"), f"запись не создана: {got}"
    return got


def test_same_text_two_files_two_records(client):
    a = _put(client, A)
    b = _put(client, B)
    assert a["id"] != b["id"], "два разных файла не должны схлопнуться в один id"
    for path in (A, B):
        src = client.get("/source", params={"path": path}).json()
        assert src["count"] == 1, src
        assert src["items"][0]["id"] in (a["id"], b["id"])


def test_repeat_of_same_file_is_duplicate(client):
    first = _put(client, A)
    again = _put(client, A)
    assert again["id"] == first["id"]
    assert again["action"] == "duplicate"
    src = client.get("/source", params={"path": A}).json()
    assert src["count"] == 1


def test_header_noise_still_dedups_within_file(client):
    """В пределах одного файла обёртка по-прежнему не создаёт двойника."""
    first = _put(client, A, TEXT)
    noisy = _put(client, A, "U: " + TEXT.replace("\n", "\n> "))
    assert noisy["id"] == first["id"]


def test_chat_without_path_still_dedups_by_text(client):
    t = "сопло 0.6 стоит на AD5X, Bambu A1 в переходнике, печатаем PETG"
    first = client.post("/remember", json={"text": t, "kind": "fact",
                                           "topic": "print"}).json()
    second = client.post("/remember", json={"text": "U: " + t, "kind": "fact",
                                            "topic": "print"}).json()
    assert first.get("id") and first["id"] == second.get("id")


def test_reindex_keeps_two_sources(client):
    a = _put(client, A)
    b = _put(client, B)
    client.post("/reindex", params={"mode": "keys"})
    for path, rid in ((A, a["id"]), (B, b["id"])):
        src = client.get("/source", params={"path": path}).json()
        assert src["count"] == 1 and src["items"][0]["id"] == rid, (path, src)
