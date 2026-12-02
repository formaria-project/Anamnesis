"""vec_w=0 — это «канала нет», а не «канал с нулевым вкладом».

До фикса /recall при vec_w=0 всё равно:
  * считал эмбеддинг запроса (412 мс против 157 на том же инстансе);
  * вливал найденные вектором факты в выдачу со скором 0.0, и они вытесняли
    лексические хиты (замер на 220 кейсах: 152 попадания против 158 без вектора).
"""

import contextd


def _seed(client, texts):
    for t in texts:
        r = client.post("/remember", json={"text": t, "topic": "t", "kind": "fact"})
        assert r.status_code == 200, r.text


def test_vec_w_zero_does_not_call_embedder(client, monkeypatch):
    _seed(client, ["альфа запись про ежиков", "бета запись про котиков"])

    calls = []

    async def boom(text):
        calls.append(text)
        raise AssertionError("эмбеддинг при vec_w=0 не нужен")

    monkeypatch.setattr(contextd, "_embed", boom)
    r = client.get("/recall", params={"q": "ежики", "vec_w": 0, "fts_w": 1,
                                      "ent_w": 0, "track_hits": "false"})
    assert r.status_code == 200, r.text
    assert calls == []
    assert r.json()["items"], "лексический канал обязан отдать хоть что-то"


def test_vec_w_positive_still_embeds(client, monkeypatch):
    _seed(client, ["дельта запись про сусликов"])
    calls = []

    async def fake_embed(text):
        calls.append(text)
        return [0.0] * 1024

    monkeypatch.setattr(contextd, "_embed", fake_embed)
    monkeypatch.setattr(contextd, "_q_ready", False)
    monkeypatch.setattr(contextd, "_vec_ready", False)
    r = client.get("/recall", params={"q": "суслики", "vec_w": 0.5, "fts_w": 1,
                                      "ent_w": 0, "track_hits": "false"})
    assert r.status_code == 200, r.text
    assert calls == ["суслики"], "при vec_w>0 эмбеддинг обязателен"
